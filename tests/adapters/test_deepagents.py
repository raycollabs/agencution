from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agencution.boxes import Actor, BoxSpec, SessionEndedError

IMAGE = "python:3.13.7-slim-bookworm"
KEY = "sk-" + "a1B2" * 8
LEDGER = '''entries = []


def refund(order, amount):
    entries.append((order, -amount))
    entries.append((order, -amount))
'''
CHECK = '''import ledger
ledger.refund("PAY-101", 50)
assert ledger.entries == [("PAY-101", -50)], ledger.entries
print("tests pass")
'''


@pytest.fixture
def source(tmp_path):
    folder = tmp_path / "source"
    folder.mkdir()
    (folder / "ledger.py").write_text(LEDGER, newline="\n")
    (folder / "check.py").write_text(CHECK, newline="\n")
    return folder


@pytest.fixture
def start(build, source):
    adapter = pytest.importorskip("agencution.adapters.deepagents", exc_type=ImportError)
    boxes = []

    def new(**changes):
        # Sample: Open one session box with a work folder of 100 MB. Return the controller, the row and the adapter.
        c = build()
        spec = BoxSpec(image=IMAGE, command=(), session=True, **{"seconds": 120, "work_mb": 100, **changes})
        row = c.request(tenant="oil", kind="work", goal="Correct PAY-101", spec=spec, source=source,
                        actor=Actor("agent-7"))
        session = c.open(row)
        boxes.append(session)
        return c, row, adapter.AgencutionSandbox(session)

    yield new
    for session in boxes:
        session.abort()


def record(c, row):
    held = next(a for a in c.store.rows("artifact", "oil", execution_id=row.id) if a.path == "session.jsonl")
    return c.artifacts.get("oil", held.digest).decode()


def scripted(steps, seen):
    # Sample: Pass one execute step. The first reply calls execute. The second reply is "Done". Keep each last message.
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class Scripted(BaseChatModel):
        @property
        def _llm_type(self):
            return "scripted"

        def bind_tools(self, tools, **_):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **_):
            seen.append(str(messages[-1].content))
            n = len(seen) - 1
            calls = [{"name": steps[n][0], "args": steps[n][1], "id": f"c{n}"}] if n < len(steps) else []
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="" if calls else "Done", tool_calls=calls))])

    return Scripted()


