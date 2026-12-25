from __future__ import annotations

import hashlib
import json
import re
import tempfile
import threading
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
    PullRequestPort,
    unsafe,
)
from agencution.records import DELETED, Execution, Finding, Review
from agencution.stores import StoreConflictError, utc_now

TEST_SCHEMA = "delivery.test/v1"
TICKET = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]|\.(?!\.|lock$|$)){0,99}")
NOT_STARTED = ("START_FAILED", "BOX_STOPPED")
PROTECTED = (".github", "CODEOWNERS", "docs/CODEOWNERS", "**/.gitattributes", "**/.gitmodules")


@dataclass(frozen=True)
class Ticket:
    id: str
    title: str
    text: str


class TicketPort(Protocol):
    def read(self, ticket_id: str) -> Ticket: ...

    def close(self, ticket_id: str, key: str, text: str) -> None: ...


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
        max_fixes: int = 3, max_starts: int = 5, retry_seconds: float = 30, protected: tuple[str, ...] = PROTECTED,
        low_risk: Callable[[Path], bool] = lambda change: False,
    ) -> None:
        # Sample: Permit 3 fix boxes and protect .github. A person approves each merge.
        self.controller, self.store = controller, controller.store
        self.repository, self.tickets, self.pulls = repository, tickets, pulls
        self.tenant, self.triage, self.fix, self.test = tenant, triage, fix, test
        self.max_starts, self.retry_seconds = max_starts, retry_seconds
        self.max_fixes, self.protected, self.low_risk = max_fixes, protected, low_risk
        self.stop: threading.Event | None = None
        self.shown: dict[str, tuple[str, str]] = {}

    def _box(
        self, ticket: Ticket, kind: str, key: str, commit: str, spec: BoxSpec,
        parent: Execution | None, findings: list[Finding], args_digest: str | None = None,
    ) -> Execution | Stage:
        # Sample: Run test box 1 again after a crash. Return the stored box and start no second one.
        # Sample: Docker does not start test box 1. Return WAITING. Call again after 30 s. Start test box 2.
        # Sample: A person stops "agencution serve". The present box ends. Start no other box.
        if self.stop and self.stop.is_set():
            return Stage("WAITING", reason="The controller stops")
        with tempfile.TemporaryDirectory(prefix="delivery-", dir=self.controller.staging) as name:
            source = Path(name) / "in"
            self.repository.export(commit, source / "repo")
            (source / "ticket.json").write_text(
                json.dumps({**asdict(ticket), "commit": commit}), encoding="utf-8"
            )
            known = [{"kind": f.kind, "title": f.title, "statement": f.statement, "data": f.data,
                      "digest": f.digest} for f in findings]
            (source / "findings.json").write_text(json.dumps(known), encoding="utf-8")
            for number in range(1, self.max_starts + 1):
                row = self.controller.request(
                    tenant=self.tenant, kind=kind, goal=f"{ticket.id}: {kind}", spec=spec,
                    source=source, actor=Actor("delivery-flow"),
                    workflow_id=self.workflow(ticket.id), parent_id=parent.id if parent else None,
                    request_key=f"{self.workflow(ticket.id)}:{key}" + (f":start:{number}" if number > 1 else ""),
                    code_version=commit, args_digest=args_digest,
                )
                self.controller.run(row)
                parent = row = self.controller.get(self.tenant, row.id)
                if row.state not in ENDED:
                    return Stage("WAITING", reason=f"{kind} {row.state}")
                if row.state != "LOST" and row.reason_code not in NOT_STARTED:
                    return row
                ended = datetime.fromisoformat(row.ended_at or row.created_at)
                if (datetime.now(UTC) - ended).total_seconds() < self.retry_seconds * 2 ** (number - 1):
                    return Stage("WAITING", reason=f"{kind} {row.state} {row.reason_code}")
        return Stage("FAILED", reason=f"{kind} did not run in {self.max_starts} attempts")

    @staticmethod
    def workflow(ticket_id: str) -> str:
        return "delivery:" + ticket_id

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
        for item in self.store.rows("artifact", self.tenant, execution_id=row.id):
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
            ticket = self.tickets.read(ticket_id)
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
        parent = self._box(ticket, "delivery.triage", "triage", base, self.triage, None, [], kept)
        if isinstance(parent, Stage):
            return parent
        if parent.state != "DESTROYED":
            return Stage("FAILED", reason=f"triage {parent.state} {parent.reason_code}")
        known = self._findings(parent)
        if not any(f.kind == "DEFECT" for f in known):
            return Stage("NOT_REPRODUCED", reason=known[0].statement[:300] if known else None)
        try:
            proof = self._proof(known, base)
        except ValueError as error:
            return Stage("FAILED", reason=str(error))
        for number in range(1, self.max_fixes + 1):
            fix = self._box(ticket, "delivery.fix", f"fix:{number}", base, self.fix, parent, known)
            if isinstance(fix, Stage):
                return fix
            parent = fix
            if fix.state != "DESTROYED":
                continue
            with tempfile.TemporaryDirectory(prefix="delivery-", dir=self.controller.staging) as name:
                change = Path(name) / "change"
                change.mkdir()
                self._change(fix, change)
                try:
                    self._put(change, proof)
                    commit = self.repository.commit(
                        base, change, self.protected, f"{ticket.id}: {ticket.title}"
                    )
                    if not all(self.repository.holds(commit, path) for path in proof):
                        raise ChangeRefusedError("The change deletes the test of the triage box")
                except ChangeRefusedError:
                    known += self._findings(fix)
                    continue
                low_risk = self.low_risk(change)
            box = self._box(ticket, "delivery.test", f"test:{commit}", commit, self.test, fix, [])
            if isinstance(box, Stage):
                return replace(box, commit=commit)
            result = self._result(box, commit)
            if result is not None and result.data.get("passed") is True:
                return self._deliver(ticket, commit, box, result, low_risk)
            known += [*self._findings(fix), *self._findings(box)]
        return Stage("FIX_LIMIT", reason=f"{self.max_fixes} fixes did not pass")

    def _deliver(
        self, ticket: Ticket, commit: str, box: Execution, result: Finding, low_risk: bool
    ) -> Stage:
        # Sample: The PR reply is lost. Find the PR by its branch. Create no second one.
        branch = "agencution/" + ticket.id.lower()
        landed = self._landed(branch, commit)
        if not landed and not self.repository.set_branch(branch, commit):
            return Stage("BRANCH_CHANGED", commit, reason=f"Another commit is on {branch}")
        pull = self.pulls.find(branch)
        if pull is None:
            text = result.statement.replace("`", "'")
            old = self.repository.base(commit, self.repository.head())
            names = "\n".join(sorted(self.repository.changed(old, commit)))[:5000].replace("`", "'")
            body = (f"**Merge when the check `agencution` is green.**\n\nCommit {commit}\n\nChanged files:\n```\n{names}\n```\n\nTests:\n```\n{text}\n```\n\n"
                    f"Test box: {box.id}\nResult: {result.digest}")
            pull = self.pulls.create(branch, self.repository.main, f"{ticket.id}: {ticket.title}", body)
        if low_risk and result.status == "PROPOSED":
            self._review(result, self.controller.policy.name, "Low-risk change")
        reviews = self._reviews(box, result)
        if "REFUSED" in reviews:
            if not landed:
                self._show(commit, "failure", "A person refused the result")
            return Stage("REFUSED", commit, pull,
                         "A person refused the result" + (", but main has the change" if landed else ""))
        if landed:
            return self._after(ticket, commit, landed, box, pull)
        if fault := self._check(ticket, commit, box, pull):
            return fault
        if not reviews & {"ACCEPTED"}:
            return Stage("WAITING_REVIEW", commit, pull)
        for _ in range(3):
            if landed := self._landed(branch, commit):
                return self._after(ticket, commit, landed, box, pull)
            main = self.repository.head()
            try:
                merged = self.repository.merge(main, commit, f"Merge {ticket.id}")
            except GitError as error:
                return Stage("MERGE_CONFLICT", commit, pull, str(error))
            check = self._box(ticket, "delivery.test", f"merge:{merged}", merged, self.test, box, [])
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

    def _show(self, commit: str, state: str, text: str) -> None:
        # Sample: The PR of C-2 is green for main C-1. Look again 30 s later. Send nothing.
        if self.shown.get(commit) != (state, text):
            self.pulls.check(commit, state, text)
            self.shown[commit] = (state, text)

    def _check(self, ticket: Ticket, commit: str, box: Execution, pull: str) -> Stage | None:
        # Sample: Main did not change after the fix. Show green and start no box.
        # Sample: Main gets C-9. Show pending. Test C-9 together with C-2. The tests pass. Show green for C-9.
        # Sample: The tests fail. Show red and return MERGE_TEST_FAILED. Main gets C-10. Test again.
        main = self.repository.head()
        good = f"Tests passed together with {self.repository.main} {main[:7]}"
        try:
            merged = self.repository.merge(main, commit, f"Merge {ticket.id}")
        except GitError as error:
            self._show(commit, "failure", f"The change has a conflict with {self.repository.main} {main[:7]}")
            return Stage("MERGE_CONFLICT", commit, pull, str(error))
        if not self.repository.same(merged, commit):
            if self.shown.get(commit) != ("success", good):
                self._show(commit, "pending", f"Tests must pass together with {self.repository.main} {main[:7]}")
            check = self._box(ticket, "delivery.test", f"merge:{merged}", merged, self.test, box, [])
            if isinstance(check, Stage):
                return replace(check, commit=merged, pull_request=pull)
            proof = self._result(check, merged)
            if proof is None or proof.data.get("passed") is not True:
                self._show(commit, "failure", f"Tests failed together with {self.repository.main} {main[:7]}")
                return Stage("MERGE_TEST_FAILED", merged, pull)
        if self.repository.head() != main:
            self._show(commit, "pending", f"{self.repository.main} changed during the test")
            return Stage("WAITING", commit, pull, "The main branch changed during the test")
        self._show(commit, "success", good)
        return None

    def _reviews(self, box: Execution, result: Finding) -> set[str]:
        # Sample: Main changed after test box 1. Box 2 tests the merge. Priya accepts the finding of box 2. Return ACCEPTED.
        found, known = {result.status}, {box.id}
        for row in self.store.rows("execution", self.tenant, workflow_id=box.workflow_id, kind="delivery.test"):
            if row.parent_id in known:
                known.add(row.id)
                if proof := self._result(row, row.code_version or ""):
                    found.add(proof.status)
        return found

    def _landed(self, branch: str, commit: str) -> str | None:
        # Sample: Priya merges the PR on GitHub. Return the commit on main. The PR is open. Return None.
        found = self.repository.landed(commit)
        if found is None and (found := self.pulls.merged(branch, commit, self.repository.main)):
            return found if self.repository.contains(found) else None
        return found

    def _after(self, ticket: Ticket, commit: str, landed: str, box: Execution, pull: str) -> Stage:
        # Sample: Priya made M-1 on GitHub. Test M-1. The tests pass. Close PAY-101. Return MERGED_ON_GITHUB.
        # Sample: Agencution made M-1 and then stopped. Start again. Return MERGED.
        # Sample: M-1 has a test that fails. Return MERGE_TEST_FAILED. PAY-101 stays open.
        check = self._box(ticket, "delivery.test", f"merge:{landed}", landed, self.test, box, [])
        if isinstance(check, Stage):
            return replace(check, commit=landed, pull_request=pull)
        proof = self._result(check, landed)
        if proof is None or proof.data.get("passed") is not True:
            return Stage("MERGE_TEST_FAILED", landed, pull, "Main already has this commit")
        if self.repository.made(landed, commit, f"Merge {ticket.id}"):
            return self._close(ticket, commit, pull)
        return self._close(ticket, commit, pull, "MERGED_ON_GITHUB")

    def _accepted(self, result: Finding) -> bool:
        return self.store.one("review", self.tenant, finding_id=result.id, decision="ACCEPTED") is not None

    def _both_changed(self, main: str, commit: str) -> list[str]:
        # Sample: The fix and a newer main both change refund.py. Return refund.py.
        base = self.repository.base(main, commit)
        return sorted(self.repository.changed(base, main) & self.repository.changed(base, commit))

    def _close(self, ticket: Ticket, commit: str, pull: str, state: str = "MERGED") -> Stage:
        key = canonical_digest([ticket.id, commit])
        self.tickets.close(ticket.id, key, f"{state}: {commit} from {pull}")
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
