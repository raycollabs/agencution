from __future__ import annotations

import io
import json
import tarfile
import threading
import time

import pytest

from agencution.boxes import (
    ActionDeniedError, Actor, BoxSpec, OutputRefusedError,
    StaleContinuationError, folder_digest,
)
from agencution.boxes import controller as controller_module
from agencution.boxes.docker import unpack
from agencution.stores import StoreConflictError, StoreUnavailableError

IMAGE = "python:3.13.7-slim-bookworm"
AGENT = Actor("agent-7")
PRIYA = Actor("priya", frozenset({"operator"}), person=True)
GOOD = """
import json, pathlib
text = pathlib.Path("/in/log.txt").read_text()
out = pathlib.Path("/out"); (out / "note.txt").write_text(text)
json.dump({"findings": [
  {"key": "d", "kind": "DEFECT", "title": "Refund posts twice", "statement": text,
   "evidence": [{"file": "note.txt", "locator": {"line": 1}}]},
  {"key": "m", "kind": "METRIC", "title": "Refund rows", "statement": "2 rows",
   "evidence": [{"file": "note.txt"}], "links": [{"relation": "SUPPORTS", "finding": "d"}]}],
  "continuation": {"done": ["triage"], "remaining": ["fix"], "next_action": "fix"}},
  open("/out/manifest.json", "w"))
"""


def spec(code=GOOD, **changes):
    return BoxSpec(image=IMAGE, command=("python", "-c", code), **{"seconds": 30, **changes})


@pytest.fixture
def source(tmp_path):
    folder = tmp_path / "source"
    folder.mkdir()
    (folder / "log.txt").write_text("PAY-101 has two refund rows of 50 USD")
    return folder


def ask(controller, source, code=GOOD, kind="work", **changes):
    keys = {k: changes.pop(k) for k in ("request_key", "workflow_id", "parent_id") if k in changes}
    return controller.request(tenant="oil", kind=kind, goal="Check PAY-101", source=source,
                              actor=AGENT, spec=spec(code, **changes), **keys)


