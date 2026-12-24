from __future__ import annotations

import os
import subprocess
import threading
import time

import pytest

from agencution.app import App
from agencution.boxes import Actor, BoxSpec, Controller, DockerRuntime
from agencution.stores import StoreConflictError, StoreUnavailableError

IMAGE = "python:3.13.7-slim-bookworm"
GOOD = "open('/out/manifest.json','w').write('{}')"


def ask(c, source, code=GOOD, key=None):
    return c.request(tenant="oil", kind="work", goal="Check", source=source, actor=Actor("a"),
                     request_key=key, spec=BoxSpec(image=IMAGE, command=("python", "-c", code)))


@pytest.fixture
def source(tmp_path):
    folder = tmp_path / "source"
    folder.mkdir()
    (folder / "log.txt").write_text("PAY-101")
    return folder


def wait_for(test):
    end = time.monotonic() + 30
    while not test():
        assert time.monotonic() < end
        time.sleep(0.05)


class TestCleanup:
    def test_two_projects(self, tmp_path):
        # Sample: Projects oil and gas have no namespace value. A box of oil runs. Clean gas. Check that the oil box ends DESTROYED.
        apps = []
        for name in ("oil", "gas"):
            (tmp_path / name / "inputs/march").mkdir(parents=True)
            path = tmp_path / name / "agencution.toml"
            path.write_text(f"""
tenant = "{name}"
store = "sqlite:work/a.db"
[policy]
auto_run = ["check"]
[templates.check]
image = "{IMAGE}"
command = ["python", "-c", "import time; time.sleep(4); {GOOD}"]
""")
            apps.append(App(path))
        oil, gas = (a.controller for a in apps)
        row, result = oil.get("oil", apps[0].request("check", "march", "Check", None, "a")["id"]), []
        worker = threading.Thread(target=lambda: result.append(oil.run(row)))
        worker.start()
        try:
            wait_for(lambda: oil.runtime.running(oil.runtime.name("oil", row.id)))
            gas.recover()
        finally:
            worker.join(60)
            for app in apps:
                app.controller.store.close()
        assert result == ["DESTROYED"] and oil.runtime.names() == []

    def test_box_that_starts_during_cleanup(self, build, source, monkeypatch):
        # Sample: Controller 2 starts E-1 while controller 1 cleans. Check that E-1 still runs.
        one = build()
        two, row = build(one.store), ask(one, source)
        real = one.runtime.names

        def names():
            if (held := two.claim()) is not None:
                two.runtime.start("oil", held.id, BoxSpec(image=IMAGE, command=("true",)), source)
            return real()

        monkeypatch.setattr(one.runtime, "names", names)
        one.recover()
        assert one.runtime.running(one.runtime.name("oil", row.id))

    def test_output_kept_after_store_failure(self, build, source, monkeypatch):
        # Sample: The store stops after the box ends well. Recover. Check DESTROYED, one submission and no second run.
        c = build(lease_seconds=0.5)
        row, real, down = ask(c, source), c.store.write, []

        def write(*operations):
            if not down and any(getattr(o, "changes", {}).get("state") == "SUBMITTING" for o in operations):
                down.append(1)
                raise StoreUnavailableError("down")
            real(*operations)

        monkeypatch.setattr(c.store, "write", write)
        assert c.run(row) == "WAITING"
        time.sleep(0.6)
        assert c.recover() == {row.id: "DESTROYED"}
        assert len(c.store.rows("submission", "oil")) == 1 and list(c.staging.iterdir()) == []


