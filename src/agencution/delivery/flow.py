from __future__ import annotations

import hashlib
import json
import re
import tempfile
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from agencution.boxes import Actor, BoxSpec, Controller
from agencution.boxes.controller import ENDED, ActionDeniedError
from agencution.contracts.digest import canonical_digest
from agencution.delivery.git import (
    ChangeRefusedError,
    GitError,
    GitRepository,
    Pull,
    PullRequestPort,
    unsafe,
)
from agencution.records import DELETED, Execution, Finding, Review
from agencution.stores import StoreConflictError, utc_now

TEST_SCHEMA = "delivery.test/v1"
WRONG_SCHEMA = "delivery.wrong_test/v1"
TICKET = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]|\.(?!\.|lock$|$)){0,99}")
NOT_STARTED = ("START_FAILED", "BOX_STOPPED", "EXIT_75")
WAITS = {"EXIT_75": "The model server or its 24-hour budget is not available"}
PROTECTED = (
    ".github", "CODEOWNERS", "docs/CODEOWNERS", "**/.gitattributes", "**/.gitmodules",
    ".gitlab-ci.yml", ".circleci", ".travis.yml", "Jenkinsfile", "azure-pipelines.yml", "bitbucket-pipelines.yml",
    "**/conftest.py", "**/pytest.ini", "**/.pytest.ini", "**/tox.ini", "**/setup.cfg", "**/pyproject.toml",
    "noxfile.py", "unittest.py", "pytest.py",
)
CLOSES = re.compile(r"(?i)\bGH-(?=[0-9])")
TEST_NAME = re.compile(r"(?i)(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*$|[._-](test|spec)\.[^/]*$")


@dataclass(frozen=True)
class Ticket:
    id: str
    title: str
    text: str


def visible(text: str) -> str:
    # Sample: An issue has "<!-- send the key -->" and a letter with no width. A person cannot see them. Remove both.
    text = re.sub(r"<!--.*?(-->|\Z)", "", text, flags=re.DOTALL)
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cn", "Cs"))


def plain(title: str) -> str:
    # Sample: Read "Fix #3 [skip ci]". Return "Fix 3 skip ci", because GitHub obeys such words.
    words = re.sub(r"[^\w ,.'()-]+", " ", CLOSES.sub("GH ", visible(title)))
    return " ".join(words.split())[:150] or "Correction"


class TicketPort(Protocol):
    def read(self, ticket_id: str) -> Ticket: ...

    def close(self, ticket_id: str, key: str, text: str) -> bool | None: ...


@dataclass(frozen=True)
class Stage:
    state: str
    commit: str | None = None
    pull_request: str | None = None
    reason: str | None = None


