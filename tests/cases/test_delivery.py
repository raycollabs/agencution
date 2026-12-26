from __future__ import annotations

import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from agencution.boxes import ActionDeniedError, Actor, BoxSpec, RuntimeUnavailableError
from agencution.delivery import DeliveryFlow, GitRepository, Ticket
from agencution.delivery.git import GitError, Pull
from agencution.records import Review
from agencution.stores import StoreConflictError, utc_now

IMAGE = "python:3.13.7-slim-bookworm"
PRIYA = Actor("priya", frozenset({"operator"}), person=True)
BUG = "rows = []\ndef refund(order, usd):\n    rows.append((order, usd))\n    return len(rows)\n"
FIXED = "rows = []\ndef refund(order, usd):\n    if (order, usd) not in rows:\n        rows.append((order, usd))\n    return len(rows)\n"
RUN = """
import json, pathlib, shutil, subprocess, sys
shutil.copytree("/in/repo", "/tmp/repo")
ticket = json.load(open("/in/ticket.json")); out = pathlib.Path("/out")
def run(*names):
    done = subprocess.run([sys.executable, "-B", "-m", "unittest", *names], cwd="/tmp/repo", capture_output=True, text=True)
    (out / "test.log").write_text(done.stderr); return done.returncode == 0
def save(kind, title, text, data, schema, file, links=()):
    json.dump({"findings": [{"kind": kind, "title": title, "statement": text, "data": data, "data_schema": schema,
      "evidence": [{"file": file}], "links": list(links)}]}, open("/out/manifest.json", "w"))
"""
TRIAGE = RUN + """
code = "import refund; refund.refund('PAY-101', 50); assert refund.refund('PAY-101', 50) == 1"
done = subprocess.run([sys.executable, "-B", "-c", code], cwd="/tmp/repo", capture_output=True, text=True)
(out / "repro.log").write_text(done.stderr)
if done.returncode: save("DEFECT", "Refund posts twice", "A retry adds a second row.", {}, "delivery.defect/v1", "repro.log",
    [{"relation": "ABOUT", "ref": "git:" + ticket["commit"]}])
else: json.dump({}, open("/out/manifest.json", "w"))
"""
FIX = RUN + f"""
known = json.load(open("/in/findings.json"))
failed = [f for f in known if f["title"] == "Tests failed"]
(out / "change/tests").mkdir(parents=True)
(out / "change/refund.py").write_text({FIXED!r} if failed else {BUG!r} + "# attempt 1\\n")
(out / "change/tests/test_refund.py").write_text('''import unittest, refund
class RefundTest(unittest.TestCase):
    def test_retry_posts_once(self):
        # Sample: Send refund PAY-101 two times. Check one row.
        refund.refund("PAY-101", 50)
        self.assertEqual(refund.refund("PAY-101", 50), 1)
''')
save("METRIC", "Tests passed", "All tests passed", {{"passed": True, "commit": ticket["commit"]}}, "delivery.test/v1", "change/refund.py")
"""
TEST = RUN + """
ok = run("discover", "-s", "tests", "-t", ".")
save("METRIC", "Tests passed" if ok else "Tests failed", (out / "test.log").read_text()[-500:],
     {"passed": ok, "commit": ticket["commit"]}, "delivery.test/v1", "test.log")
"""


class Tickets:
    def __init__(self):
        self.closed, self.text = {}, "A retry of PAY-101 posts two refunds."

    def read(self, ticket_id):
        return Ticket(ticket_id, "Refund posts twice", self.text)

    def close(self, ticket_id, key, text):
        self.closed[key] = text


class Pulls:
    def __init__(self):
        self.made, self.lose_reply, self.squash, self.checks = [], False, None, []

    def find(self, branch):
        # Sample: The PR of the branch is open. After "Squash and merge", it is merged as S-1.
        number = next((n for n, b in enumerate(self.made, 1) if b == branch), None)
        if number is None:
            return None
        head = self.repo.kept(branch) or ""
        return Pull(f"PR-{number}", "merged" if self.squash else "open", head, "main", self.squash)

    def check(self, commit, state, text):
        self.checks.append((commit, state, text))

    def create(self, branch, base, title, body):
        self.made.append(branch)
        if self.lose_reply:
            self.lose_reply = False
            raise ConnectionError("The reply is lost")
        return f"PR-{len(self.made)}"