class TestRequestAtOnce:
    @pytest.mark.parametrize("kind", ["filesystem", "sqlite", "postgres"])
    def test_same_key(self, build, make, source, kind):
        # Sample: Two callers send key K-1 at the same time, 20 times. Check one box, a full input and no other folder.
        c = build(make(kind))
        for n in range(20):
            gate, found = threading.Barrier(2), []

            def call(key=f"K-{n}", gate=gate, found=found):
                gate.wait()
                found.append(ask(c, source, key=key).id)

            workers = [threading.Thread(target=call) for _ in range(2)]
            [w.start() for w in workers]
            [w.join() for w in workers]
            assert len(found) == 2 and len(set(found)) == 1
            folder = c._folder("oil", found[0])
            assert (folder / "in/log.txt").read_text() == "PAY-101" and (folder / "spec.json").is_file()
        assert len(list(c.staging.iterdir())) == 20

    def test_other_input_at_once(self, build, tmp_path):
        # Sample: Two callers send key K-1 with inputs A and B. Check one conflict and the input of the winner.
        c = build()
        for n in range(10):
            gate, found, refused = threading.Barrier(2), [], []
            for text in "AB":
                (tmp_path / f"{n}{text}").mkdir()
                (tmp_path / f"{n}{text}/x").write_text(text)

            def call(text, key=f"K-{n}", n=n, gate=gate, found=found, refused=refused):
                gate.wait()
                try:
                    found.append((ask(c, tmp_path / f"{n}{text}", key=key), text))
                except StoreConflictError:
                    refused.append(text)

            workers = [threading.Thread(target=call, args=(text,)) for text in "AB"]
            [w.start() for w in workers]
            [w.join() for w in workers]
            assert len(found) == len(refused) == 1
            assert (c._folder("oil", found[0][0].id) / "in/x").read_text() == found[0][1]

    def test_stop_before_input_is_ready(self, build, source, monkeypatch):
        # Sample: The caller stopped after the row and before the input. Send K-1 again. Check DESTROYED.
        c = build()
        with monkeypatch.context() as patch:
            patch.setattr(Controller, "_place", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
            with pytest.raises(KeyboardInterrupt):
                ask(c, source, key="K-1")
        assert c.claim() is None
        assert c.run(ask(c, source, key="K-1")) == "DESTROYED"


class TestContainerRuntime:
    def test_absent_runtime_stops_the_box(self, build, source):
        # Sample: Set an absent container runtime. Check FAILED, START_FAILED and no box. Set runc. Check that Docker uses it.
        c = build()
        c.runtime = DockerRuntime(c.runtime.namespace, container_runtime="agencution-absent")
        row = ask(c, source)
        assert c.run(row) == "FAILED"
        assert c.get("oil", row.id).reason_code == "START_FAILED" and c.runtime.names() == []
        c.runtime = DockerRuntime(c.runtime.namespace, container_runtime="runc")
        name = c.runtime.start("oil", "E-2", BoxSpec(image=IMAGE, command=("true",)), source)
        done = subprocess.run(["docker", "inspect", "-f", "{{.HostConfig.Runtime}}", name],
                              capture_output=True, text=True, check=True)
        assert done.stdout.strip() == "runc"

class TestOldFolders:
    def test_old_folder_is_removed(self, build, source):
        # Sample: Old folders of an ended box, a stopped copy and a delivery stay after a crash. Remove them. Keep a new copy, a waiting box and a file of a person.
        c = build()
        waiting = c.request(tenant="oil", kind="release", goal="Wait", source=source, actor=Actor("a"),
                            spec=BoxSpec(image=IMAGE, command=("true",)))
        old, keep = ["a" * 32, "b" * 32 + ".12345678", "delivery-x"], ["c" * 32 + ".12345678", "notes"]
        for name in old + keep:
            (c.staging / name / "in").mkdir(parents=True)
        held = c._folder("oil", waiting.id)
        for path in [c.staging / n for n in [*old, "notes"]] + [held]:
            os.utime(path, (1, 1))
        c.recover()
        assert {p.name for p in c.staging.iterdir()} == {*keep, held.name}

    def test_too_many_rows(self, build, source, monkeypatch):
        # Sample: The store has more active boxes than one read returns. Check that the cleanup destroys no box.
        c = build()
        monkeypatch.setattr("agencution.boxes.controller.ROWS", 1)
        for n in range(2):
            row = ask(c, source, key=str(n))
            c.claim("oil", row.id)
            c.runtime.start("oil", row.id, BoxSpec(image=IMAGE, command=("true",)), source)
        c.recover()
        assert len(c.runtime.names()) == 2


class TestFailedStart:
    @pytest.mark.parametrize("part", ["proxy", "box"])
    def test_nothing_stays(self, build, source, part):
        # Sample: The proxy image or the box image is absent. Check START_FAILED, no proxy and no network, with no cleanup call.
        c = build()
        c.runtime = DockerRuntime(c.runtime.namespace, proxy_image="absent:1" if part == "proxy" else IMAGE)
        row = c.request(tenant="oil", kind="work", goal="x", source=source, actor=Actor("a"), spec=BoxSpec(
            image="absent:1" if part == "box" else IMAGE, command=("true",), allow_hosts=("a.example:443",)))
        assert c.run(row) == "FAILED" and c.runtime.names() == []
        assert c.get("oil", row.id).reason_code == "START_FAILED"
