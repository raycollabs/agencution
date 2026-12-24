from __future__ import annotations

import hashlib
import io
import json
import secrets
import subprocess
import sys
import time

import pytest

from agencution.app import App, main, serve_mcp
from agencution.stores import open_store

CODE = "import json; json.dump({'findings':[{'kind':'RISK','title':'Refund risk','statement':'Two rows'}]},open('/out/manifest.json','w'))"


@pytest.fixture
def config(tmp_path):
    # Sample: Write agencution.toml with template check, input march and policy auto_run check.
    (tmp_path / "inputs/march").mkdir(parents=True)
    path = tmp_path / "agencution.toml"
    path.write_text(f"""
tenant = "oil"
store = "sqlite:work/agencution.db"
[policy]
auto_run = ["check"]
[runtime]
namespace = "cli-{secrets.token_hex(4)}"
[templates.check]
image = "python:3.13.7-slim-bookworm"
command = ["python", "-c", {json.dumps(CODE)}]
[templates.release]
image = "python:3.13.7-slim-bookworm"
command = ["true"]
""")
    return path


class TestCommandLine:
    def test_run_search_copy(self, config, tmp_path, capsys):
        # Sample: Run template check. Find "refund". Copy the store to files. Check the same finding.
        assert main(["--config", str(config), "run", "check", "march", "--goal", "Check"]) == 0
        held = json.loads(capsys.readouterr().out)
        assert held["state"] == "DESTROYED" and len(held["findings"]) == 1
        assert main(["--config", str(config), "search", "refund"]) == 0
        assert json.loads(capsys.readouterr().out)[0]["finding"]["id"] == held["findings"][0]
        target = f"filesystem:{tmp_path / 'copy'}"
        assert main(["copy", f"sqlite:{tmp_path / 'work/agencution.db'}", target]) == 0
        store = open_store(target)
        assert [f.id for f in store.rows("finding", "oil")] == held["findings"]
        store.close()


    def test_user_and_source(self, config, tmp_path, capsys):
        # Sample: Add operator priya two times. Check one user, the hash of the last token only, and the source file name in a search.
        for _ in range(2):
            assert main(["--config", str(config), "user", "priya"]) == 0
            token = capsys.readouterr().out.strip()
        text = (tmp_path / "work/users.json").read_text()
        users = json.loads(text)
        assert len(users) == 1 and token not in text and users[0]["roles"] == ["operator"]
        assert users[0]["token_sha256"] == hashlib.sha256(token.encode()).hexdigest()
        config.write_text(config.read_text().replace("'statement':'Two rows'", "'statement':'Two rows','evidence':[{'file':'log.txt','locator':{'line':3}}]")
                          .replace("import json;", "import json; open('/out/log.txt','w').write('x');"))
        assert main(["--config", str(config), "run", "check", "march", "--goal", "Check"]) == 0
        capsys.readouterr()
        main(["--config", str(config), "search", "refund"])
        source = json.loads(capsys.readouterr().out)[0]["evidence"][0]
        assert (source["file"], source["locator"]) == ("log.txt", {"line": 3})

    def test_search_during_serve(self, config, capfd):
        # Sample: The dashboard runs. Search "refund" in another terminal. Check the finding. A run gives one clear line.
        assert main(["--config", str(config), "run", "check", "march", "--goal", "Check"]) == 0
        app = App(config)
        capfd.readouterr()
        try:
            assert main(["--config", str(config), "search", "refund"]) == 0
            assert json.loads(capfd.readouterr().out)[0]["finding"]["title"] == "Refund risk"
            assert main(["--config", str(config), "run", "check", "march", "--goal", "Check"]) == 2
            assert "agencution serve" in capfd.readouterr().err
        finally:
            app.controller.store.close()

    def test_new_postgres_database(self, config, postgres_url, capfd):
        # Sample: The database is new. A run says "agencution setup". Run setup two times. Check DESTROYED.
        import psycopg

        name = "a_" + secrets.token_hex(6)
        with psycopg.connect(postgres_url + "postgres", autocommit=True) as admin:
            admin.execute(f"CREATE DATABASE {name}")
        config.write_text(config.read_text().replace("sqlite:work/agencution.db", postgres_url + name))
        run = ["--config", str(config), "run", "check", "march", "--goal", "Check"]
        assert main(run) == 2 and "agencution setup" in capfd.readouterr().err
        assert main(["--config", str(config), "setup"]) == main(["--config", str(config), "setup"]) == 0
        capfd.readouterr()
        assert main(run) == 0 and json.loads(capfd.readouterr().out)["state"] == "DESTROYED"

    @pytest.mark.parametrize(("args", "text"), [
        (["run", "absent", "march", "--goal", "x"], "template"), (["run", "check", "../x", "--goal", "x"], "input folder"),
        (["search", "?"], "words"), (["--config", "absent.toml", "search", "x"], "absent.toml")])
    def test_clear_error(self, config, capfd, args, text):
        # Sample: Run a template that is absent. Check code 2 and one line of text.
        main(["--config", str(config), "setup"])
        capfd.readouterr()
        assert main(["--config", str(config), *args]) == 2
        error = capfd.readouterr().err
        assert text in error and len(error.strip().splitlines()) == 1


class TestMcp:
    @pytest.mark.parametrize("line", [
        '{"id": 1, "method": "initialize", "params": [1]}', '{"id": 1, "method": "tools/call", "params": "x"}',
        '{"id": 1, "method": "tools/call", "params": {"name": [], "arguments": [1]}}', "[" * 200_000, "{"],
        ids=["list", "text", "wrong-name", "nested", "cut"])
    def test_damaged_message(self, line):
        # Sample: Send params as a list. Check one error. Then send ping. Check its answer.
        target = io.StringIO()
        serve_mcp(None, io.StringIO(line + '\n{"id": 2, "method": "ping"}\n'), target)
        first, second = map(json.loads, target.getvalue().splitlines())
        assert ("error" in first or first["result"]["isError"]) and second["result"] == {}

    def test_agent_requests_box(self, config):
        # Sample: An agent lists 3 tools, requests check and reads its finding. It cannot approve or leave the input folder.
        process = subprocess.Popen(
            [sys.executable, "-m", "agencution.app", "--config", str(config), "serve", "--mcp", "--port", "0"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

        def send(method, **params):
            process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n")
            process.stdin.flush()
            return json.loads(process.stdout.readline())["result"]

        def call(name, **arguments):
            result = send("tools/call", name=name, arguments=arguments)
            text = result["content"][0]["text"]
            return text if result["isError"] else json.loads(text)

        try:
            assert send("initialize")["serverInfo"]["name"] == "agencution"
            assert {t["name"] for t in send("tools/list")["tools"]} == {"request_box", "box_status", "search_findings"}
            assert "Unknown tool" in call("approve", id="E-1")
            assert "not permitted" in call("request_box", template="check", input="../..", goal="x", request_key="a")
            wait = call("request_box", template="release", input="march", goal="Release", request_key="b")
            row = call("request_box", template="check", input="march", goal="Check", request_key="c")
            assert call("request_box", template="check", input="march", goal="Check", request_key="c")["id"] == row["id"]
            end = time.monotonic() + 40
            while (state := call("box_status", id=row["id"]))["state"] != "DESTROYED":
                assert time.monotonic() < end, state
                time.sleep(0.3)
            assert call("box_status", id=wait["id"])["state"] == "REQUESTED"
            assert call("search_findings", text="refund")[0]["finding"]["title"] == "Refund risk"
        finally:
            process.stdin.close()
            assert process.wait(30) == 0