class TestLifecycle:
    @pytest.mark.parametrize("kind", ["filesystem", "sqlite", "postgres"])
    def test_box_submits_and_is_gone(self, build, make, source, kind):
        # Sample: Run E-1. Check 2 findings, 2 files, the accepted METRIC, no container and no staging folder.
        c = build(make(kind))
        row = ask(c, source)
        assert c.run_all() == {row.id: "DESTROYED"}
        found = {f.kind: f for f in c.store.rows("finding", "oil")}
        assert (found["DEFECT"].status, found["METRIC"].status) == ("PROPOSED", "ACCEPTED")
        files = c.store.rows("artifact", "oil")
        assert c.artifacts.get("oil", next(f for f in files if f.path == "note.txt").digest) == \
            (source / "log.txt").read_bytes()
        states = [e.state for e in c.store.rows("execution_event", "oil")]
        assert states == ["APPROVED", "RUNNING", "SUBMITTING", "SUBMITTED", "DESTROYED"]
        assert c.runtime.names() == [] and list(c.staging.iterdir()) == []

    def test_failed_command(self, build, source):
        # Sample: The command prints a password and returns 3. Check EXIT_3, no password, and no box.
        c = build()
        row = ask(c, source, "print('password=hunter2hunter2'); raise SystemExit(3)")
        assert c.run_all() == {row.id: "FAILED"}
        event = c.store.rows("execution_event", "oil")[-1]
        assert event.reason_code == "EXIT_3" and "hunter2" not in event.note
        assert c.runtime.names() == []

    def test_deadline(self, build, source):
        # Sample: The command sleeps 60 s with a limit of 2 s. Check DEADLINE before 20 s.
        c = build()
        row = ask(c, source, "import time; time.sleep(60)", seconds=2)
        start = time.monotonic()
        assert c.run_all() == {row.id: "FAILED"} and time.monotonic() - start < 20
        assert c.get("oil", row.id).reason_code == "DEADLINE"

    def test_person_stops_box(self, build, source):
        # Sample: Priya stops a running box. Check CANCELLED, her reason, and no box.
        c = build()
        row = ask(c, source, "import time; time.sleep(60)")
        worker = threading.Thread(target=c.run_all)
        worker.start()
        while not c.runtime.names():
            time.sleep(0.1)
        c.stop("oil", row.id, PRIYA, "Wrong input")
        worker.join(30)
        assert not worker.is_alive() and c.runtime.names() == []
        event = c.store.rows("execution_event", "oil")[-1]
        assert (event.state, event.actor, event.note) == ("CANCELLED", "priya", "Wrong input")

    def test_controller_restart(self, build, source):
        # Sample: Stop controller 1 with a running, a submitting and a submitted box. Check LOST and two DESTROYED.
        one = build(lease_seconds=0.2)
        rows = [ask(one, source, request_key=str(n)) for n in range(3)]
        held = [one.claim() for _ in rows]
        one.runtime.start("oil", held[0].id, spec(), one._folder("oil", held[0].id) / "in")
        real = controller_module.submit
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(controller_module, "submit", lambda *a: (_ for _ in ()).throw(SystemExit()))
            with pytest.raises(SystemExit):
                one.execute(held[1])
            patch.setattr(controller_module, "submit",
                          lambda *a: (real(*a), (_ for _ in ()).throw(SystemExit())))
            with pytest.raises(SystemExit):
                one.execute(held[2])
        assert len(one.runtime.names()) == 3
        time.sleep(0.3)
        two = build(one.store)
        assert two.recover() == {held[0].id: "LOST", held[1].id: "DESTROYED", held[2].id: "DESTROYED"}
        assert two.runtime.names() == [] and len(two.store.rows("submission", "oil")) == 2
        assert two.recover() == {}
        again = two.retry("oil", held[0].id, source, spec())
        assert (again.parent_id, again.attempt) == (held[0].id, 2)

    def test_two_controllers_one_claim(self, build, make, source):
        # Sample: Two controllers claim one box in PostgreSQL. One gets it.
        from agencution.stores import PostgresStore

        one = build(make("postgres"))
        two = build(PostgresStore(one.store.url))
        ask(one, source)
        got, gate = [], threading.Barrier(2)

        def claim(c):
            gate.wait()
            got.append(c.claim())

        workers = [threading.Thread(target=claim, args=(c,)) for c in (one, two)]
        [w.start() for w in workers]
        [w.join() for w in workers]
        two.store.close()
        assert sum(g is not None for g in got) == 1

    def test_limit_of_active_boxes(self, build, source, monkeypatch):
        # Sample: Run 12 boxes with a limit of 3. Never see more than 3. Check 12 DESTROYED.
        c, seen = build(), []
        for n in range(12):
            ask(c, source, request_key=str(n))
        real = c.runtime.run
        monkeypatch.setattr(c.runtime, "run", lambda *a: (seen.append(len(c.runtime.names())), real(*a))[1])
        assert list(c.run_all(3).values()) == ["DESTROYED"] * 12
        assert max(seen) <= 3


