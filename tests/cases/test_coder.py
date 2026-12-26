from __future__ import annotations

import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from agencution.app import App, main
from agencution.boxes import Actor, DockerRuntime
from agencution.dashboard import Dashboard, User
from agencution.dashboard.server import Session
from agencution.delivery import ConnectorError, Deliveries, DeliveryFlow, GitHubTickets, GitRepository, Ticket
from agencution.delivery.git import Pull
from agencution.delivery.setup import KINDS, specs

IMAGE = "python:3.13.7-slim-bookworm"
PRIYA = Actor("priya", frozenset({"operator"}), person=True)
BUG = "rows = []\n\n\ndef refund(order, usd):\n    rows.append((order, usd))\n    return len(rows)\n"
PROOF = ("import unittest\nimport refund\n\n\nclass T(unittest.TestCase):\n    def test_once(self):\n        refund.refund('PAY-1', 50)\n"
         "        self.assertEqual(refund.refund('PAY-1', 50), 1)\n")
SUBMIT = ("submit_test", {"code": PROOF, "title": "Refund posts twice", "statement": "refund() has no check for an equal order"})
GOOD = ("replace_text", {"path": "refund.py", "old": "    rows.append((order, usd))\n",
                         "new": "    if (order, usd) not in rows:\n        rows.append((order, usd))\n"})
DONE = ("finish", {"summary": "Added a check for an equal order"})
SETTINGS = {"github": "acme/pay", "image": IMAGE, "test_command": "python -m unittest discover -s tests -t .", "max_turns": 12}


class Tickets:
    def __init__(self):
        self.closed = {}

    def names(self):
        return [] if self.closed else ["GH-7"]

    def read(self, ticket_id):
        return Ticket(ticket_id, "Refund posts twice", "A retry of PAY-1 posts two refunds.")

    def close(self, ticket_id, key, text):
        self.closed[key] = text


class Pulls:
    def __init__(self):
        self.made = {}

    def find(self, branch):
        return Pull("https://github.example/1") if branch in self.made else None

    def check(self, commit, state, text):
        self.state = state

    def create(self, branch, base, title, body):
        self.made[branch] = body
        return "https://github.example/1"


@pytest.fixture
def flow(build, gateway, tmp_path):
    # Sample: Make a repository with refund.py and one passed test. The model server follows the script of the test.
    seed, bare = tmp_path / "seed", tmp_path / "repo.git"
    (seed / "tests").mkdir(parents=True)
    (seed / "refund.py").write_text(BUG, newline="\n")
    (seed / "tests/__init__.py").write_text("")
    (seed / "tests/test_old.py").write_text("import unittest\nclass O(unittest.TestCase):\n    def test_o(self):\n        import refund\n", newline="\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-C", str(seed)]
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "Start"]):
        subprocess.run(git + args, check=True, capture_output=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)], check=True, capture_output=True)
    c = build()
    object.__setattr__(c.policy, "auto_run_kinds", frozenset(KINDS))
    object.__setattr__(c.policy, "auto_accept_kinds", frozenset())
    c.runtime = DockerRuntime(c.runtime.namespace, container_runtime=c.runtime.container_runtime, proxy_image=IMAGE)
    c.gateway = gateway(c.store)
    made = specs(SETTINGS)
    return DeliveryFlow(c, GitRepository(bare), Tickets(), Pulls(), "pay", made["triage"], made["fix"], made["test"], max_fixes=2)


def show(flow, commit, name):
    return flow.repository._git("show", f"{commit}:{name}").decode()


def notes(flow):
    return [(e.execution_id, e.state, e.reason_code, e.note) for e in flow.store.rows("execution_event", "pay")]


def told_last(body):
    # Sample: The last message is a notice of the turns. Return the last tool result before it.
    return [m for m in body["messages"] if m["role"] == "tool"][-1]


