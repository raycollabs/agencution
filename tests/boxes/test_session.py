from __future__ import annotations

import json
import threading
import time

import pytest

from agencution.boxes import (
    Actor, BoxSpec, CommandRefusedError, Policy, SessionEndedError,
)
from agencution.boxes.controller import _later
from agencution.stores import StoreConflictError, Update

IMAGE = "python:3.13.7-slim-bookworm"
PRIYA = Actor("priya", frozenset({"operator"}), person=True)
KEY = "sk-" + "a1B2" * 8
FACT = {"findings": [{
    "key": "lot", "kind": "FACT", "title": "Lot size", "statement": "One lot has 100 shares",
    "evidence": [{"file": "rules.txt", "locator": {"line": 1}}]}]}
FINISH = f"cp /in/rules.txt /out/ && echo '{json.dumps(FACT)}' > /out/manifest.json"


@pytest.fixture
def source(tmp_path):
    folder = tmp_path / "source"
    folder.mkdir()
    (folder / "rules.txt").write_text("lot_size = 100")
    return folder


def ask(controller, source, kind="work", **changes):
    spec = BoxSpec(image=IMAGE, command=(), session=True, **{"seconds": 60, **changes})
    return controller.request(tenant="oil", kind=kind, goal="Find the lot size", spec=spec,
                              source=source, actor=Actor("agent-7"))


def events(c, row, kind="COMMAND"):
    return c.store.rows("execution_event", "oil", execution_id=row.id, event_type=kind)


