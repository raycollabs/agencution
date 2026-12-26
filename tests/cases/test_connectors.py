from __future__ import annotations

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from agencution.delivery import ConnectorError, GitHubPulls, GitRepository, JiraTickets
from agencution.delivery.git import Pull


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
                state["query"] = query
                names = [p["head"]["ref"] if isinstance(p["head"], dict) else p["head"] for p in state["pulls"]]
                return self.send(200, [p for p, n in zip(state["pulls"], names, strict=True) if "acme:" + n == query["head"][0]])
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
            state["path"] = self.path
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.endswith("/comment"):
                state["comments"].append(body)
                return self.send(201, {})
            if self.path.endswith("/transitions"):
                state["done"], state["moves"] = body["transition"]["id"] == "31", state["moves"] + 1
                return self.send(204)
            if "head" in body:
                body |= {"head": {"ref": body["head"], "sha": "C-1"}, "base": {"ref": body["base"]}}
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
        assert pulls.find("agencution/pay-101").url == made and pulls.find("other") is None
        state["pulls"][0]["state"] = "closed"
        state["pulls"].append({**state["pulls"][0], "state": "open", "html_url": "https://github.example/open"})
        assert pulls.find("agencution/pay-101").url == "https://github.example/open"

    def test_github_merged_pull(self, server):
        # Sample: The newest PR of the branch is merged into main as S-2. Check its state, head, base and S-2. A closed PR has no merged commit.
        url, state = server
        state["pulls"] = [
            {"head": {"sha": sha, "ref": "agencution/pay-101"}, "base": {"ref": "main"}, "state": "closed",
             "html_url": "u", "merged_at": at, "merge_commit_sha": made}
            for sha, at, made in [("C-2", "2026-12-25", "S-2"), ("C-1", None, "T-1")]]
        pulls = GitHubPulls("acme/pay", "token", url)
        assert pulls.find("agencution/pay-101") == Pull("u", "merged", "C-2", "main", "S-2")
        del state["pulls"][0]
        assert pulls.find("agencution/pay-101") == Pull("u", "closed", "C-1", "main", None)

    def test_github_check(self, server):
        # Sample: Set the commit C-2 to success with a long text. Check the address, the name and at most 140 characters.
        url, state = server
        GitHubPulls("acme/pay", "token", url).check("c2", "success", "x" * 200)
        assert state["path"] == "/repos/acme/pay/statuses/c2"
        sent = state["pulls"][0]
        assert (sent["state"], sent["context"], len(sent["description"])) == ("success", "agencution", 140)

    def test_landed(self, tmp_path):
        # Sample: Main gets A-1, a merge M of C-2, and A-2. Look for C-2 and get M. A-1 gives A-1. The first commit gives itself. C-3 is not on main and gives None.
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "r.git")], check=True)
        repo, change = GitRepository(tmp_path / "r.git"), tmp_path / "change"
        change.mkdir()
        tree = repo._git("mktree", data=b"").decode().strip()
        root = repo._git("commit-tree", tree, "-m", "Start").decode().strip()
        assert repo.set_branch("main", root)

        def add(base, name):
            for old in change.iterdir():
                old.unlink()
            (change / name).write_text(name)
            return repo.commit(base, change, (), name)

        first = add(root, "a1")
        fix, other = add(root, "c2"), add(root, "c3")
        merged = repo.merge(first, fix, "Merge")
        last = add(merged, "a2")
        assert repo.advance_main(last, root)
        assert [repo.landed(c) for c in (fix, first, root, merged, last, other)] == [merged, first, root, merged, last, None]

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