class TestDeepAgents:
    def test_file_tools(self, start):
        # Sample: Write, read, edit, list and search /work/app/ledger.py. Each tool gives the expected result.
        _, _, box = start()
        path = "/work/app/ledger.py"
        assert box.write(path, LEDGER).error is None
        assert "def refund" in box.read(path).file_data["content"]
        assert box.edit(path, "def refund(order, amount)", "def refund(order, amount, fee=0)").error is None
        assert "fee=0" in box.download_files([path])[0].content.decode()
        assert [e["path"].rstrip("/") for e in box.ls("/work").entries] == ["/work/app"]
        assert [m["line"] for m in box.grep("fee=0", "/work").matches] == [4]
        assert "ledger.py" in str(box.glob("**/*.py", "/work").matches)
        large = "x = 1\n" * 30_000
        assert box.write("/work/large.py", large).error is None
        assert box.edit("/work/large.py", large, "y = 2\n" * 30_000).error is None
        assert box.download_files(["/work/large.py"])[0].content == b"y = 2\n" * 30_000

    def test_large_and_empty_files(self, start):
        # Sample: Move 1500000 random bytes and an empty file with a strange name. The bytes do not change.
        _, _, box = start()
        data, name = os.urandom(1_500_000), "/work/it's a $(file) -n.bin"
        done = box.upload_files([(name, data), ("/work/empty", b"")])
        assert [d.error for d in done] == [None, None]
        assert [f.content for f in box.download_files([name, "/work/empty"])] == [data, b""]

    def test_unsafe_path_is_refused(self, start):
        # Sample: Upload /work/../etc/x, x, /in/x, /work and /work/a. Only /work/a arrives.
        _, _, box = start()
        paths = ["/work/../etc/x", "x", "/in/x", "/work", "/work/a"]
        assert [d.error for d in box.upload_files([(p, b"1") for p in paths])] == \
            ["invalid_path", "invalid_path", "permission_denied", "is_directory", None]
        assert [d.error for d in box.download_files(["/work/none", "/work", "/proc/1/environ"])] == \
            ["file_not_found", "is_directory", "permission_denied"]

    def test_no_network_and_no_key(self, start, monkeypatch):
        # Sample: The host has a model key. The box does not have it. A connection to 1.1.1.1 fails.
        monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)
        _, _, box = start()
        assert KEY not in box.execute("env; cat /proc/[0-9]*/environ 2>/dev/null").output
        code = "import socket; socket.create_connection(('1.1.1.1', 443), 3)"
        assert box.execute(f'python -c "{code}"').exit_code == 1

    def test_limits(self, start):
        # Sample: "sleep 60" with timeout 1 gives 124. The box continues. The command count ends with 126.
        c, _, box = start()
        slow = box.execute("sleep 60", timeout=1)
        assert slow.exit_code == 124 and "limit of 1 seconds" in slow.output
        assert box.execute("echo ok", timeout=0).output == "ok\n"
        object.__setattr__(c.policy, "max_commands", 2)
        assert box.execute("echo ok").exit_code == 126

    def test_ended_box_stops_agent(self, start):
        # Sample: The box has 3 s. The agent runs "sleep 60". Raise SessionEndedError, so the agent stops.
        c, row, box = start(seconds=3)
        for _ in range(2):
            with pytest.raises(SessionEndedError):
                box.execute("sleep 60")
        assert box.close() == "FAILED" and c.get("oil", row.id).reason_code == "DEADLINE"

    def test_close_with_and_without_findings(self, start):
        # Sample: Box 1 closes with one DEFECT. Box 2 has only a file. Box 3 has its own manifest. All end DESTROYED.
        found = [{"key": "d", "kind": "DEFECT", "title": "Refund posts twice", "statement": "Two rows",
                  "evidence": [{"file": "ledger.py", "locator": {"line": 6}}]}]
        own = json.dumps({"findings": [{**found[0], "title": "Own finding"}]})
        titles = []
        for given, manifest in ((found, None), (None, None), (None, own)):
            c, row, box = start()
            box.execute("cp /in/ledger.py /out/")
            if manifest:
                box.write("/out/manifest.json", manifest)
            assert box.close(given) == "DESTROYED"
            assert "ledger.py" in [a.path for a in c.store.rows("artifact", "oil", execution_id=row.id)]
            titles.append([f.title for f in c.store.rows("finding", "oil", execution_id=row.id)])
        assert titles == [["Refund posts twice"], [], ["Own finding"]]

    def test_record_hides_encoded_secrets(self, start):
        # Sample: Write, edit and download a file with a test key. session.jsonl has no key, also not as base64.
        c, row, box = start()
        box.write("/work/a.txt", f"key {KEY}")
        assert box.edit("/work/a.txt", f"key {KEY}", f"new {KEY}").error is None
        assert KEY.encode() in box.download_files(["/work/a.txt"])[0].content
        assert box.close() == "DESTROYED"
        text = record(c, row)
        assert KEY not in text and "[REDACTED]" in text and "upload /work/a.txt" in text
        assert not any(base64.b64encode((" " * n + KEY).encode())[4:-4].decode() in text for n in range(3))

    def test_large_result_is_kept(self, start):
        # Sample: A command prints 120000 characters. Store them in /tmp/agent. The agent finds the last line there.
        _, _, box = start()
        from deepagents import create_deep_agent

        seen = []
        create_deep_agent(model=scripted([
            ("execute", {"command": "seq 100000 120000; echo last-line-7"}),
            ("grep", {"pattern": "last-line-7", "path": "/tmp/agent/large_tool_results"}),  # noqa: S108
        ], seen), backend=box.backend()).invoke({"messages": [{"role": "user", "content": "Read the log"}]})
        assert "/tmp/agent/large_tool_results" in seen[1] and len(seen[1]) < 20_000  # noqa: S108
        assert "large_tool_results/" in seen[2]

    def test_agent_corrects_defect(self, build, source):
        # Sample: The scripted model copies the project, removes the second refund row and runs the tests. ledger.py is stored.
        pytest.importorskip("deepagents")
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples"))
        try:
            from deep_agent import correct
        finally:
            sys.path.pop(0)
        double = "    entries.append((order, -amount))\n"
        seen = []
        model = scripted([
            ("execute", {"command": "cp /in/* /work/ && python check.py"}),
            ("read_file", {"file_path": "/work/ledger.py"}),
            ("edit_file", {"file_path": "/work/ledger.py", "old_string": double * 2, "new_string": double}),
            ("execute", {"command": "python check.py && cp ledger.py /out/"}),
        ], seen)
        c = build()
        item, state = correct(c, source, "The refund posts two times", model)
        assert state == "DESTROYED", c.get("demo", item).reason_code
        assert "AssertionError" in seen[1] and "tests pass" in seen[4]
        held = next(a for a in c.store.rows("artifact", "demo") if a.path == "ledger.py")
        assert c.artifacts.get("demo", held.digest).decode() == LEDGER.replace(double * 2, double)
        assert c.runtime.names() == []


class TestCore:
    def test_core_has_no_langchain(self):
        # Sample: Import the boxes and the command line in a new process. No LangChain module is loaded.
        code = ("import sys, agencution.boxes, agencution.app, agencution.adapters; "
                "print([m for m in sys.modules if m.startswith(('langchain', 'langgraph', 'deepagents'))])")
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        assert done.stdout.strip() == "[]"