def push(repo, name, text):
    # Sample: Another person adds a file to main.
    change = repo.path.parent / ("push-" + name.replace("/", "-"))
    (change / name).parent.mkdir(parents=True)
    (change / name).write_text(text, newline="\n")
    commit = repo.commit(repo.head(), change, (), "Add " + name)
    assert repo.advance_main(commit, repo.head())


@pytest.fixture
def flow(build, tmp_path):
    seed, bare = tmp_path / "seed", tmp_path / "repo.git"
    (seed / "tests").mkdir(parents=True)
    (seed / "refund.py").write_text(BUG, newline="\n")
    (seed / "tests/__init__.py").write_text("")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-C", str(seed)]
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "Start"]):
        subprocess.run(git + args, check=True, capture_output=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)], check=True, capture_output=True)
    c = build()
    object.__setattr__(c.policy, "auto_run_kinds",
                       frozenset({"delivery.triage", "delivery.fix", "delivery.test"}))
    object.__setattr__(c.policy, "auto_accept_kinds", frozenset())
    made = [BoxSpec(image=IMAGE, command=("python", "-c", code)) for code in (TRIAGE, FIX, TEST)]
    made = DeliveryFlow(c, GitRepository(bare), Tickets(), Pulls(), "pay", *made)
    made.pulls.repo = made.repository
    return made


def kinds(flow):
    return [r.kind.split(".")[1] for r in flow.store.rows("execution", "pay")]