class TestCoder:
    def test_ticket_to_merge(self, flow, model):
        # Sample: The model reads refund.py, sends a test, corrects the file. Check the review, the exact change, the cost and the merge.
        model.script = [("read_file", {"path": "refund.py"}), ("read_file", {"path": "../../etc/passwd"}), SUBMIT, SUBMIT,
                        ("run", {"command": "env | grep -c OPENAI_"}), GOOD, DONE]
        stage = flow.advance("GH-7")
        assert (stage.state, stage.pull_request) == ("WAITING_REVIEW", "https://github.example/1"), (stage, notes(flow))
        told = [m["content"] for m in model.seen[-1]["messages"] if m["role"] == "tool"]
        assert told[0].startswith("Exit code 1\n0"), told
        assert "not in the repository" in json.dumps(told_last(model.seen[2]))
        assert flow.repository.changed(flow.repository.head(), stage.commit) == {"refund.py", "tests/test_gh_7.py"}
        assert show(flow, stage.commit, "tests/test_gh_7.py") == PROOF
        body = flow.pulls.made["agencution/gh-7"]
        assert "refund.py\ntests/test_gh_7.py" in body and "Ran 2 tests" in body
        assert flow.store.cost("pay", workflow_id="delivery:GH-7") == 303 * 7
        flow.approve("GH-7", stage.commit, PRIYA, "Good")
        assert flow.advance("GH-7").state == "MERGED" and flow.repository.contains(stage.commit)
        assert len(flow.tickets.closed) == 1 and flow.controller.runtime.names() == [] and len(model.seen) == 7

    def test_triage_test_stays(self, flow, model):
        # Sample: The fix box makes the triage test empty and says "complete". The full test comes back and fails. Check FIX_LIMIT and no PR.
        weak = ("write_file", {"path": "tests/test_gh_7.py", "text": ""})
        model.script = [SUBMIT, SUBMIT, *[weak, DONE, DONE, DONE, DONE] * 2]
        assert flow.advance("GH-7").state == "FIX_LIMIT", notes(flow)
        assert flow.pulls.made == {} and "test_once" in json.dumps(told_last(model.seen[4]))
        assert [f.kind for f in flow.store.rows("finding", "pay")] == ["DEFECT", "LESSON", "LESSON"]

    def test_test_with_wrong_check(self, flow, model):
        # Sample: The first test expects 9 rows. The fix box says so. The second triage box gets the reason and sends a good test. Check one PR with the good test.
        bad = ("submit_test", {**SUBMIT[1], "code": PROOF.replace(", 1)", ", 9)")})
        model.script = [bad, bad, ("wrong_test", {"reason": "It expects 9 rows. The ticket says one."}), SUBMIT, SUBMIT, GOOD, DONE]
        stage = flow.advance("GH-7")
        assert stage.state == "WAITING_REVIEW", (stage, notes(flow))
        first = json.dumps(model.seen[3]["messages"])
        assert "It expects 9 rows" in first and ", 9)" in first
        assert show(flow, stage.commit, "tests/test_gh_7.py") == PROOF

    def test_accept_test(self, flow, model):
        # Sample: The agent accepts before it has a test. Then its test fails and it says "no defect". Check two hints. It accepts the test. Check WAITING_REVIEW.
        model.script = [("accept_test", {}), SUBMIT, ("no_defect", {"reason": "It fails"}), ("accept_test", {}), GOOD, DONE]
        assert flow.advance("GH-7").state == "WAITING_REVIEW", notes(flow)
        assert "submit_test first" in told_last(model.seen[1])["content"] and "your last test fails" in told_last(model.seen[3])["content"]

    def test_few_turns_left(self, flow, model):
        # Sample: The agent has 12 turns and reads files only. Check one message about 10 turns after turn 2. Check FAILED.
        model.script = [("list_files", {})] * 12
        stage = flow.advance("GH-7")
        assert stage.state == "FAILED" and "list_files 12" in stage.reason
        sent = [sum("10 turns left" in str(m["content"]) for m in body["messages"]) for body in model.seen]
        assert sent == [0, 0] + [1] * 10

    def test_wrong_triage_test(self, flow, model):
        # Sample: The first test passes, so it shows no defect. The model then says that there is no defect. Check NOT_REPRODUCED and its reason.
        model.script = [("submit_test", {"code": "import unittest\n", "title": "t", "statement": "s"}),
                        ("no_defect", {"reason": "The refund is correct"})]
        stage = flow.advance("GH-7")
        assert (stage.state, stage.reason) == ("NOT_REPRODUCED", "The refund is correct"), notes(flow)
        assert "does not show the defect" in model.seen[1]["messages"][-1]["content"]

    def test_budget_ends(self, flow, model):
        # Sample: The ticket limit permits the triage only. Each fix box stops with code 402. Check FIX_LIMIT and a cost below the limit.
        door = flow.controller.gateway
        model.script = [SUBMIT, lambda body: setattr(door, "workflow", 1000) or SUBMIT]
        assert flow.advance("GH-7").state == "FIX_LIMIT", notes(flow)
        assert len(model.seen) == 2 and flow.store.cost("pay") == 606 and flow.pulls.made == {}
        assert "ticket cost limit" in flow.store.rows("finding", "pay")[-1].statement

    @pytest.mark.parametrize("name", ["../x.py", "refund.py", "a\\b.py", 7])
    def test_wrong_proof_name(self, flow, name):
        # Sample: Hostile code in the triage box names refund.py as its test. Raise ValueError.
        from tests.conftest import finding
        with pytest.raises(ValueError):
            flow._proof([finding(data={"test_file": name, "test_code": "x"})], flow.repository.head())


