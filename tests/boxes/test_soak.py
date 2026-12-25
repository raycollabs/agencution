from __future__ import annotations

import random
import secrets
import subprocess
import sys
import textwrap
import time

import pytest

from agencution.boxes import Actor, BoxSpec, Controller, DockerRuntime, FolderArtifacts, Policy

IMAGE = "python:3.13.7-slim-bookworm"
CODE = "import json; n=open('/in/n').read(); json.dump({'findings':[{'kind':'RISK','title':'Box '+n,'statement':n}]},open('/out/manifest.json','w'))"


class TestSoak:
    @pytest.mark.parametrize("seed", [11, 23])
    def test_50_boxes_with_killed_controllers(self, make, tmp_path, seed):
        # Sample: Run 50 boxes. Kill the controller at random times. Check 50 results, no duplicate and no container.
        store = make("postgres")
        runtime = DockerRuntime("soak-" + secrets.token_hex(4))
        spec = BoxSpec(image=IMAGE, command=("python", "-c", CODE), seconds=20)
        policy = Policy(auto_run_kinds=frozenset({"work"}))
        c = Controller(store, FolderArtifacts(tmp_path / "a"), runtime, tmp_path / "s", policy, lease_seconds=3)
        sources = {}
        for n in range(50):
            folder = tmp_path / "in" / str(n)
            folder.mkdir(parents=True)
            (folder / "n").write_text(str(n))
            row = c.request(tenant="t", kind="work", goal=str(n), spec=spec, source=folder,
                            actor=Actor("t"), request_key=str(n))
            sources[row.goal] = folder
        worker = textwrap.dedent(f"""
            from agencution.boxes import *
            from agencution.stores import PostgresStore
            c = Controller(PostgresStore({store.url!r}), FolderArtifacts({str(tmp_path / 'a')!r}),
                DockerRuntime({runtime.namespace!r}), {str(tmp_path / 's')!r},
                Policy(auto_run_kinds=frozenset({{"work"}})), lease_seconds=3)
            c.recover(); c.run_all(4)
        """)

        def ended():
            return len(store.rows("execution", "t", state="DESTROYED"))

        rng, kills, end = random.Random(seed), 0, time.monotonic() + 95
        try:
            while True:
                process = subprocess.Popen([sys.executable, "-c", worker], stderr=subprocess.PIPE, text=True)
                try:
                    if kills < 3:
                        # Sample: 12 boxes ended. The random number is 6. Kill the controller soon after box 18 ends.
                        goal = ended() + rng.randint(3, 9)
                        while ended() < goal and process.poll() is None and time.monotonic() < end:
                            time.sleep(0.1)
                        time.sleep(rng.uniform(0, 0.5))
                    _, error = process.communicate(timeout=0.01 if kills < 3 else 60)
                    assert process.returncode == 0, error
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                    kills += 1
                time.sleep(3.1)
                c.recover()
                rows = store.rows("execution", "t")
                parents = {r.parent_id for r in rows}
                lost = [r for r in rows if r.state in ("LOST", "FAILED") and r.id not in parents]
                for row in lost:
                    c.retry("t", row.id, sources[row.goal], spec)
                if not lost and all(r.state in ("DESTROYED", "LOST", "FAILED") for r in rows):
                    break
                assert time.monotonic() < end, "The boxes did not end in time"
            c.recover()
            titles = [f.title for f in store.rows("finding", "t")]
            assert sorted(titles) == sorted(f"Box {n}" for n in range(50))
            assert len(store.rows("submission", "t")) == 50 and kills == 3
            assert runtime.names() == [] and list((tmp_path / "s").iterdir()) == []
            print("kills", kills, "attempts", len(rows))
        finally:
            for name in runtime.names():
                runtime.destroy(name)