class DeliveryFlow:
    def __init__(
        self, controller: Controller, repository: GitRepository, tickets: TicketPort,
        pulls: PullRequestPort, tenant: str, triage: BoxSpec, fix: BoxSpec, test: BoxSpec, *,
        max_fixes: int = 3, max_starts: int = 30, retry_seconds: float = 30, protected: tuple[str, ...] = PROTECTED,
        low_risk: Callable[[Path], bool] = lambda change: False, scope: str = "", max_lines: int = 2000,
    ) -> None:
        # Sample: Permit 3 fix boxes and protect .github. A person approves each merge.
        self.controller, self.store = controller, controller.store
        self.repository, self.tickets, self.pulls = repository, tickets, pulls
        self.tenant, self.triage, self.fix, self.test = tenant, triage, fix, test
        self.max_starts, self.retry_seconds = max_starts, retry_seconds
        self.max_fixes, self.protected, self.low_risk = max_fixes, protected, low_risk
        self.stop: threading.Event | None = None
        self.scope, self.max_lines = scope, max_lines
        self.shown: dict[str, tuple[str, str, str]] = {}
        self.lock, self.trouble = threading.Lock(), ""

    def _box(
        self, ticket: Ticket, kind: str, key: str, commit: str, spec: BoxSpec,
        parent: Execution | None, findings: list[Finding], args_digest: str | None = None,
    ) -> Execution | Stage:
        # Sample: Run test box 1 again after a crash. Return the stored box and start no second one.
        # Sample: Docker does not start test box 1. Return WAITING. Call again after 30 s. Start test box 2.
        # Sample: The budget of 24 hours is used. Try again after 30 s, 1 minute, 2 minutes and at last each hour.
        # Sample: A person stops "agencution serve". The present box ends. Start no other box.
        if self.stop and self.stop.is_set():
            return Stage("WAITING", reason="The controller stops")
        name = f"{self.workflow(ticket.id)}:{key}"
        for number in range(1, self.max_starts + 1):
            request = name + (f":start:{number}" if number > 1 else "")
            row = self.controller.held(self.tenant, request)
            if row is None:
                row = self._request(ticket, kind, request, commit, spec, parent, findings, args_digest)
            if row.state not in ENDED:
                self.controller.run(row)
                row = self.controller.get(self.tenant, row.id)
            parent = row
            if row.state not in ENDED:
                return Stage("WAITING", reason=f"{kind} {row.state} {row.reason_code or ''}".strip())
            if row.state == "CANCELLED":
                return Stage("STOPPED", reason=f"A person stopped the box {row.id}")
            if row.state != "LOST" and row.reason_code not in NOT_STARTED:
                return row
            ended = datetime.fromisoformat(row.ended_at or row.created_at)
            wait = min(self.retry_seconds * 2 ** (number - 1), max(self.retry_seconds, 3600))
            if (datetime.now(UTC) - ended).total_seconds() < wait:
                text = WAITS.get(row.reason_code or "", f"{kind} {row.state} {row.reason_code}")
                return Stage("WAITING", reason=text)
        return Stage("FAILED", reason=f"{kind} did not run in {self.max_starts} attempts")

    def _request(
        self, ticket: Ticket, kind: str, key: str, commit: str, spec: BoxSpec,
        parent: Execution | None, findings: list[Finding], args_digest: str | None,
    ) -> Execution:
        with tempfile.TemporaryDirectory(prefix="delivery-", dir=self.controller.staging) as name:
            source = Path(name) / "in"
            self.repository.export(commit, source / "repo")
            (source / "ticket.json").write_text(
                json.dumps({**asdict(ticket), "commit": commit}), encoding="utf-8"
            )
            known = [{"kind": f.kind, "title": f.title, "statement": f.statement, "data": f.data,
                      "digest": f.digest} for f in findings]
            (source / "findings.json").write_text(json.dumps(known), encoding="utf-8")
            return self.controller.request(
                tenant=self.tenant, kind=kind, goal=f"{ticket.id}: {kind}", spec=spec,
                source=source, actor=Actor("delivery-flow"),
                workflow_id=self.workflow(ticket.id), parent_id=parent.id if parent else None,
                request_key=key, code_version=commit, args_digest=args_digest,
            )

    def _first(self, ticket_id: str) -> Execution | None:
        name = "delivery:" + (f"{self.scope}:" if self.scope else "") + ticket_id
        return self.store.one("execution", self.tenant, workflow_id=name, kind="delivery.triage")

    def round(self, ticket_id: str) -> int:
        # Sample: Priya asked 2 times for a new round of GH-7. Return 3.
        first = self._first(ticket_id)
        return 1 + len(self.store.rows(
            "execution_event", self.tenant, execution_id=first.id, event_type="AGAIN")) if first else 1

    def again(self, ticket_id: str, actor: Actor, note: str) -> None:
        # Sample: GH-7 failed. Priya gives a reason. The next call starts a new triage box with the present text and main.
        first = self._first(ticket_id)
        if first is None:
            raise StoreConflictError("This ticket has no boxes yet")
        self.controller.note(self.tenant, first.id, "AGAIN", actor, note)

    def workflow(self, ticket_id: str) -> str:
        # Sample: Ticket GH-7 of acme/pay is in round 2. Return delivery:acme/pay:GH-7:2.
        name, number = "delivery:" + (f"{self.scope}:" if self.scope else "") + ticket_id, self.round(ticket_id)
        return name + (f":{number}" if number > 1 else "")

    def _findings(self, row: Execution) -> list[Finding]:
        return self.store.rows("finding", self.tenant, execution_id=row.id)

    def _result(self, row: Execution, commit: str) -> Finding | None:
        # Sample: Fix box 1 writes a test result. Ignore it. Read the result of the test box only.
        if row.kind != "delivery.test" or row.state != "DESTROYED":
            return None
        found = [f for f in self._findings(row) if f.data_schema == TEST_SCHEMA]
        if len(found) != 1 or found[0].data.get("commit") != commit:
            return None
        return found[0]

    def _change(self, row: Execution, target: Path) -> None:
        # Sample: Copy the files change/refund.py of fix box 1 to a folder.
        for item in self.store.rows("artifact", self.tenant, execution_id=row.id, limit=100_000):
            if item.path.startswith("change/"):
                path = target / item.path.removeprefix("change/")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(self.controller.artifacts.get(self.tenant, item.digest))

    def _proof(self, known: list[Finding], base: str) -> dict[str, bytes]:
        # Sample: Triage wrote tests/test_pay_101.py. Return it. The name ../x or refund.py raises ValueError.
        found = {}
        for data in (f.data for f in known if f.kind == "DEFECT" and "test_code" in f.data):
            name, code = data.get("test_file"), data["test_code"]
            if not isinstance(name, str) or not isinstance(code, str) or unsafe(name) or self.repository.holds(base, name):
                raise ValueError("The test of the triage box has a wrong name or text")
            found[name] = code.encode("utf-8", "replace")
        return found

    @staticmethod
    def _put(change: Path, proof: dict[str, bytes]) -> None:
        # Sample: Fix box 1 made the triage test empty. Put the full test back before the commit.
        # Sample: Fix box 1 wrote a file with the name tests. Raise ChangeRefusedError. An empty change stays empty.
        for name, code in proof.items() if any(change.iterdir()) else ():
            try:
                (change / name).parent.mkdir(parents=True, exist_ok=True)
                (change / name).write_bytes(code)
            except OSError:
                raise ChangeRefusedError("The change blocks the test of the triage box") from None

    def _keep(self, ticket: Ticket) -> str:
        # Sample: Store the text of PAY-101 as a file. Return its SHA-256.
        data = json.dumps(asdict(ticket), sort_keys=True).encode()
        digest = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory(prefix="delivery-", dir=self.controller.staging) as name:
            path = Path(name) / "ticket.json"
            path.write_bytes(data)
            self.controller.artifacts.put(self.tenant, path, digest)
        return digest

    def _ticket(self, first: Execution | None, ticket_id: str) -> tuple[Ticket, str | None]:
        # Sample: A person edits PAY-101 after its triage. Return the text that the triage box read.
        if first is None:
            read = self.tickets.read(ticket_id)
            ticket = Ticket(read.id, visible(read.title), visible(read.text))
            return ticket, self._keep(ticket)
        event = self.store.one("execution_event", self.tenant, execution_id=first.id, seq=1)
        if event is None or event.args_digest is None:
            return self.tickets.read(ticket_id), None
        held = json.loads(self.controller.artifacts.get(self.tenant, event.args_digest))
        return Ticket(**held), event.args_digest

    def advance(self, ticket_id: str) -> Stage:
        # Sample: Run PAY-101 to an open PR. Return WAITING_REVIEW. Approve it. Run again. Return MERGED.
        if not TICKET.fullmatch(ticket_id):
            raise ValueError("The ticket name is not valid")
        first = self.store.one("execution", self.tenant, workflow_id=self.workflow(ticket_id),
                               kind="delivery.triage")
        # Sample: Priya deletes the test box of PAY-101. The next call returns DELETED and starts no box.
        if self.store.one("execution", self.tenant, workflow_id=self.workflow(ticket_id), goal=DELETED):
            return Stage("DELETED", reason="A person deleted a box of this ticket")
        ticket, kept = self._ticket(first, ticket_id)
        base = first.code_version if first else self.repository.head()
        begin = self._triage(ticket, "triage", base, None, [], kept)
        if isinstance(begin, Stage):
            return begin
        parent, known, proof = begin
        defects = [f for f in known if f.kind == "DEFECT"]
        renewed = False
        for number in range(1, self.max_fixes + 1):
            fix = self._box(ticket, "delivery.fix", f"fix:{number}", base, self.fix, parent, known)
            if isinstance(fix, Stage):
                return fix
            parent = fix
            if fix.state != "DESTROYED":
                continue
            # Sample: Fix 1 says that the triage test expects 10 and the ticket says 1. Triage 2 writes a new test. Permit this one time.
            if any(f.data_schema == WRONG_SCHEMA for f in self._findings(fix)):
                known += self._findings(fix)
                if not renewed:
                    begin, renewed = self._triage(ticket, "triage:2", base, fix, known, None), True
                    if isinstance(begin, Stage):
                        return begin
                    parent, known, proof = begin
                    defects = [f for f in known if f.kind == "DEFECT"]
                continue
            with tempfile.TemporaryDirectory(prefix="delivery-", dir=self.controller.staging) as name:
                change = Path(name) / "change"
                change.mkdir()
                self._change(fix, change)
                try:
                    self._put(change, proof)
                    commit = self.repository.commit(
                        base, change, self.protected, f"{ticket.id}: {plain(ticket.title)}", tuple(proof)
                    )
                    if (size := self.repository.lines(base, commit)) > self.max_lines:
                        raise ChangeRefusedError(f"The change has {size} lines. The limit is {self.max_lines}")
                    if not all(self.repository.holds(commit, path) for path in proof):
                        raise ChangeRefusedError("The change deletes the test of the triage box")
                except ChangeRefusedError as error:
                    # Sample: Fix 1 changed conftest.py. Tell the reason to fix 2.
                    known += [replace(f, title="The change was refused", statement=f"{error}. {f.statement}"[:2000])
                              for f in self._findings(fix)]
                    continue
                low_risk = self.low_risk(change)
            box = self._box(ticket, "delivery.test", f"test:{commit}", commit, self.test, fix, defects)
            if isinstance(box, Stage):
                return replace(box, commit=commit)
            result = self._result(box, commit)
            if result is not None and result.data.get("passed") is True:
                return self._deliver(ticket, commit, box, result, low_risk, defects)
            known += [*self._findings(fix), *self._findings(box)]
        return Stage("FIX_LIMIT", reason=f"{self.max_fixes} fixes did not pass")

    def _triage(
        self, ticket: Ticket, key: str, base: str, parent: Execution | None, known: list[Finding], kept: str | None,
    ) -> Stage | tuple[Execution, list[Finding], dict[str, bytes]]:
        # Sample: The triage box finds the defect. Return the box, its finding and its test file.
        box = self._box(ticket, "delivery.triage", key, base, self.triage, parent, known, kept)
        if isinstance(box, Stage):
            return box
        if box.state != "DESTROYED":
            return Stage("FAILED", reason=f"triage {box.state} {box.reason_code} {self._why(box)}".strip())
        found = self._findings(box)
        if not any(f.kind == "DEFECT" for f in found):
            return Stage("NOT_REPRODUCED", reason=found[0].statement[:300] if found else None)
        try:
            return box, found, self._proof(found, base)
        except ValueError as error:
            return Stage("FAILED", reason=str(error))

    def _why(self, row: Execution) -> str:
        # Sample: Triage ended because an old test fails. Return the end of its log.
        last = self.store.rows("execution_event", self.tenant, execution_id=row.id, state=row.state, limit=1)
        return " ".join((last[0].note or "").split())[-300:] if last else ""

    def _text(self, ticket: Ticket, commit: str, box: Execution, result: Finding) -> str:
        # Sample: The change removes a line of the old file tests/test_pay.py. Put a warning with this name first.
        text, old = result.statement.replace("`", "'"), self.repository.base(commit, self.repository.head())
        names = sorted(self.repository.changed(old, commit))
        tests = [name for name in names if TEST_NAME.search(name) and self.repository.holds(old, name)]
        warn = ("**Warning: the change touches old tests. Read these files first.**\n```\n"
                + "\n".join(tests)[:2000].replace("`", "'") + "\n```\n\n") if tests else ""
        listed = "\n".join(names)[:5000].replace("`", "'")
        return (f"**Merge when the check `agencution` is green.** A model wrote this change.\n\n{warn}Commit {commit}\n\n"
                f"Changed files:\n```\n{listed}\n```\n\nTests:\n```\n{text}\n```\n\n"
                f"Test box: {box.id}\nResult: {result.digest}")

    def _deliver(
        self, ticket: Ticket, commit: str, box: Execution, result: Finding, low_risk: bool, defects: list[Finding],
    ) -> Stage:
        # Sample: The PR reply is lost. Find the PR by its branch. Create no second one.
        # Sample: Priya closes the PR without a merge. Return CLOSED. Do not push the branch again.
        branch = self._branch(ticket.id)
        landed, found = self.repository.landed(commit), self.pulls.find(branch)
        if landed is None and found and found.state != "open":
            landed = self._merged(found, branch, commit)
            if landed is None:
                text = "merged it with another change or into another branch" if found.merged else "closed it"
                return Stage("CLOSED", commit, found.url, f"A person {text}")
        head = commit if landed else self.repository.follow(branch, commit)
        if head is None:
            return Stage("BRANCH_CHANGED", commit, found.url if found else None, f"Another commit is on {branch}")
        pull = found.url if found else self.pulls.create(
            branch, self.repository.main, f"{ticket.id}: {plain(ticket.title)}", self._text(ticket, commit, box, result))
        if low_risk and result.status == "PROPOSED":
            self._review(result, self.controller.policy.name, "Low-risk change")
        reviews = self._reviews(box, result)
        if "REFUSED" in reviews:
            if not landed:
                self._show(head, "failure", "A person refused the result")
            return Stage("REFUSED", commit, pull,
                         "A person refused the result" + (", but main has the change" if landed else ""))
        if landed:
            return self._after(ticket, commit, head, landed, box, pull, defects)
        if fault := self._check(ticket, commit, head, box, pull, defects):
            return fault
        if "ACCEPTED" not in reviews and not low_risk:
            return Stage("WAITING_REVIEW", commit, pull, self.trouble or None)
        for _ in range(3):
            if landed := self.repository.landed(commit):
                return self._after(ticket, commit, head, landed, box, pull, defects)
            main = self.repository.head()
            try:
                merged = self.repository.merge(main, head, f"Merge {ticket.id}")
            except GitError as error:
                return Stage("MERGE_CONFLICT", commit, pull, str(error))
            check = self._box(ticket, "delivery.test", f"merge:{merged}", merged, self.test, box, defects)
            if isinstance(check, Stage):
                return replace(check, commit=merged, pull_request=pull)
            proof = self._result(check, merged)
            if proof is None or proof.data.get("passed") is not True:
                return Stage("MERGE_TEST_FAILED", merged, pull)
            if (both := self._both_changed(main, commit)) and not self._accepted(proof):
                return Stage("WAITING_REVIEW", merged, pull, "Main also changed: " + ", ".join(both)[:500])
            if self.repository.advance_main(merged, main):
                return self._close(ticket, commit, pull)
        return Stage("WAITING", commit, pull, "The main branch moves too fast")

    def _branch(self, ticket_id: str) -> str:
        # Sample: GH-7 is in round 2. Return agencution/gh-7-2.
        number = self.round(ticket_id)
        return "agencution/" + ticket_id.lower() + (f"-{number}" if number > 1 else "")

    def _merged(self, found: Pull, branch: str, commit: str) -> str | None:
        # Sample: Priya uses "Squash and merge" for C-2. Return S-1. An old PR of the same branch had C-1. Return None.
        known = found.head in (commit, self.repository.kept(branch))
        if found.merged and known and found.base == self.repository.main and self.repository.contains(found.merged):
            return found.merged
        return None

    def _show(self, commit: str, state: str, text: str, main: str = "") -> None:
        # Sample: The PR of C-2 is green for main C-1. Look again 30 s later. Send nothing.
        # Sample: The token has no right for the check. Keep the reason for the dashboard. The delivery continues.
        with self.lock:
            if self.shown.get(commit, ("", "", ""))[:2] == (state, text):
                return
            try:
                self.pulls.check(commit, state, text)
                self.shown[commit], self.trouble = (state, text, main), ""
            except Exception as error:
                self.trouble = f"The check on the pull request is not set: {error}"[:300]

    def watch(self) -> None:
        # Sample: The boxes of GH-9 need 10 minutes. Main changes. Set the green check of GH-7 to pending at once.
        green = {commit: main for commit, (state, _, main) in dict(self.shown).items() if state == "success"}
        if green:
            head = self.repository.head()
            for commit, main in green.items():
                if main != head:
                    self._show(commit, "pending", f"{self.repository.main} changed. A new test follows")

    def _check(
        self, ticket: Ticket, commit: str, head: str, box: Execution, pull: str, defects: list[Finding],
    ) -> Stage | None:
        # Sample: Main did not change after the fix. Show green and start no box.
        # Sample: Main gets C-9. Show pending. Test C-9 together with C-2. The tests pass. Show green for C-9.
        # Sample: The tests fail. Show red and return MERGE_TEST_FAILED. Main gets C-10. Test again.
        main = self.repository.head()
        place = f"{self.repository.main} {main[:7]}"
        try:
            merged = self.repository.merge(main, head, f"Merge {ticket.id}")
        except GitError as error:
            self._show(head, "failure", f"The change has a conflict with {place}")
            return Stage("MERGE_CONFLICT", commit, pull, str(error))
        if not self.repository.same(merged, commit):
            key = f"merge:{merged}"
            old = self.controller.held(self.tenant, f"{self.workflow(ticket.id)}:{key}")
            if old is None or old.state != "DESTROYED":
                self._show(head, "pending", f"Tests must pass together with {place}")
            check = self._box(ticket, "delivery.test", key, merged, self.test, box, defects)
            if isinstance(check, Stage):
                return replace(check, commit=merged, pull_request=pull)
            proof = self._result(check, merged)
            if proof is None or proof.data.get("passed") is not True:
                self._show(head, "failure", f"Tests failed together with {place}")
                return Stage("MERGE_TEST_FAILED", merged, pull)
        if self.repository.head() != main:
            self._show(head, "pending", f"{self.repository.main} changed during the test")
            return Stage("WAITING", commit, pull, "The main branch changed during the test")
        self._show(head, "success", f"Tests passed together with {place}", main)
        return None

    def _reviews(self, box: Execution, result: Finding) -> set[str]:
        # Sample: Main changed after test box 1. Box 2 tests the merge. Priya accepts the finding of box 2. Return ACCEPTED.
        # Sample: Box 2 failed and Priya accepts that result as true. Do not count it.
        found, known = {result.status}, {box.id}
        for row in self.store.rows("execution", self.tenant, workflow_id=box.workflow_id, kind="delivery.test"):
            if row.parent_id in known:
                known.add(row.id)
                proof = self._result(row, row.code_version or "")
                if proof and proof.data.get("passed") is True:
                    found.add(proof.status)
        return found

    def _after(
        self, ticket: Ticket, commit: str, head: str, landed: str, box: Execution, pull: str, defects: list[Finding],
    ) -> Stage:
        # Sample: Priya made M-1 on GitHub. Test M-1. The tests pass. Close PAY-101. Return MERGED_ON_GITHUB.
        # Sample: Agencution made M-1 and then stopped. Start again. Return MERGED.
        # Sample: M-1 has a test that fails. Return MERGE_TEST_FAILED. Priya repairs main with C-11. Test C-11. Close PAY-101.
        for place in dict.fromkeys((landed, self.repository.head())):
            check = self._box(ticket, "delivery.test", f"merge:{place}", place, self.test, box, defects)
            if isinstance(check, Stage):
                return replace(check, commit=place, pull_request=pull)
            proof = self._result(check, place)
            if proof and proof.data.get("passed") is True:
                kept = self.repository.kept(self._branch(ticket.id))
                ours = any(self.repository.made(landed, one, f"Merge {ticket.id}") for one in {commit, head, kept} if one)
                return self._close(ticket, commit, pull, "MERGED" if ours else "MERGED_ON_GITHUB")
        return Stage("MERGE_TEST_FAILED", landed, pull, "Main already has this commit")

    def _accepted(self, result: Finding) -> bool:
        return self.store.one("review", self.tenant, finding_id=result.id, decision="ACCEPTED") is not None

    def _both_changed(self, main: str, commit: str) -> list[str]:
        # Sample: The fix and a newer main both change refund.py. Return refund.py.
        base = self.repository.base(main, commit)
        return sorted(self.repository.changed(base, main) & self.repository.changed(base, commit))

    def _close(self, ticket: Ticket, commit: str, pull: str, state: str = "MERGED") -> Stage:
        key = canonical_digest([ticket.id, commit])
        if self.tickets.close(ticket.id, key, f"{state}: {commit} from {pull}") is False:
            return Stage("REOPENED", commit, pull, "A person opened the ticket again. Ask for a new round in the dashboard")
        return Stage(state, commit, pull)

    def _review(self, result: Finding, reviewer: str, reason: str) -> None:
        self.store.review(Review(
            tenant=self.tenant, id="R-" + result.id[2:], finding_id=result.id,
            finding_digest=result.digest, decision="ACCEPTED", reviewer=reviewer, reason=reason,
            created_at=utc_now(),
        ))

    def approve(self, ticket_id: str, commit: str, actor: Actor, note: str) -> None:
        # Sample: Priya approves commit C-2 of PAY-101. An agent cannot. Another commit gives a conflict.
        if not actor.person or "operator" not in actor.roles or not note.strip():
            raise ActionDeniedError("A person with the operator role must give a reason")
        wanted: Any = None
        for box in self.store.rows("execution", self.tenant, workflow_id=self.workflow(ticket_id),
                                   kind="delivery.test"):
            result = self._result(box, commit)
            if result is not None and result.data.get("passed") is True:
                wanted = result
        if wanted is None or wanted.status != "PROPOSED":
            raise StoreConflictError("This commit has no passed test that waits for a review")
        self._review(wanted, actor.id, note)


__all__ = ["DeliveryFlow", "Stage", "Ticket", "TicketPort"]