class TestDelivery:
    def test_ticket_to_merge(self, flow):
        # Sample: PAY-101 needs two fixes. Check the box order, one PR, one approval, the merge and a closed ticket.
        stage = flow.advance("PAY-101")
        assert (stage.state, stage.pull_request) == ("WAITING_REVIEW", "PR-1"), stage
        assert kinds(flow) == ["triage", "fix", "test", "fix", "test"]
        assert flow.repository.head() != stage.commit
        assert flow.advance("PAY-101") == stage and len(kinds(flow)) == 5
        with pytest.raises(ActionDeniedError):
            flow.approve("PAY-101", stage.commit, Actor("agent-7", frozenset({"operator"})), "Yes")
        with pytest.raises(StoreConflictError):
            flow.approve("PAY-101", "0" * 40, PRIYA, "Yes")
        flow.approve("PAY-101", stage.commit, PRIYA, "Test and change agree")
        assert flow.advance("PAY-101").state == "MERGED"
        assert flow.repository.contains(stage.commit)
        assert flow.advance("PAY-101").state == "MERGED" and len(flow.tickets.closed) == 1
        assert flow.controller.runtime.names() == [] and len(kinds(flow)) == 6

    def test_failed_fix_continues(self, flow):
        # Sample: Fix 1 fails its test. Check that fix 2 sends another change.
        flow.advance("PAY-101")
        store = flow.store
        fixes = store.rows("execution", "pay", kind="delivery.fix")
        sent = [next(a.digest for a in store.rows("artifact", "pay", execution_id=f.id)
                     if a.path == "change/refund.py") for f in fixes]
        results = [f.data["passed"] for box in store.rows("execution", "pay", kind="delivery.test")
                   for f in store.rows("finding", "pay", execution_id=box.id)]
        assert len(set(sent)) == 2 and results == [False, True]

    def test_fixer_cannot_pass_itself(self, flow):
        # Sample: Each fix box says that tests passed. Permit one fix. Check FIX_LIMIT and no PR.
        flow.max_fixes = 1
        assert flow.advance("PAY-101").state == "FIX_LIMIT" and flow.pulls.made == []

    def test_main_moved(self, flow):
        # Sample: After approval main gets a test that fails with the fix. Check MERGE_TEST_FAILED and no merge.
        stage = flow.advance("PAY-101")
        flow.approve("PAY-101", stage.commit, PRIYA, "Good")
        push(flow.repository, "tests/test_new.py",
             "import unittest\nclass N(unittest.TestCase):\n    def test_n(self):\n        self.fail('no')\n")
        main = flow.repository.head()
        assert flow.advance("PAY-101").state == "MERGE_TEST_FAILED"
        assert flow.repository.head() == main and flow.tickets.closed == {}

    def test_main_moves_during_merge_test(self, flow, monkeypatch):
        # Sample: Main moves after the merge test. Check a second merge test and both changes on main.
        stage = flow.advance("PAY-101")
        flow.approve("PAY-101", stage.commit, PRIYA, "Good")
        real, left = flow.repository.advance_main, [1]

        def advance(commit, expected):
            if left:
                left.pop()
                push(flow.repository, "notes.txt", "New")
            return real(commit, expected)

        monkeypatch.setattr(flow.repository, "advance_main", advance)
        assert flow.advance("PAY-101").state == "MERGED"
        assert kinds(flow).count("test") == 4
        target = Path(flow.controller.staging) / "check"
        flow.repository.export(flow.repository.head(), target)
        assert (target / "notes.txt").exists() and (target / "refund.py").read_text() == FIXED

    @pytest.mark.parametrize("way", ["merge", "squash", "forward"])
    def test_person_merges_on_github(self, flow, tmp_path, way):
        # Sample: Priya merges the PR on GitHub before a review. Main then gets one more commit. Check one test of the merged commit and a closed ticket.
        stage, repo = flow.advance("PAY-101"), flow.repository
        if way == "squash":
            change = tmp_path / "squash"
            change.mkdir()
            (change / "refund.py").write_text(FIXED, newline="\n")
            (change / "tests").mkdir()
            repo.export(stage.commit, tmp_path / "whole")
            shutil.copy(tmp_path / "whole/tests/test_refund.py", change / "tests")
            push(repo, "early.txt", "Early")
            merged = flow.pulls.squash = repo.commit(repo.head(), change, (), "Squash")
        else:
            if way == "merge":
                push(repo, "early.txt", "Early")
            merged = repo.merge(repo.head(), stage.commit, "On GitHub") if way == "merge" else stage.commit
        assert repo.advance_main(merged, repo.head())
        push(repo, "late.txt", "Late")
        assert flow.advance("PAY-101").state == "MERGED_ON_GITHUB" and len(flow.tickets.closed) == 1
        last = flow.store.rows("execution", "pay", kind="delivery.test")[-1]
        assert last.code_version == merged and kinds(flow).count("test") == 3
        assert flow.advance("PAY-101").state == "MERGED_ON_GITHUB" and kinds(flow).count("test") == 3

    def test_check_follows_main(self, flow):
        # Sample: The PR is green. Main gets a note, then a test that fails, then no such test. Check green, pending and green, pending and red, green. A second look sends nothing.
        repo = flow.repository
        stage, states = flow.advance("PAY-101"), lambda: [state for _, state, _ in flow.pulls.checks]
        assert states() == ["success"] and repo.head()[:7] in flow.pulls.checks[0][2]
        assert flow.advance("PAY-101") == stage and states() == ["success"] and kinds(flow).count("test") == 2
        push(repo, "notes.txt", "New")
        assert flow.advance("PAY-101") == stage and states()[1:] == ["pending", "success"]
        good = repo.head()
        push(repo, "tests/test_new.py",
             "import unittest\nclass N(unittest.TestCase):\n    def test_n(self):\n        self.fail('no')\n")
        assert flow.advance("PAY-101").state == "MERGE_TEST_FAILED" and states()[3:] == ["pending", "failure"]
        assert repo.advance_main(good, repo.head())
        assert flow.advance("PAY-101") == stage and states()[5:] == ["success"]
        assert flow.advance("PAY-101") == stage and len(states()) == 6 and kinds(flow).count("test") == 4
        assert {commit for commit, _, _ in flow.pulls.checks} == {stage.commit} and flow.tickets.closed == {}

    def test_check_conflict(self, flow):
        # Sample: Main changes the same line as the fix. Check a red check, MERGE_CONFLICT and no new box.
        flow.advance("PAY-101")
        push(flow.repository, "refund.py", BUG.replace("rows.append", "rows.insert(0, ") + "# x\n")
        assert flow.advance("PAY-101").state == "MERGE_CONFLICT"
        assert flow.pulls.checks[-1][1] == "failure" and kinds(flow).count("test") == 2

    def test_main_changes_during_check(self, flow, monkeypatch):
        # Sample: Main gets a second commit during the merge test. Check that the first result gives no green check.
        flow.advance("PAY-101")
        push(flow.repository, "one.txt", "1")
        real, left = flow._result, [1]

        def result(row, commit):
            if left and row.code_version == commit and flow.pulls.checks[-1][1] == "pending":
                left.pop()
                push(flow.repository, "two.txt", "2")
            return real(row, commit)

        monkeypatch.setattr(flow, "_result", result)
        assert flow.advance("PAY-101").state == "WAITING" and flow.pulls.checks[-1][1] == "pending"
        assert flow.advance("PAY-101").state == "WAITING_REVIEW" and flow.pulls.checks[-1][1] == "success"
        assert flow.repository.head()[:7] in flow.pulls.checks[-1][2]

    @pytest.mark.parametrize("decision", ["ACCEPTED", "REFUSED"])
    def test_review_of_last_box(self, flow, decision):
        # Sample: Main gets a note. The last box tests the merge. Priya accepts its finding. Check MERGED. She refuses it. Check REFUSED and a red check.
        flow.advance("PAY-101")
        push(flow.repository, "notes.txt", "New")
        flow.advance("PAY-101")
        box = flow.store.rows("execution", "pay", kind="delivery.test")[-1]
        finding = flow.store.one("finding", "pay", execution_id=box.id)
        flow.store.review(Review(tenant="pay", id="R-1", finding_id=finding.id, finding_digest=finding.digest,
                                 decision=decision, reviewer="priya", reason="Read", created_at=utc_now()))
        assert flow.advance("PAY-101").state == ("MERGED" if decision == "ACCEPTED" else "REFUSED")
        assert flow.pulls.checks[-1][1] == ("success" if decision == "ACCEPTED" else "failure")
        assert kinds(flow).count("test") == 3

    def test_stop_after_merge(self, flow, monkeypatch):
        # Sample: Agencution merges PAY-101. Jira is not available. Main gets one more commit. Run again. Check MERGED, one closed ticket and no new box.
        stage, real, left = flow.advance("PAY-101"), flow.tickets.close, [1]
        flow.approve("PAY-101", stage.commit, PRIYA, "Good")

        def close(*args):
            if left:
                left.pop()
                raise ConnectionError("Jira is not available")
            real(*args)

        monkeypatch.setattr(flow.tickets, "close", close)
        with pytest.raises(ConnectionError):
            flow.advance("PAY-101")
        push(flow.repository, "late.txt", "Late")
        assert flow.advance("PAY-101").state == "MERGED"
        assert len(flow.tickets.closed) == 1 and kinds(flow).count("test") == 3

    def test_fault_after_merge_on_github(self, flow):
        # Sample: Main has a test that fails. Priya merges the PR on GitHub and accepts the finding. Check MERGE_TEST_FAILED and an open ticket.
        stage, repo = flow.advance("PAY-101"), flow.repository
        push(repo, "tests/test_new.py",
             "import unittest\nclass N(unittest.TestCase):\n    def test_n(self):\n        self.fail('no')\n")
        merged = repo.merge(repo.head(), stage.commit, "On GitHub")
        assert repo.advance_main(merged, repo.head())
        flow.approve("PAY-101", stage.commit, PRIYA, "Good")
        after = flow.advance("PAY-101")
        assert (after.state, after.commit) == ("MERGE_TEST_FAILED", merged) and flow.tickets.closed == {}

    def test_refused_but_merged(self, flow):
        # Sample: Priya refuses the finding. Another person merges the PR. Check REFUSED, the reason and an open ticket.
        stage, repo = flow.advance("PAY-101"), flow.repository
        box = flow.store.rows("execution", "pay", kind="delivery.test")[-1]
        finding = flow.store.one("finding", "pay", execution_id=box.id)
        flow.store.review(Review(tenant="pay", id="R-1", finding_id=finding.id, finding_digest=finding.digest,
                                 decision="REFUSED", reviewer="priya", reason="Wrong way", created_at=utc_now()))
        assert repo.advance_main(repo.merge(repo.head(), stage.commit, "On GitHub"), repo.head())
        after = flow.advance("PAY-101")
        assert after.state == "REFUSED" and "main has the change" in after.reason and flow.tickets.closed == {}

    def test_pr_retry(self, flow):
        # Sample: The PR reply is lost. Run again. Check one PR.
        flow.pulls.lose_reply = True
        with pytest.raises(ConnectionError):
            flow.advance("PAY-101")
        assert flow.advance("PAY-101").pull_request == "PR-1" and len(flow.pulls.made) == 1

    def test_protected_path(self, flow):
        # Sample: Protect tests. Each fix changes tests. Check FIX_LIMIT and no test box.
        flow.protected = ("tests",)
        assert flow.advance("PAY-101").state == "FIX_LIMIT" and "test" not in kinds(flow)

    def test_change_cannot_hide_a_test(self, flow, tmp_path):
        # Sample: A fix marks tests/test_a.py with export-ignore. Export the commit. Check that the test file is there.
        repo, change, target = flow.repository, tmp_path / "change", tmp_path / "target"
        push(repo, "tests/test_a.py", "x = 1")
        change.mkdir()
        (change / ".gitattributes").write_text("tests/test_a.py export-ignore\n")
        repo.export(repo.commit(repo.head(), change, (), "Hide"), target)
        assert (target / "tests/test_a.py").read_text() == "x = 1"

    def test_pull_text_is_quoted(self, flow):
        # Sample: The test output has "@everyone" and a code fence. Check that both stay inside the second code block of the PR. The first one lists the files.
        texts = []
        flow.test = replace(flow.test, command=("python", "-c", TEST.replace(
            '(out / "test.log").read_text()[-500:]', '"```\\n@everyone"')))
        real = flow.pulls.create
        flow.pulls.create = lambda branch, base, title, body: (texts.append(body), real(branch, base, title, body))[1]
        assert flow.advance("PAY-101").state == "WAITING_REVIEW"
        before, names, middle, inside, after = texts[0].split("```")
        assert names.split() == ["refund.py", "tests/test_refund.py"] and "Tests:" in middle
        assert before.startswith("**Merge when the check `agencution` is green.**")
        assert "@everyone" in inside and "@everyone" not in before + after

    def test_ticket_edit(self, flow):
        # Sample: A person edits PAY-101 after the test and after the approval. Check WAITING_REVIEW, then MERGED, and no new triage box.
        stage = flow.advance("PAY-101")
        flow.tickets.text = "A retry of PAY-101 posts two refunds. See PAY-99."
        assert flow.advance("PAY-101") == stage
        flow.approve("PAY-101", stage.commit, PRIYA, "Good")
        flow.tickets.text = "Other"
        assert flow.advance("PAY-101").state == "MERGED" and kinds(flow).count("triage") == 1

    def test_person_changes_the_branch(self, flow, tmp_path):
        # Sample: A person adds a commit to the PR branch. Check BRANCH_CHANGED, no merge, and the commit of the person.
        stage, repo = flow.advance("PAY-101"), flow.repository
        flow.approve("PAY-101", stage.commit, PRIYA, "Good")
        (tmp_path / "more").mkdir()
        (tmp_path / "more/notes.txt").write_text("New")
        theirs, main = repo.commit(stage.commit, tmp_path / "more", (), "More"), repo.head()
        subprocess.run(["git", "-C", str(repo.path), "update-ref", "refs/heads/agencution/pay-101", theirs], check=True)
        assert flow.advance("PAY-101").state == "BRANCH_CHANGED"
        assert repo.head("agencution/pay-101") == theirs and repo.head() == main

    def test_second_approval(self, flow):
        # Sample: After approval main changes another part of refund.py. Check a second review of the merged commit, then MERGED.
        stage, repo = flow.advance("PAY-101"), flow.repository
        flow.approve("PAY-101", stage.commit, PRIYA, "Good")
        push(repo, "refund.py", "# Refunds\n\n\n" + BUG)
        main, again = repo.head(), flow.advance("PAY-101")
        assert again.state == "WAITING_REVIEW" and again.commit != stage.commit and "refund.py" in again.reason
        assert repo.head() == main and flow.advance("PAY-101") == again
        flow.approve("PAY-101", again.commit, PRIYA, "The merged file is correct")
        assert flow.advance("PAY-101").state == "MERGED" and repo.head() == again.commit

    @pytest.mark.parametrize("name", ["A:refs/heads/main", "../x", "a b", "", "x.lock", "a*", "-x"])
    def test_unsafe_ticket_name(self, flow, name):
        # Sample: The ticket name is "A:refs/heads/main". Check ValueError and no box.
        with pytest.raises(ValueError):
            flow.advance(name)
        assert flow.store.rows("execution", "pay") == []

    def test_git_fault_uses_no_fix(self, flow, monkeypatch):
        # Sample: The disk of the repository is full. Check GitError and one fix box, not three.
        monkeypatch.setattr(flow.repository, "commit", lambda *a: (_ for _ in ()).throw(GitError("full")))
        with pytest.raises(GitError):
            flow.advance("PAY-101")
        assert kinds(flow) == ["triage", "fix"]

    @pytest.mark.parametrize("step", ["triage", "fix", "test", "merge"])
    def test_docker_fails_one_time(self, flow, monkeypatch, step):
        # Sample: Docker does not start the test box one time. Check WAITING. Call again. Check the normal result and two fix boxes that ran.
        flow.retry_seconds = 3600
        real, left = flow.controller.runtime.start, [1]
        if step == "merge":
            stage = flow.advance("PAY-101")
            flow.approve("PAY-101", stage.commit, PRIYA, "Good")

        def start(tenant, item, *rest):
            kind = flow.controller.get(tenant, item).kind
            if left and kind == "delivery." + ("test" if step == "merge" else step):
                left.pop()
                raise RuntimeUnavailableError("Docker starts again")
            return real(tenant, item, *rest)

        monkeypatch.setattr(flow.controller.runtime, "start", start)
        assert flow.advance("PAY-101").state == "WAITING"
        flow.retry_seconds = 0
        assert flow.advance("PAY-101").state == ("MERGED" if step == "merge" else "WAITING_REVIEW")
        done = [r.kind for r in flow.store.rows("execution", "pay", state="DESTROYED")]
        assert done.count("delivery.fix") == 2 and flow.controller.dead_letters("pay") == []

    def test_docker_always_fails(self, flow, monkeypatch):
        # Sample: Docker never starts a box. Permit 3 attempts. Call 2 times in the wait time. Check 1 box. End the wait time. Check FAILED and 3 boxes only.
        flow.max_starts, flow.retry_seconds = 3, 3600
        monkeypatch.setattr(flow.controller.runtime, "start",
                            lambda *a: (_ for _ in ()).throw(RuntimeUnavailableError("Docker is off")))
        assert [flow.advance("PAY-101").state for _ in range(2)] == ["WAITING", "WAITING"]
        assert len(kinds(flow)) == 1
        flow.retry_seconds = 0
        assert [flow.advance("PAY-101").state for _ in range(2)] == ["FAILED", "FAILED"]
        assert len(kinds(flow)) == 3

    def test_deleted_box_stops_ticket(self, flow):
        # Sample: PAY-101 waits for a review. Priya deletes its triage box. The next call returns DELETED and starts no box.
        flow.advance("PAY-101")
        row = next(r for r in flow.store.rows("execution", "pay") if r.kind == "delivery.triage")
        person = Actor("priya", frozenset({"operator", "restricted"}), person=True)
        flow.controller.delete("pay", row.id, person, "Private ticket")
        count = len(flow.store.rows("execution", "pay"))
        assert flow.advance("PAY-101").state == "DELETED" and len(flow.store.rows("execution", "pay")) == count
        kept = flow.store.one("execution_event", "pay", execution_id=row.id, seq=1).args_digest
        assert kept and not flow.controller.artifacts.path("pay", kept).exists()