class TestSubmit:
    def test_same_file_at_once(self, tmp_path):
        # Sample: Six boxes store the same file at the same time, 100 times. Check no error, 100 files and no .tmp file.
        import hashlib
        from concurrent.futures import ThreadPoolExecutor

        from agencution.boxes import FolderArtifacts

        store = FolderArtifacts(tmp_path / "a")
        with ThreadPoolExecutor(6) as pool:
            for n in range(100):
                source = tmp_path / "one.txt"
                source.write_text(str(n))
                digest = hashlib.sha256(source.read_bytes()).hexdigest()
                gate = threading.Barrier(6)
                list(pool.map(lambda _: (gate.wait(), store.put("oil", source, digest)), range(6)))
        files = [p for p in (tmp_path / "a").rglob("*") if p.is_file()]
        assert len(files) == 100 and not [p for p in files if p.suffix == ".tmp"]

    def test_store_down(self, build, source, monkeypatch):
        # Sample: The store stops at submission. Check that the output waits. Recover. Check one submission.
        c = build(lease_seconds=0.2)
        row = ask(c, source)
        real, down = c.store.write, []

        def write(*operations):
            if len(operations) > 5:
                down.append(1)
                if len(down) == 1:
                    raise StoreUnavailableError("down")
            real(*operations)

        monkeypatch.setattr(c.store, "write", write)
        assert c.run_all() == {row.id: "WAITING"}
        assert c.store.rows("finding", "oil") == []
        time.sleep(0.3)
        assert c.recover() == {row.id: "DESTROYED"}
        assert len(c.store.rows("submission", "oil")) == 1

    def test_storage_error_holds(self, build, source, monkeypatch):
        # Sample: The artifact disk is full. Check HOLD. Free space. Check DESTROYED.
        c = build(lease_seconds=0.2)
        row = ask(c, source)
        with monkeypatch.context() as patch:
            patch.setattr(c.artifacts, "put", lambda *a: (_ for _ in ()).throw(OSError("full")))
            assert c.run_all() == {row.id: "HOLD"}
        time.sleep(0.3)
        assert c.recover() == {row.id: "DESTROYED"}

    @pytest.mark.parametrize(("code", "text"), [
        ("pass", "no manifest"),
        ("open('/out/manifest.json','w').write('{}'); open('/out/k','w').write('AKIA'+'A'*16)", "secret"),
        ("import json; json.dump({'findings':[{'kind':'FACT','title':'a','statement':'b'}]},"
         "open('/out/manifest.json','w'))", "needs evidence"),
        ("import json; json.dump({'findings':[{'kind':'RISK','title':'a','statement':'b','status':'ACCEPTED'}]},"
         "open('/out/manifest.json','w'))", "Invalid finding"),
        ("import json; open('/out/a','w').write('x'); json.dump({'files':{'a':'0'*64}},"
         "open('/out/manifest.json','w'))", "differs"),
    ])
    def test_bad_manifest_holds(self, build, source, code, text):
        # Sample: The box writes a key, a FACT with no source, or its own ACCEPTED status. Check HOLD and no finding.
        c = build()
        row = ask(c, source, code)
        assert c.run_all() == {row.id: "HOLD"}
        assert text in c.store.rows("execution_event", "oil")[-1].note
        assert c.store.rows("finding", "oil") == []
        c.stop("oil", row.id, PRIYA, "Discard")
        assert c.runtime.names() == []


class TestIsolation:
    def test_escape_attempts(self, build, source):
        # Sample: Try the network, the host input, the root disk, the Docker socket and root rights. Check 5 refusals.
        code = """
import json, os, socket
bad = []
def attempt(name, action):
    try: action(); bad.append(name)
    except OSError: pass
attempt("net", lambda: socket.create_connection(("1.1.1.1", 53), 2))
attempt("meta", lambda: socket.create_connection(("169.254.169.254", 80), 2))
attempt("host", lambda: socket.create_connection(("host.docker.internal", 80), 2))
attempt("in", lambda: open("/in/log.txt", "a"))
attempt("root", lambda: open("/etc/x", "w"))
attempt("sock", lambda: os.stat("/var/run/docker.sock"))
attempt("uid", lambda: os.setuid(0))
assert not bad, bad
json.dump({}, open("/out/manifest.json", "w"))
"""
        c = build()
        row = ask(c, source, code)
        assert c.run_all() == {row.id: "DESTROYED"}, c.store.rows("execution_event", "oil")[-1]

    def test_output_quota(self, build, source):
        # Sample: Write 5 MB with a limit of 1 MB. Check FAILED and no stored file.
        c = build()
        row = ask(c, source, "open('/out/big','wb').write(b'0'*5_000_000)", output_mb=1)
        assert c.run_all() == {row.id: "FAILED"} and c.store.rows("artifact", "oil") == []

    @pytest.mark.parametrize("name", ["../x", "/x", "C:x", "a/../../x", "a\\b"])
    def test_unsafe_archive_path(self, tmp_path, name):
        # Sample: Unpack the name ../x. Check a refusal and no file.
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as archive:
            archive.addfile(tarfile.TarInfo(name), io.BytesIO())
        with pytest.raises(OutputRefusedError):
            unpack(data.getvalue(), tmp_path / "t", 1000)

    def test_link_refused(self, build, source):
        # Sample: The box links /out/x to /etc/passwd. Check OUTPUT_REFUSED.
        c = build()
        row = ask(c, source, "import os; os.symlink('/etc/passwd','/out/x')")
        assert c.run_all() == {row.id: "FAILED"}
        assert c.get("oil", row.id).reason_code == "OUTPUT_REFUSED"


