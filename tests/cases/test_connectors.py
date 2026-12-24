from __future__ import annotations

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from agencution.delivery import ConnectorError, GitHubPulls, GitRepository, JiraTickets


@pytest.fixture
def server():
    # Sample: Start a local server that keeps Jira ticket PAY-101 and the pull requests of acme/pay.
    state = {"comments": [], "done": False, "moves": 0, "pulls": [], "auth": set(), "redirect": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def send(self, code, body=None, **headers):
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(code)
            for k, v in {"Content-Length": str(len(data)), **headers}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            state["auth"].add(self.headers["Authorization"])
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if state["redirect"]:
                return self.send(302, None, Location="/other")
            if url.path == "/other":
                state["followed"] = True
                return self.send(200, {})
            if url.path == "/repos/acme/pay/pulls":
                return self.send(200, [p for p in state["pulls"] if "acme:" + p["head"] == query["head"][0]])
            if url.path == "/rest/api/2/issue/PAY-101/comment":
                return self.send(200, {"comments": state["comments"]})
            if url.path == "/rest/api/2/issue/PAY-101/transitions":
                return self.send(200, {"transitions": [{"id": "11", "name": "Start"}, {"id": "31", "name": "Done"}]})
            if url.path == "/rest/api/2/issue/PAY-101":
                key = "done" if state["done"] else "new"
                return self.send(200, {"fields": {"summary": "Refund posts twice", "description": None,
                                                  "status": {"statusCategory": {"key": key}}}})
            self.send(404, {})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.endswith("/comment"):
                state["comments"].append(body)
                return self.send(201, {})
            if self.path.endswith("/transitions"):
                state["done"], state["moves"] = body["transition"]["id"] == "31", state["moves"] + 1
                return self.send(204)
            state["pulls"].append({**body, "html_url": f"https://github.example/{len(state['pulls']) + 1}"})
            self.send(201, state["pulls"][-1])

    web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{web.server_address[1]}", state
    web.shutdown()
    web.server_close()


class TestConnectors:
    def test_jira_close_once(self, server):
        # Sample: Read PAY-101. Close it two times. Check one comment and one transition to Done.
        url, state = server
        jira = JiraTickets(url, "bot@localhost", "token")
        assert (jira.read("PAY-101").title, jira.read("PAY-101").text) == ("Refund posts twice", "")
        for _ in range(2):
            jira.close("PAY-101", "k1", "Merged C-2")
        assert len(state["comments"]) == 1 and state["moves"] == 1 and state["done"]

    def test_github_pull(self, server):
        # Sample: Create a PR for agencution/pay-101. Find it by its branch. Another branch gives None. An open PR comes before a closed one.
        url, state = server
        pulls = GitHubPulls("acme/pay", "token", url)
        assert pulls.find("agencution/pay-101") is None
        made = pulls.create("agencution/pay-101", "main", "PAY-101", "Text")
        assert pulls.find("agencution/pay-101") == made and pulls.find("other") is None
        state["pulls"][0]["state"] = "closed"
        state["pulls"].append({**state["pulls"][0], "state": "open", "html_url": "https://github.example/open"})
        assert pulls.find("agencution/pay-101") == "https://github.example/open"

    def test_token_stays(self, server):
        # Sample: Refuse plain http to another host. Do not follow a redirect. The error does not show the token.
        url, state = server
        with pytest.raises(ValueError):
            GitHubPulls("acme/pay", "s3cret", "http://github.example")
        with pytest.raises(ValueError):
            GitHubPulls("acme/pay", "s3cret", "file://localhost/etc")
        state["redirect"] = True
        with pytest.raises(ConnectorError) as error:
            GitHubPulls("acme/pay", "s3cret", url).find("x")
        assert "followed" not in state and "s3cret" not in str(error.value)

    def test_remote_main(self, tmp_path):
        # Sample: Another person pushes C-9 to the remote main. A push that expects C-1 returns False. C-9 stays.
        def git(*args):
            subprocess.run(["git", *map(str, args)], check=True, capture_output=True)

        remote, local, change = tmp_path / "remote.git", tmp_path / "local.git", tmp_path / "change"
        git("init", "-q", "--bare", "-b", "main", remote)
        first = GitRepository(remote)
        change.mkdir()
        (change / "a.txt").write_text("1")
        tree = subprocess.run(["git", "-C", str(remote), "mktree"], input=b"", capture_output=True, check=True).stdout.decode().strip()
        root = first._git("commit-tree", tree, "-m", "Start").decode().strip()
        first.set_branch("main", root)
        git("clone", "-q", "--bare", remote, local)
        repo = GitRepository(local, remote="origin")
        base = repo.head()
        mine = repo.commit(base, change, (), "Mine")
        repo.set_branch("agencution/pay-101", mine)
        assert first.head("agencution/pay-101") == mine
        (change / "a.txt").write_text("2")
        other = first.commit(base, change, (), "Other")
        assert first.advance_main(other, base)
        assert repo.advance_main(mine, base) is False and first.head() == other
        assert repo.head() == other and not repo.contains(mine)
        (change / "a.txt").unlink()
        (change / "b.txt").write_text("3")
        last = repo.commit(other, change, (), "Next")
        assert repo.advance_main(last, other) and first.head() == last and repo.contains(last)