class TestDeliveries:
    def test_automatic(self, flow, model):
        # Sample: The loop finds GH-7 and stops for a review. Priya accepts the finding in the dashboard. The loop merges and closes GH-7.
        model.script = [SUBMIT, SUBMIT, GOOD, DONE]
        work, stop, said = Deliveries(flow, flow.tickets.names, 0.2), threading.Event(), []
        board = Dashboard(flow.controller, [User("priya", "0" * 64, frozenset({"pay"}), PRIYA.roles)])
        board.stages = {"pay": work.stages}
        person = Session(board.users[0], "c", 0)
        thread = threading.Thread(target=work.work, args=(stop, said.append))
        thread.start()

        def until(test):
            end = time.monotonic() + 240
            while not test():
                assert time.monotonic() < end, (work.stages, notes(flow))
                time.sleep(0.1)

        try:
            until(lambda: "GH-7" in work.stages and work.stages["GH-7"].state == "WAITING_REVIEW")
            page = board.deliveries(person, "pay")
            assert "href='https://github.example/1'" in page and "0.0012" in page and "GH-7" not in board.deliveries(person, "gas")
            result = flow.store.rows("finding", "pay", data_schema="delivery.test/v1")[0]
            assert result.execution_id in page
            board.act(person, "accept", {"tenant": "pay", "id": result.id, "digest": result.digest, "note": "Good"})
            until(lambda: flow.tickets.closed)
            until(lambda: work.stages["GH-7"].state == "MERGED")
        finally:
            stop.set()
            thread.join(60)
            board.server.server_close()
        assert said == ["Delivery: GH-7 WAITING_REVIEW https://github.example/1", "Delivery: GH-7 MERGED https://github.example/1"]

    def test_refused(self, flow, model):
        # Sample: Priya refuses the result. The next call returns REFUSED. It starts no box and makes no merge.
        from agencution.records import Review
        from agencution.stores import utc_now
        model.script = [SUBMIT, SUBMIT, GOOD, DONE]
        assert flow.advance("GH-7").state == "WAITING_REVIEW", notes(flow)
        result = flow.store.rows("finding", "pay", data_schema="delivery.test/v1")[0]
        flow.store.review(Review(tenant="pay", id="R-1", finding_id=result.id, finding_digest=result.digest,
                                 decision="REFUSED", reviewer="priya", reason="Wrong way", created_at=utc_now()))
        assert flow.advance("GH-7").state == "REFUSED" and flow.tickets.closed == {} and len(model.seen) == 4

    def test_one_fault(self):
        # Sample: GH-1 raises an error and GH-2 is merged. Check both states. A merged ticket gets no second call. A stop starts nothing.
        class Flow:
            calls = []

            def advance(self, name):
                self.calls.append(name)
                if name == "GH-1":
                    raise OSError("Disk full")
                return __import__("agencution.delivery", fromlist=["Stage"]).Stage("MERGED")

        work = Deliveries(Flow(), lambda: ["GH-1", "GH-2"])
        work.once()
        work.once()
        stop = threading.Event()
        stop.set()
        work.once(stop)
        assert Flow.calls == ["GH-1", "GH-2", "GH-1"]
        assert work.stages["GH-1"].reason == "OSError: Disk full" and work.stages["GH-2"].state == "MERGED"