class TestApproval:
    def test_person_approves_exact_digest(self, build, source):
        # Sample: An agent and the requester cannot approve. Priya approves the exact digest. The box runs.
        c = build()
        row = ask(c, source, kind="release")
        assert c.run_all() == {} and row.state == "REQUESTED"
        digest = c.request_digest(row)
        for actor in (AGENT, Actor("agent-7", frozenset({"operator"}), person=True),
                      Actor("sam", frozenset({"viewer"}), person=True)):
            with pytest.raises(ActionDeniedError):
                c.approve("oil", row.id, digest, actor, "Yes")
        with pytest.raises(StoreConflictError):
            c.approve("oil", row.id, "0" * 64, PRIYA, "Yes")
        c.approve("oil", row.id, digest, PRIYA, "Reviewed")
        assert c.run_all() == {row.id: "DESTROYED"}

    def test_input_changed_after_approval(self, build, source):
        # Sample: Change the staged input after approval. Check INPUT_CHANGED and no box start.
        c = build()
        row = ask(c, source)
        (c._folder("oil", row.id) / "in" / "log.txt").write_text("Other")
        assert c.run_all() == {row.id: "FAILED"}
        assert c.get("oil", row.id).reason_code == "INPUT_CHANGED"

    def test_request_key(self, build, source):
        # Sample: Send key K-1 two times. Check one box. Send another input with K-1. Check a conflict.
        c = build()
        assert ask(c, source, request_key="K-1").id == ask(c, source, request_key="K-1").id
        (source / "log.txt").write_text("Other")
        with pytest.raises(StoreConflictError):
            ask(c, source, request_key="K-1")


class TestContinuation:
    def test_next_box(self, build, source):
        # Sample: Box 1 ends triage. Read next action fix and one accepted finding. A new input is stale.
        c = build()
        row = ask(c, source, workflow_id="W-1")
        c.run_all()
        held = c.continuation("oil", "W-1", 1, folder_digest(source))
        assert held["continuation"].next_action == "fix"
        assert [f.kind for f in held["findings"]] == ["METRIC"]
        with pytest.raises(StaleContinuationError):
            c.continuation("oil", "W-1", 1, "b" * 64)
        assert json.dumps(row.goal)


class TestExtend:
    def test_more_time(self, build, source):
        # Sample: Box E-1 has 3 s and needs 6 s. Priya adds 10 s. Check DESTROYED and one audit event.
        c = build()
        object.__setattr__(c.policy, "max_seconds", 30)
        slow = BoxSpec(image=IMAGE, seconds=3, command=(
            "python", "-c", "import time; time.sleep(6); open('/out/manifest.json','w').write('{}')"))
        row = c.request(tenant="oil", kind="work", goal="Slow", spec=slow, source=source, actor=Actor("a"))
        priya, result = Actor("priya", frozenset({"operator"}), person=True), []
        worker = threading.Thread(target=lambda: result.append(c.run(row)))
        worker.start()
        end = time.monotonic() + 20
        while c.get("oil", row.id).state != "RUNNING" and time.monotonic() < end:
            time.sleep(0.02)
        with pytest.raises(ActionDeniedError):
            c.extend("oil", row.id, 10, Actor("agent", frozenset({"operator"})), "More")
        with pytest.raises(ActionDeniedError):
            c.extend("oil", row.id, 28, priya, "Too much")
        c.extend("oil", row.id, 10, priya, "Large input")
        worker.join(40)
        assert result == ["DESTROYED"]
        event = c.store.one("execution_event", "oil", execution_id=row.id, event_type="EXTENDED")
        assert (event.actor, event.reason_code, event.note) == ("priya", "ADD_10", "Large input")

    def test_dead_letters(self, build, source):
        # Sample: E-1 returns 3. Check it in the list. Request a retry. Check an empty list.
        c = build()
        bad = BoxSpec(image=IMAGE, command=("python", "-c", "raise SystemExit(3)"))
        row = c.request(tenant="oil", kind="work", goal="Bad", spec=bad, source=source, actor=Actor("a"))
        assert c.run(row) == "FAILED" and [r.id for r in c.dead_letters("oil")] == [row.id]
        c.retry("oil", row.id, source, bad)
        assert c.dead_letters("oil") == []
