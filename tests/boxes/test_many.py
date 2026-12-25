from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from agencution.boxes import Actor, BoxSpec
from agencution.stores import PostgresStore

IMAGE = "python:3.13.7-slim-bookworm"
CODE = "import json; n=open('/in/n').read(); json.dump({'findings':[{'kind':'RISK','title':'Box '+n,'statement':n}]},open('/out/manifest.json','w'))"


class TestMany:
    def test_backpressure(self, build, make, tmp_path):
        # Sample: 4 controllers get 200 requests at the same time. Each request comes two times. Check 200 boxes. Run them with a limit of 8. Never see more than 8 boxes. Check 200 results.
        store = make("postgres")
        others = [PostgresStore(store.url) for _ in range(3)]
        team = [build(store), *(build(s) for s in others)]
        for n in range(200):
            (tmp_path / "in" / str(n)).mkdir(parents=True)
            (tmp_path / "in" / str(n) / "n").write_text(str(n))
        spec, gate = BoxSpec(image=IMAGE, command=("python", "-c", CODE), seconds=60), threading.Barrier(100)

        def ask(number):
            if number < 100:
                gate.wait(30)
            n = number % 200
            return team[number % 4 if number < 200 else (number + 1) % 4].request(
                tenant="t", kind="work", goal=str(n), spec=spec, source=tmp_path / "in" / str(n),
                actor=Actor("t"), request_key=str(n)).id

        with ThreadPoolExecutor(100) as pool:
            ids = list(pool.map(ask, range(400)))
        assert len(set(ids)) == 200 and ids[:200] == ids[200:]
        c, active, seen, lock = team[0], set(), [], threading.Lock()
        start, destroy = c.runtime.start, c.runtime.destroy

        def started(tenant, item, *rest):
            with lock:
                active.add(c.runtime.name(tenant, item))
                seen.append(len(active))
            return start(tenant, item, *rest)

        def destroyed(name):
            destroy(name)
            with lock:
                active.discard(name)

        c.runtime.start, c.runtime.destroy = started, destroyed
        try:
            assert set(c.run_all(8).values()) == {"DESTROYED"}
        finally:
            c.runtime.start, c.runtime.destroy = start, destroy
            for other in others:
                other.close()
        assert max(seen) == 8 and len(seen) == 200 and c.runtime.names() == []
        assert sorted(f.title for f in c.store.rows("finding", "t")) == sorted(f"Box {n}" for n in range(200))
