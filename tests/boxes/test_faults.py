from __future__ import annotations

import io
import json
import shutil
import subprocess
import tarfile
import time
from types import SimpleNamespace

import pytest

from agencution.boxes import Actor, BoxSpec, OutputRefusedError
from agencution.boxes.docker import BoxGoneError, DockerRuntime, RunResult, unpack
from agencution.boxes.submit import SECRETS
from agencution.stores import StoreUnavailableError

FINDING = {"kind": "RISK", "title": "t", "statement": "s"}
SPEC = BoxSpec(image="x", command=("x",))
WRONG = {
    "reference": {"findings": [{**FINDING, "evidence": [{"reference": {"a": 1}}]}]},
    "locator": {"findings": [{**FINDING, "evidence": [{"reference": "r", "locator": [1]}]}]},
    "ref": {"findings": [{**FINDING, "links": [{"relation": "ABOUT", "ref": ["a"]}]}]},
    "long": {"findings": [{**FINDING, "links": [{"relation": "ABOUT", "ref": "x" * 9000}]}]},
    "next": {"continuation": {"next_action": {"a": 1}}},
    "revision": {"continuation": {"plan_revision": [1]}},
    "done": {"continuation": {"done": [{"a": 1}]}},
    "many": {"findings": [{**FINDING, "evidence": [{"reference": "r"}] * 6000}]},
}


class Fake:
    # Sample: A box that needs no Docker. It writes the given manifest.
    def __init__(self, document=None):
        self.document = {} if document is None else document

    def name(self, tenant, item):
        return "n" + item

    def names(self):
        return []

    def start(self, *_):
        return ""

    def run(self, *_):
        return RunResult(0, None, b"")

    def collect(self, name, spec, target):
        target.mkdir(parents=True)
        (target / "manifest.json").write_text(json.dumps(self.document))

    def destroy(self, name):
        return


def ask(c, tmp_path, number=1):
    (tmp_path / "in").mkdir(exist_ok=True)
    return c.request(tenant="pay", kind="work", goal=f"g{number}", spec=SPEC, source=tmp_path / "in",
                     actor=Actor("a"), request_key=str(number))


def sparse(size, real):
    # Sample: Write a header that says 0 bytes in the archive and a different real size.
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.PAX_FORMAT) as archive:
        info = tarfile.TarInfo("big")
        info.size = size
        info.pax_headers = {"GNU.sparse.size": str(real), "GNU.sparse.map": "0,0", "GNU.sparse.numblocks": "1"}
        archive.addfile(info, io.BytesIO(b"x" * size))
    return data.getvalue()


def named(name):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.PAX_FORMAT) as archive:
        archive.addfile(tarfile.TarInfo(name))
    return data.getvalue()


class TestHostileArchive:
    @pytest.mark.parametrize("data", [
        sparse(0, 50_000_000), sparse(0, -50_000_000), named("a/" * 1950 + "x"), named("NUL"), named("a/com1.txt")],
        ids=["sparse", "negative", "deep", "nul", "device"])
    def test_refused(self, tmp_path, data):
        # Sample: An archive of 2 KB declares a file of 50 MB. The limit is 1 MB. Refuse it and write no file.
        with pytest.raises(OutputRefusedError):
            unpack(data, tmp_path / "out", 1_000_000)
        assert [p for p in (tmp_path / "out").rglob("*") if p.is_file()] == []

    def test_collect_does_not_end(self, monkeypatch, tmp_path):
        # Sample: tar closes its output and does not end. Raise BoxGoneError.
        def wait(timeout=None):
            if timeout:
                raise subprocess.TimeoutExpired("tar", timeout)

        runtime = DockerRuntime("t")
        monkeypatch.setattr(runtime, "running", lambda name: True)
        monkeypatch.setattr(subprocess, "Popen", lambda *_, **__: SimpleNamespace(
            stdout=io.BytesIO(b""), wait=wait, kill=lambda: None))
        with pytest.raises(BoxGoneError):
            runtime.collect("n", SPEC, tmp_path / "out")