class TestGitHubTickets:
    def test_read_list_close(self):
        # Sample: Issue 7 has the label and issue 8 is a pull request. List GH-7. Close it two times. Check one comment after 150 older ones.
        issues = {7: {"number": 7, "title": "Refund", "body": None, "state": "open", "comments": 150},
                  8: {"number": 8, "title": "PR", "state": "open", "pull_request": {}}}
        notes, queries = [{"body": "x"}] * 150, []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                return

            def send(self, body):
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                if url.path.endswith("/comments"):
                    page = int(query["page"])
                    size = int(query["per_page"])
                    return self.send(notes[size * page - size: size * page])
                if url.path.endswith("/issues"):
                    queries.append(query)
                    return self.send(list(issues.values()))
                self.send(issues[int(url.path.rsplit("/", 1)[1])])

            def do_POST(self):
                notes.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                issues[7]["comments"] += 1
                self.send({})

            def do_PATCH(self):
                issues[7].update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send({})

        web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        try:
            tickets = GitHubTickets("acme/pay", "token", f"http://127.0.0.1:{web.server_address[1]}")
            assert tickets.names() == ["GH-7"] and queries[0]["labels"] == "agencution" and queries[0]["state"] == "open"
            assert tickets.read("GH-7") == Ticket("GH-7", "Refund", "")
            for name in ("GH-8", "7", "GH-../7", "GH-"):
                with pytest.raises(ConnectorError):
                    tickets.read(name)
            for _ in range(2):
                tickets.close("GH-7", "k1", "Merged C-2")
            assert len(notes) == 151 and issues[7]["state"] == "closed"
        finally:
            web.shutdown()
            web.server_close()


class TestSettings:
    def test_clear_error(self, tmp_path, monkeypatch, capfd):
        # Sample: The key variable is absent, a name is wrong, or a limit is absent. Check code 2, one clear line and no key in it.
        path = tmp_path / "agencution.toml"
        good = '[model]\nurl = "https://api.example"\nname = "flash"\nkey_env = "BOX_TEST_KEY"\ninput_usd = 0.3\noutput_usd = 1.2\nday_usd = 1\nticket_usd = 0.5\n'
        monkeypatch.setenv("BOX_TEST_KEY", "sk-real-key")
        for text, wanted in ((good.replace("BOX_TEST_KEY", "ABSENT_KEY"), "ABSENT_KEY"), (good + "dya_usd = 2\n", "dya_usd"),
                             (good.replace("day_usd = 1\n", ""), "day_usd"), (good.replace("https", "http"), "https"),
                             (good.replace("ticket_usd = 0.5", "ticket_usd = 0"), "limit")):
            path.write_text('tenant = "pay"\nstore = "sqlite:work/a.db"\n' + text)
            assert main(["--config", str(path), "serve", "--port", "0"]) == 2
            error = capfd.readouterr().err
            assert wanted in error and "sk-real-key" not in error and len(error.strip().splitlines()) == 1
        path.write_text('tenant = "pay"\nstore = "sqlite:work/a.db"\n' + good)
        path.write_text(path.read_text() + '[policy]\nauto_accept = ["METRIC"]\n[delivery]\ngithub = "acme/pay"\n')
        assert main(["--config", str(path), "serve", "--port", "0"]) == 2 and "METRIC" in capfd.readouterr().err
        app = App(path)
        assert app.controller.gateway.route.key == "sk-real-key" and app.controller.runtime.proxy_image == IMAGE
        app.close()

    def test_box_limits(self):
        # Sample: Only triage and fix boxes get a model limit. A wrong name or a limit of 0 raises ValueError.
        made = specs(SETTINGS)
        assert (made["triage"].model_usd, made["fix"].model_usd, made["test"].model_usd) == (0.1, 0.2, 0)
        assert all(not s.allow_hosts for s in made.values()) and sum(map(len, made["fix"].command)) < 30_000
        for change in ({"fix_usd": 0}, {"fixusd": 1}):
            with pytest.raises(ValueError):
                specs({**SETTINGS, **change})