class TestSession:
    def test_state_stays_between_commands(self, build, source):
        # Sample: Write 7 to n in the work folder. Read n with a second command. Get 7.
        c = build()
        row = ask(c, source, work_mb=100)
        with c.open(row) as box:
            assert box.command("pwd; echo 7 > n").output == b"/work\n"
            assert box.command("cat n").output == b"7\n"
            bad = box.command("echo no >&2; exit 3")
            assert (bad.exit_code, bad.reason, bad.output) == (3, None, b"no\n")
            assert box.command("id -u; touch /x 2>/dev/null || echo fixed").output == b"65534\nfixed\n"
            box.command(FINISH)

    @pytest.mark.parametrize("kind", ["filesystem", "sqlite", "postgres"])
    def test_close_submits_and_destroys(self, build, make, source, kind):
        # Sample: Close with the fact "One lot has 100 shares". Find the fact and session.jsonl. Find no container.
        c = build(make(kind))
        row = ask(c, source)
        box = c.open(row)
        assert box.command(FINISH).exit_code == 0
        assert (box.close(), box.close()) == ("DESTROYED", "DESTROYED")
        assert [f.title for f in c.store.rows("finding", "oil")] == ["Lot size"]
        held = {a.path: a.digest for a in c.store.rows("artifact", "oil")}
        line = json.loads(c.artifacts.get("oil", held["session.jsonl"]))
        assert (line["command"], line["result"]) == (FINISH, "EXIT_0")
        assert line["command_digest"] == events(c, row)[0].args_digest
        assert c.runtime.names() == [] and list(c.staging.iterdir()) == []
        with pytest.raises(SessionEndedError, match="DESTROYED"):
            box.command("echo late")

    def test_delete_removes_command_text(self, build, make, source, tmp_path):
        # Sample: A command has the name Zanzibar. Delete the box. Find the name in no row and no file.
        c = build(make("sqlite"))
        row = ask(c, source)
        with c.open(row) as box:
            box.command("echo Zanzibar")
            box.command(FINISH)
        c.delete("oil", row.id, PRIYA, "The person asked for it")
        assert "Zanzibar" not in str(c.store.rows("execution_event", "oil"))
        assert not [p for p in (tmp_path / "artifacts").rglob("*")
                    if p.is_file() and b"Zanzibar" in p.read_bytes()]

    def test_old_controller_is_refused(self, build, source):
        # Sample: Controller 2 takes E-1. Controller 1 sends touch /tmp/x. The command does not run.
        c = build()
        row = ask(c, source)
        box = c.open(row)
        name, real, ran = c.runtime.name("oil", row.id), c.runtime.command, []
        c.runtime.command = lambda *a: (ran.append(a), real(*a))[1]
        now = c.get("oil", row.id)
        c.store.write(Update("execution", ("oil", row.id), {
            "generation": now.generation + 1, "owner": "controller-2", "lease_until": _later(30),
        }, {"generation": now.generation}))
        with pytest.raises(SessionEndedError):
            box.command("touch /tmp/x")
        assert box.close() == "RUNNING"
        assert ran == [] and events(c, row) == [] and c.runtime.running(name)

    def test_time_limit_ends_session(self, build, source):
        # Sample: Open a session with a limit of 3 s. Send "sleep 60". Check FAILED, DEADLINE and no box.
        c = build()
        row = ask(c, source, seconds=3)
        box = c.open(row)
        assert box.command("sleep 60").reason == "STOPPED"
        assert box.close() == "FAILED" and c.get("oil", row.id).reason_code == "DEADLINE"
        assert c.runtime.names() == []

    def test_command_limit_keeps_box(self, build, source):
        # Sample: Run 5 programs with a limit of 2 s. All 5 end. Then "echo ok" gives ok and the old file stays.
        c = build()
        row = ask(c, source)
        with c.open(row) as box:
            box.command("echo 7 > /tmp/n")
            slow = "for i in 1 2 3 4; do setsid sleep 77 & done; sleep 77"
            assert box.command(slow, seconds=2).reason == "TIME_LIMIT"
            left = box.command("cat /tmp/n; cat /proc/[0-9]*/cmdline | tr '\\0' ' ' | grep -c 'sleep 7[7]'")
            assert left.output == b"7\n0\n"
            box.command(FINISH)

    def test_process_storm(self, build, source):
        # Sample: A command makes programs without end. The session continues, or the box ends as BOX_STOPPED.
        c = build()
        row = ask(c, source)
        box = c.open(row)
        storm = "python -c \"\nimport os\nwhile True:\n  try: os.fork()\n  except OSError: pass\n\""
        result = box.command(storm, seconds=2)
        assert result.reason in ("TIME_LIMIT", "BOX_STOPPED")
        if result.reason == "TIME_LIMIT":
            assert box.command("echo ok").output == b"ok\n"
        box.abort()
        assert c.runtime.names() == []

    def test_large_command_and_output(self, build, source):
        # Sample: Send a command of 300000 bytes. It runs. Run "yes" for 1 s. Get 1000000 bytes and truncated.
        c = build()
        box = c.open(ask(c, source))
        assert box.command(f"x={'a' * 300_000}; echo ${{#x}}").output == b"300000\n"
        many = box.command("yes", seconds=1)
        assert (len(many.output), many.truncated, many.reason) == (1_000_000, True, "TIME_LIMIT")
        assert box.abort() == "FAILED"

    def test_events_hide_secrets(self, build, source):
        # Sample: Send a command with a test key. No event and no line of session.jsonl has the key.
        c = build()
        row = ask(c, source)
        with c.open(row) as box:
            assert KEY.encode() in box.command(f"echo {KEY}").output
            box.command(FINISH)
        assert c.get("oil", row.id).state == "DESTROYED"
        held = next(a for a in c.store.rows("artifact", "oil") if a.path == "session.jsonl")
        text = c.artifacts.get("oil", held.digest).decode()
        assert "[REDACTED]" in text and KEY not in text + str(c.store.rows("execution_event", "oil"))

    def test_reserved_file(self, build, source):
        # Sample: The box makes its own session.jsonl. Check FAILED with OUTPUT_REFUSED and no finding.
        c = build()
        row = ask(c, source)
        box = c.open(row)
        box.command(FINISH + "; echo false > /out/session.jsonl")
        assert box.close() == "FAILED" and c.get("oil", row.id).reason_code == "OUTPUT_REFUSED"
        assert c.store.rows("finding", "oil") == []

    def test_person_stops_session(self, build, source):
        # Sample: Priya stops E-1 during "sleep 60". The caller gets SessionEndedError. Check CANCELLED and no box.
        c = build()
        row = ask(c, source)
        box, got = c.open(row), []

        def call():
            try:
                box.command("sleep 60")
            except SessionEndedError as error:
                got.append(error)

        caller = threading.Thread(target=call)
        caller.start()
        time.sleep(1)
        c.stop("oil", row.id, PRIYA, "Wrong input")
        caller.join(30)
        assert len(got) == 1 and box.close() == "CANCELLED" and c.runtime.names() == []

    def test_error_in_block_aborts(self, build, source):
        # Sample: The caller raises KeyError in the block. Check FAILED, SESSION_ABORTED and no finding.
        c = build()
        row = ask(c, source)
        with pytest.raises(KeyError), c.open(row) as box:
            box.command(FINISH)
            raise KeyError("PAY-101")
        assert c.get("oil", row.id).reason_code == "SESSION_ABORTED"
        assert c.store.rows("finding", "oil") == [] and c.runtime.names() == []

    def test_worker_does_not_take_session(self, build, source):
        # Sample: A worker runs all boxes. Session box E-1 stays APPROVED. An unapproved box cannot open.
        c = build()
        row = ask(c, source)
        assert c.run_all() == {} and c.get("oil", row.id).state == "APPROVED"
        object.__setattr__(c.policy, "auto_run_kinds", frozenset())
        with pytest.raises(StoreConflictError):
            c.open(ask(c, source))

    def test_command_count(self, build, source):
        # Sample: The policy permits 2 commands. The third one is refused. The session still closes.
        c = build()
        object.__setattr__(c.policy, "max_commands", 2)
        row = ask(c, source)
        box = c.open(row)
        box.command("true")
        box.command(FINISH)
        for text in ("true", " ", "a\0b"):
            with pytest.raises(CommandRefusedError):
                box.command(text)
        assert box.close() == "DESTROYED" and len(events(c, row)) == 2

    def test_two_callers(self, build, source):
        # Sample: Four callers send 5 commands each. Each caller gets its own number. Check 20 events in order.
        c = build()
        row = ask(c, source)
        box, got = c.open(row), {}

        def call(n):
            got[n] = [box.command(f"echo {n}-{i}").output for i in range(5)]

        callers = [threading.Thread(target=call, args=(n,)) for n in range(4)]
        for caller in callers:
            caller.start()
        for caller in callers:
            caller.join()
        assert got == {n: [f"{n}-{i}\n".encode() for i in range(5)] for n in range(4)}
        assert len(events(c, row)) == 20 and box.abort() == "FAILED"


class TestSessionValues:
    def test_old_digest_stays(self):
        # Sample: A box spec of version 1 has no session field. Its digest does not change.
        old = BoxSpec(image="python:3.13", command=("true",))
        assert old.digest == "96e44e26fd93f15d3a134875ad0a8724bb15af025e5237254d3c6b2d6942f079"
        assert old.digest != BoxSpec(image="python:3.13", command=("true",), work_mb=1).digest

    def test_wrong_spec(self):
        # Sample: A session with a command, a box without a command, and a work folder of -1 MB are refused.
        for wrong in ({"command": ("true",), "session": True}, {"command": ()},
                      {"command": ("true",), "work_mb": -1}):
            with pytest.raises(ValueError, match="not valid|invalid"):
                BoxSpec(image="python:3.13", **wrong)
        assert Policy().max_commands == 1000