class TestHostileManifest:
    @pytest.mark.parametrize("name", WRONG)
    def test_hold_and_continue(self, build, tmp_path, name):
        # Sample: Box 1 has a wrong field. Check HOLD with a reason. Box 2 ends as usual.
        c = build()
        c.runtime = Fake(WRONG[name])
        row = ask(c, tmp_path)
        assert c.run_all() == {row.id: "HOLD"} and c.get("pay", row.id).reason_code == "MANIFEST_REFUSED"
        c.runtime = Fake()
        other = ask(c, tmp_path, 2)
        c.recover()
        assert c.run_all() == {other.id: "DESTROYED"}

    def test_recover_continues(self, build, tmp_path, monkeypatch):
        # Sample: The store cannot keep a record of E-1. The recovery leaves E-1 and ends E-2.
        from agencution.boxes import controller
        c = build(lease_seconds=0.01)
        c.runtime = Fake()
        rows, real = [ask(c, tmp_path, n) for n in (1, 2)], controller.submit

        def bad(*args, **more):
            raise StoreUnavailableError("ProgrammingError")

        monkeypatch.setattr(controller, "submit", bad)
        c.run_all()
        monkeypatch.setattr(controller, "submit", lambda store, files, row, *more: (
            bad() if row.id == rows[0].id else real(store, files, row, *more)))
        time.sleep(0.1)
        found = c.recover()
        assert found[rows[0].id].startswith("WAITING") and found[rows[1].id] == "DESTROYED"

    def test_large_manifest(self, build, tmp_path):
        # Sample: manifest.json has 3 MB. Check HOLD.
        c = build()
        c.runtime = Fake({"findings": [{**FINDING, "statement": "x" * 3_000_000}]})
        row = ask(c, tmp_path)
        assert c.run_all() == {row.id: "HOLD"}


class TestSecretTime:
    @pytest.mark.parametrize("part", [
        "-eyJaaaaaaaa", "eyJ", "-sk-", "bearer ", "bearer  a ", "://a", "password ", "password=", "xoxb-", "-----BEGIN ",
        "AIza-", "secret:'", "wh" + "sec_", " ", "a"])
    def test_time(self, part):
        # Sample: A log repeats one part of a key 1 MB long. Each pattern ends in less than 1 s.
        text = (part * (1_000_000 // len(part) + 1)).encode()[:1_000_000]
        for pattern in SECRETS:
            begin = time.perf_counter()
            pattern.search(text)
            assert time.perf_counter() - begin < 1, pattern.pattern


class TestController:
    def test_unknown_fault(self, build, tmp_path, monkeypatch):
        # Sample: The collection of E-1 raises RecursionError. Check E-1 FAILED and E-2 DESTROYED.
        c = build()
        c.runtime = Fake()
        rows, real = [ask(c, tmp_path, n) for n in (1, 2)], c.runtime.collect

        def collect(name, spec, target):
            if name.endswith(rows[0].id):
                raise RecursionError("deep")
            real(name, spec, target)

        monkeypatch.setattr(c.runtime, "collect", collect)
        assert c.run_all(2) == {rows[0].id: "FAILED", rows[1].id: "DESTROYED"}
        assert c.get("pay", rows[0].id).reason_code == "CONTROLLER_ERROR"

    def test_fault_during_claim(self, build, tmp_path, monkeypatch):
        # Sample: The store gives no reply after the claim of E-1. The lease ends. The recovery ends E-1.
        c = build(lease_seconds=0.01)
        c.runtime = Fake()
        row = ask(c, tmp_path)

        def bad(*_):
            raise StoreUnavailableError("x")

        with monkeypatch.context() as change:
            change.setattr(c, "get", bad)
            with pytest.raises(StoreUnavailableError):
                c.run_all()
        time.sleep(0.1)
        assert c.recover() == {row.id: "LOST"} and not c.mine

    def test_old_boxes_of_another_host(self, build, tmp_path):
        # Sample: 50 old boxes have no input on this host. Box 51 has its input. Run box 51.
        c = build()
        c.runtime = Fake()
        for number in range(50):
            shutil.rmtree(c._folder("pay", ask(c, tmp_path, number).id))
        row = ask(c, tmp_path, 99)
        assert c.run_all() == {row.id: "DESTROYED"}

    def test_many_automatic_reviews(self, build, tmp_path):
        # Sample: The policy accepts METRIC. A box submits 1200 of them. Check 1200 reviews.
        c = build()
        c.runtime = Fake({"findings": [{**FINDING, "kind": "METRIC", "title": f"m{n}",
                                        "evidence": [{"reference": "r"}]} for n in range(1200)]})
        ask(c, tmp_path)
        assert set(c.run_all().values()) == {"DESTROYED"}
        assert len(c.store.rows("finding", "pay", status="ACCEPTED", limit=5000)) == 1200
