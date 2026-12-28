from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import threading
import time
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from agencution.boxes.artifacts import FolderArtifacts
from agencution.boxes.docker import (
    BoxGoneError,
    DockerRuntime,
    OutputRefusedError,
    RuntimeUnavailableError,
)
from agencution.boxes.session import Session
from agencution.boxes.spec import BoxSpec, folder_digest
from agencution.boxes.submit import ManifestError, redact, submit
from agencution.contracts.digest import canonical_digest
from agencution.gateway import Gateway
from agencution.records import DELETED, Execution, ExecutionEvent, OutboxItem, Review
from agencution.stores import (
    Insert,
    SqlStore,
    StoreConflictError,
    StoreUnavailableError,
    Update,
    utc_now,
)
from agencution.stores.base import Operation

ROWS = 100_000
OLD_SECONDS = 86_400
HOST_SECONDS = 600
STAGED = re.compile(r"[0-9a-f]{32}(\.[0-9a-f]{8})?|delivery-.+")
ENDED = ("DESTROYED", "FAILED", "CANCELLED", "LOST")
WAITING = ("REQUESTED", "APPROVED")
ACTIVE = ("RUNNING", "SUBMITTING", "SUBMITTED", "HOLD")


class ActionDeniedError(PermissionError):
    pass


class StaleContinuationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Actor:
    id: str
    roles: frozenset[str] = frozenset()
    person: bool = False


@dataclass(frozen=True)
class Policy:
    name: str = "policy/v1"
    auto_run_kinds: frozenset[str] = frozenset()
    auto_accept_kinds: frozenset[str] = frozenset()
    max_seconds: int = 3600
    hold_seconds: int = 86_400
    max_commands: int = 1000


def move(source: Path, target: Path) -> None:
    # Sample: A virus scanner holds a file of the folder for 0.3 s. Windows refuses the move. Try again. Check the new folder.
    for last in (False,) * 39 + (True,):
        try:
            source.rename(target)
            return
        except PermissionError:
            if last:
                raise
            time.sleep(0.05)


def _later(seconds: float) -> str:
    # Sample: Add 30 s to the present time. Return a UTC text.
    moment = datetime.now(UTC) + timedelta(seconds=seconds)
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


class Controller:
    def __init__(
        self, store: SqlStore, artifacts: FolderArtifacts, runtime: DockerRuntime,
        staging: str | Path, policy: Policy, *, name: str = "", lease_seconds: float = 30,
        gateway: Gateway | None = None,
    ) -> None:
        # Sample: Make controller C-1 with a lease of 30 s. It renews each lease while a box runs.
        self.store, self.artifacts, self.runtime = store, artifacts, runtime
        self.staging, self.policy = Path(staging).resolve(), policy
        self.name = name or "controller-" + secrets.token_hex(4)
        self.lease_seconds, self.gateway = lease_seconds, gateway
        self.staging.mkdir(parents=True, exist_ok=True)
        self.staging.chmod(0o700)
        self.mine: set[tuple[str, str]] = set()

    def _folder(self, tenant: str, execution_id: str) -> Path:
        # Sample: Box E-1 of oil and box E-1 of gas have separate folders.
        text = canonical_digest([tenant, execution_id])
        return self.staging / text[:32]

    def _ready(self, row: Execution, session: bool) -> bool:
        # Sample: E-1 is a session box. A worker asks for a command box. Return False.
        try:
            text = (self._folder(row.tenant, row.id) / "spec.json").read_text(encoding="utf-8")
            return bool(json.loads(text).get("session", False)) == session
        except OSError:
            return False
        except ValueError:
            return not session

    def _event(
        self, tenant: str, execution_id: str, event_type: str, state: str | None, actor: str,
        reason: str | None = None, note: str | None = None, output_digest: str | None = None,
        args_digest: str | None = None,
    ) -> Insert:
        last = self.store.rows(
            "execution_event", tenant, execution_id=execution_id, newest=True, limit=1
        )
        return Insert(ExecutionEvent(
            tenant=tenant, execution_id=execution_id, seq=last[0].seq + 1 if last else 1,
            event_type=event_type, state=state, actor=actor, reason_code=reason,
            note=note, args_digest=args_digest, output_digest=output_digest, created_at=utc_now(),
        ))

    def _move(
        self, row: Execution, state: str, actor: str, reason: str | None = None,
        note: str | None = None, output_digest: str | None = None, lease: str | None = None,
        **changes: Any,
    ) -> tuple[Operation, ...]:
        # Sample: Move E-1 from RUNNING to SUBMITTING. Another controller took it. The write conflicts.
        # Sample: Move E-1 to LOST with lease 10:00:30. Its owner renewed the lease to 10:01:00. The write conflicts.
        if state in ENDED:
            changes["ended_at"] = utc_now()
        return (
            Update(
                "execution", (row.tenant, row.id),
                {"state": state, "reason_code": reason, **changes},
                {"state": row.state, "generation": row.generation,
                 **({"lease_until": lease} if lease else {})},
            ),
            self._event(row.tenant, row.id, "STATE", state, actor, reason, note, output_digest),
        )

    def get(self, tenant: str, execution_id: str) -> Execution:
        row = self.store.one("execution", tenant, id=execution_id)
        if row is None:
            raise KeyError(execution_id)
        return row  # type: ignore[no-any-return]

    def request(
        self, *, tenant: str, kind: str, goal: str, spec: BoxSpec, source: Path, actor: Actor,
        workflow_id: str | None = None, parent_id: str | None = None, request_key: str | None = None,
        code_version: str | None = None, args_digest: str | None = None,
    ) -> Execution:
        # Sample: Request box E-1 with key K-1 two times. Return the same box. Copy its input one time.
        if spec.seconds > self.policy.max_seconds:
            raise ActionDeniedError("The box needs more time than the policy permits")
        if spec.model_usd and self.gateway is None:
            raise ValueError("This box needs a model, and the project has no [model] settings")
        if goal == DELETED:
            raise ValueError("This goal is reserved for deleted boxes")
        text = canonical_digest([tenant, request_key]) if request_key else secrets.token_hex(32)
        execution_id = "E-" + text[:20]
        folder = self._folder(tenant, execution_id)
        held = self._same(tenant, execution_id, spec, source)
        if held and (held.state not in WAITING or (folder / "spec.json").is_file()):
            return held
        parent = self.get(tenant, parent_id) if parent_id else None
        part = self.staging / f"{folder.name}.{secrets.token_hex(4)}"
        try:
            self._stage(part, spec, source)
            if held is None:
                state = "APPROVED" if kind in self.policy.auto_run_kinds else "REQUESTED"
                first = parent.workflow_id if parent else "W-" + execution_id[2:]
                row = Execution(
                    tenant=tenant, id=execution_id, workflow_id=workflow_id or first,
                    parent_id=parent_id, kind=kind, goal=goal, state=state,
                    attempt=parent.attempt + 1 if parent and parent.kind == kind else 1,
                    spec_digest=spec.digest, input_digest=folder_digest(part / "in"),
                    code_version=code_version, created_at=utc_now(),
                    model_version=self.gateway.route.name if spec.model_usd and self.gateway else None,
                )
                reason = self.policy.name if state == "APPROVED" else None
                event = self._event(tenant, execution_id, "REQUESTED", state, actor.id, reason,
                                    args_digest=args_digest)
                try:
                    self.store.write(Insert(row), event)
                    held = row
                except StoreConflictError:
                    held = self._same(tenant, execution_id, spec, source)
                    if held is None:
                        raise
            self._place(part, folder, held)
            return held
        finally:
            shutil.rmtree(part, ignore_errors=True)

    def held(self, tenant: str, request_key: str) -> Execution | None:
        # Sample: Key K-1 has a box that ended. Return it. A box that waits without its input gives None.
        row: Execution | None = self.store.one(
            "execution", tenant, id="E-" + canonical_digest([tenant, request_key])[:20])
        if row and row.state in WAITING and not (self._folder(tenant, row.id) / "spec.json").is_file():
            return None
        return row

    def note(self, tenant: str, execution_id: str, event_type: str, actor: Actor, text: str) -> None:
        # Sample: Priya asks for a new round of GH-7. Add one AGAIN event with her name and reason.
        if not actor.person or "operator" not in actor.roles or not text.strip():
            raise ActionDeniedError("A person with the operator role must give a reason")
        self.store.write(self._event(tenant, execution_id, event_type, None, actor.id, note=text[:1000]))

    def _same(
        self, tenant: str, execution_id: str, spec: BoxSpec, source: Path
    ) -> Execution | None:
        # Sample: Key K-1 has input A. Send input A. Return its box. Send input B. Raise StoreConflictError.
        held: Execution | None = self.store.one("execution", tenant, id=execution_id)
        if held and (held.spec_digest, held.input_digest) != (spec.digest, folder_digest(source)):
            raise StoreConflictError("The request key has another box spec or input")
        return held

    @staticmethod
    def _stage(part: Path, spec: BoxSpec, source: Path) -> None:
        # Sample: Copy log.txt with mode 0600. The copy has mode 0644. A link raises ValueError.
        folder_digest(source)
        shutil.copytree(source, part / "in")
        for path in (part / "in", *(part / "in").rglob("*")):
            path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o100 else 0o644)
        (part / "spec.json").write_text(json.dumps(asdict(spec)), encoding="utf-8")

    def _place(self, part: Path, folder: Path, row: Execution) -> None:
        # Sample: Two callers place the input of E-1. Keep one folder. E-1 already ended. Keep none.
        try:
            move(part, folder)
        except OSError:
            if not (folder / "spec.json").is_file() and self.get(row.tenant, row.id).state in WAITING:
                raise
        if self.get(row.tenant, row.id).state in ENDED:
            shutil.rmtree(folder, ignore_errors=True)

    @staticmethod
    def request_digest(row: Execution) -> str:
        # Sample: Show this digest to the operator. Another input gives another digest.
        return canonical_digest([row.spec_digest, row.input_digest])

    def _operator(self, actor: Actor, note: str) -> None:
        if not actor.person or "operator" not in actor.roles:
            raise ActionDeniedError("This action needs a person with the operator role")
        if not note.strip() or len(note) > 1000:
            raise ValueError("This action needs a reason of 1 to 1000 characters")

    def approve(self, tenant: str, execution_id: str, digest: str, actor: Actor, note: str) -> None:
        # Sample: Priya approves the exact digest of E-1. The requester cannot approve it.
        self._operator(actor, note)
        row = self.get(tenant, execution_id)
        first = self.store.one("execution_event", tenant, execution_id=execution_id, seq=1)
        if first is None or first.actor == actor.id:
            raise ActionDeniedError("The requester cannot approve this box")
        if row.state != "REQUESTED" or digest != self.request_digest(row):
            raise StoreConflictError("The box changed after this page was read")
        self.store.write(*self._move(row, "APPROVED", actor.id, "APPROVED_BY_PERSON", note))

    def stop(self, tenant: str, execution_id: str, actor: Actor, note: str) -> None:
        # Sample: Priya stops E-1 or discards its HOLD. Check CANCELLED and one event with the reason.
        self._operator(actor, note)
        for left in (4, 3, 2, 1, 0):
            row = self.get(tenant, execution_id)
            if row.state in (*ENDED, "SUBMITTED"):
                raise StoreConflictError("The box already ended")
            try:
                self.store.write(*self._move(row, "CANCELLED", actor.id, "STOPPED_BY_PERSON", note))
                break
            except StoreConflictError:
                # Sample: A command of the box writes an event at the same moment. Read again. Stop the box.
                if not left:
                    raise
        if (tenant, execution_id) not in self.mine:
            self._clean(row)

    def extend(self, tenant: str, execution_id: str, seconds: int, actor: Actor, note: str) -> None:
        # Sample: Box E-1 has 60 s. Priya adds 120 s. A total above the policy limit is refused.
        self._operator(actor, note)
        row = self.get(tenant, execution_id)
        spec = self._folder(tenant, execution_id) / "spec.json"
        if row.state != "RUNNING" or not spec.is_file():
            raise StoreConflictError("Only a running box of this controller can get more time")
        base = json.loads(spec.read_text(encoding="utf-8"))["seconds"]
        if seconds < 1 or base + self.added(row) + seconds > self.policy.max_seconds:
            raise ActionDeniedError("The policy does not permit this time")
        self.store.write(
            Update("execution", (tenant, execution_id), {"reason_code": "EXTENDED"},
                   {"state": "RUNNING", "generation": row.generation}),
            self._event(tenant, execution_id, "EXTENDED", None, actor.id, f"ADD_{seconds}", note),
        )

    def added(self, row: Execution) -> int:
        # Sample: E-1 has two events ADD_60 and ADD_120. Return 180.
        found = self.store.rows(
            "execution_event", row.tenant, execution_id=row.id, event_type="EXTENDED"
        )
        return sum(int(e.reason_code.removeprefix("ADD_")) for e in found)

    def dead_letters(self, tenant: str) -> list[Execution]:
        # Sample: E-1 failed and E-2 is its retry. E-3 is lost. Return E-3 only.
        ended = self.store.rows("execution", tenant, state=("FAILED", "LOST"), newest=True, limit=1000)
        return [
            row for row in ended
            if row.goal != DELETED and not any(child.kind == row.kind for child in
                       self.store.rows("execution", tenant, parent_id=row.id, limit=100))
        ]

    def delete(self, tenant: str, execution_id: str, actor: Actor, note: str) -> None:
        # Sample: Priya deletes E-1. Its texts and files are gone. Its digests, events and reviews stay.
        self._operator(actor, note)
        row = self.get(tenant, execution_id)
        if row.state not in ENDED or row.goal == DELETED:
            raise StoreConflictError("Only an ended box that is not deleted can be deleted")
        found = self.store.rows("finding", tenant, execution_id=execution_id, limit=ROWS)
        if any(f.sensitivity == "RESTRICTED" for f in found) and "restricted" not in actor.roles:
            raise ActionDeniedError("This box has a restricted finding")
        now = utc_now()
        work: list[Operation] = [
            self._event(tenant, execution_id, "DELETED", None, actor.id, "DELETED_BY_PERSON", note),
            Update("execution", (tenant, execution_id), {"goal": DELETED}, {"goal": row.goal}),
            Insert(OutboxItem(tenant=tenant, id="X-" + execution_id, topic="files.delete",
                              record_type="execution", record_id=execution_id, created_at=now)),
        ]
        for f in found:
            work.append(Update("finding", (tenant, f.id), {
                "title": DELETED, "statement": DELETED, "data": {}, "tags": [], "confidence": None}))
            work.append(Insert(OutboxItem(
                tenant=tenant, id="X-" + f.id, topic="finding.deleted", record_type="finding",
                record_id=f.id, created_at=now)))
            for v in self.store.rows("evidence", tenant, finding_id=f.id, limit=ROWS):
                work.append(Update("evidence", (tenant, v.id), {
                    "reference": DELETED if v.reference is not None else None, "locator": {}}))
            for link in self.store.rows("finding_link", tenant, finding_id=f.id, limit=ROWS):
                if link.target_ref is not None:
                    work.append(Update("finding_link", (tenant, link.id), {"target_ref": DELETED}))
        for a in self.store.rows("artifact", tenant, execution_id=execution_id, limit=ROWS):
            work.append(Update("artifact", (tenant, a.id), {"path": f"{DELETED}/{a.id}"}))
        for c in self.store.rows("continuation", tenant, execution_id=execution_id, limit=ROWS):
            work.append(Update("continuation", (tenant, c.id), {
                "done": [], "remaining": [], "next_action": None, "open_questions": [], "blockers": []}))
        for e in self.store.rows("execution_event", tenant, execution_id=execution_id, limit=ROWS):
            if e.state in ("FAILED", "HOLD") and e.note is not None:
                work.append(Update("execution_event", (tenant, execution_id, e.seq), {"note": DELETED}))
        self.store.write(*work)
        with suppress(RuntimeUnavailableError):
            self._clean(row)
        self._delete_files(tenant)

    def _delete_files(self, tenant: str) -> None:
        # Sample: Another program holds a file of E-1 open. Keep the task. The next recover deletes the file.
        for task in self.store.rows("outbox", tenant, topic="files.delete", done_at=None):
            box = task.record_id
            digests = {a.digest for a in
                       self.store.rows("artifact", tenant, execution_id=box, limit=ROWS)}
            first = self.store.one("execution_event", tenant, execution_id=box, seq=1)
            if first and first.args_digest:
                digests.add(first.args_digest)
            try:
                for digest in digests:
                    self.artifacts.remove(tenant, digest, partial(self._used, tenant, digest))
            except OSError:
                continue
            with suppress(StoreConflictError):
                self.store.write(Update(
                    "outbox", (tenant, task.id), {"done_at": utc_now()}, {"done_at": None}))

    def _used(self, tenant: str, digest: str) -> bool:
        # Sample: E-1 and E-2 have the same file. E-1 is deleted. Return True, because E-2 stays.
        boxes = {a.execution_id for a in self.store.rows("artifact", tenant, digest=digest, limit=ROWS)}
        boxes |= {e.execution_id for e in
                  self.store.rows("execution_event", tenant, args_digest=digest, limit=ROWS)}
        return any(self.get(tenant, box).goal != DELETED for box in boxes)

    def _clean(self, row: Execution) -> None:
        # Sample: Remove the container and the staging folder of E-1.
        try:
            self.runtime.destroy(self.runtime.name(row.tenant, row.id))
        finally:
            shutil.rmtree(self._folder(row.tenant, row.id), ignore_errors=True)

    def claim(
        self, tenant: str | None = None, execution_id: str | None = None, *, session: bool = False
    ) -> Execution | None:
        # Sample: Two controllers claim E-1. One gets it. The other one gets None.
        for owner in [tenant] if tenant else self.store.tenants():
            only: dict[str, Any] = {"id": execution_id} if execution_id else {}
            rows = self.store.rows("execution", owner, state="APPROVED", limit=50, **only)
            ready = [row for row in rows if self._ready(row, session)]
            if not ready and len(rows) == 50:
                # Sample: Another host holds the input of the 50 oldest boxes. Find box 51 with its input here.
                rows = self.store.rows("execution", owner, state="APPROVED", limit=ROWS)
                ready = [row for row in rows if self._ready(row, session)]
            for row in ready:
                changes = {
                    "owner": self.name, "generation": row.generation + 1,
                    "lease_until": _later(self.lease_seconds), "started_at": utc_now(),
                }
                self.mine.add((owner, row.id))
                try:
                    self.store.write(*self._move(row, "RUNNING", self.name, **changes))
                    return self.get(owner, row.id)
                except BaseException as error:
                    # Sample: The store does not answer after the write. Forget E-1. The next recovery ends it.
                    self.mine.discard((owner, row.id))
                    if not isinstance(error, StoreConflictError):
                        raise
        return None

    def _beat(
        self, row: Execution, stop: threading.Event, done: threading.Event, more: list[int]
    ) -> None:
        # Sample: A person cancels E-1. The next beat conflicts and sets the stop flag.
        good = datetime.now(UTC)
        while not done.wait(min(1.0, self.lease_seconds / 4)):
            try:
                self.store.write(Update(
                    "execution", (row.tenant, row.id),
                    {"lease_until": _later(self.lease_seconds)},
                    {"state": "RUNNING", "generation": row.generation},
                ))
                good = datetime.now(UTC)
                more[0] = self.added(row)
            except StoreConflictError:
                stop.set()
                return
            except StoreUnavailableError:
                if (datetime.now(UTC) - good).total_seconds() > self.lease_seconds * 0.8:
                    stop.set()
                    return

    def keep_lease(
        self, row: Execution, code: str | None = None, note: str | None = None,
        args_digest: str | None = None, output_digest: str | None = None,
    ) -> None:
        # Sample: Controller 2 took E-1. Controller 1 sends a command. Raise StoreConflictError before the command.
        # Sample: The gateway writes event 7 at the same moment. Read again. Write the COMMAND event as event 8.
        for left in (4, 3, 2, 1, 0):
            work: list[Operation] = [Update(
                "execution", (row.tenant, row.id), {"lease_until": _later(self.lease_seconds)},
                {"state": "RUNNING", "generation": row.generation},
            )]
            if code:
                work.append(self._event(row.tenant, row.id, "COMMAND", None, self.name, code, note,
                                        output_digest, args_digest))
            try:
                return self.store.write(*work)
            except StoreConflictError:
                now = self.get(row.tenant, row.id)
                if not left or (now.state, now.generation) != ("RUNNING", row.generation):
                    raise

    def open(self, row: Execution) -> Session:
        # Sample: E-1 is an approved session box. Open it. Send two commands. Close it. Check DESTROYED.
        held = self.claim(row.tenant, row.id, session=True)
        if held is None:
            raise StoreConflictError("This is not an approved session box of this controller")
        return Session(self, held)

    def execute(self, row: Execution, session: Session | None = None) -> str:
        # Sample: Run E-1, submit its findings, and destroy the box. Return DESTROYED.
        try:
            return self._execute(row, session)
        except StoreConflictError:
            state = self.get(row.tenant, row.id).state
            if state in ENDED:
                with suppress(RuntimeUnavailableError):
                    self._clean(row)
            return state
        except (StoreUnavailableError, RuntimeUnavailableError):
            return "WAITING"
        except Exception as error:
            # Sample: The collection of E-1 has an unknown fault. Mark E-1 FAILED. E-2 continues.
            with suppress(StoreConflictError, StoreUnavailableError, RuntimeUnavailableError):
                return self._fail(row, "CONTROLLER_ERROR", type(error).__name__)
            return "WAITING"
        finally:
            self.mine.discard((row.tenant, row.id))

    def _execute(self, row: Execution, session: Session | None) -> str:
        folder = self._folder(row.tenant, row.id)
        name = self.runtime.name(row.tenant, row.id)
        raw = json.loads((folder / "spec.json").read_text(encoding="utf-8"))
        raw["command"], raw["allow_hosts"] = tuple(raw["command"]), tuple(raw["allow_hosts"])
        spec = BoxSpec(**raw)
        if (spec.digest, folder_digest(folder / "in")) != (row.spec_digest, row.input_digest):
            return self._fail(row, "INPUT_CHANGED")
        stop, done, more = threading.Event(), threading.Event(), [0]
        beat = threading.Thread(target=self._beat, args=(row, stop, done, more), daemon=True)
        beat.start()
        access = None
        try:
            try:
                if spec.model_usd:
                    if self.gateway is None:
                        raise ValueError("The project has no [model] settings")
                    access = self.gateway.grant(row, spec.model_usd)
                    self.runtime.start(
                        row.tenant, row.id, spec, folder / "in", access.env, self.gateway.host)
                else:
                    self.runtime.start(row.tenant, row.id, spec, folder / "in")
            except (RuntimeUnavailableError, ValueError) as error:
                return self._fail(row, "START_FAILED", str(error))
            work = session.serve if session else self.runtime.run
            result = work(name, spec, stop, lambda: more[0])
            if access and self.gateway:
                self.gateway.end(access)
            log = redact(result.log.decode(errors="replace"))
            if result.reason or result.exit_code:
                return self._fail(row, result.reason or f"EXIT_{result.exit_code}", log)
            shutil.rmtree(folder / "part", ignore_errors=True)
            try:
                self.runtime.collect(name, spec, folder / "part")
                if session:
                    session.keep(folder / "part")
            except (BoxGoneError, OutputRefusedError) as error:
                return self._fail(row, "OUTPUT_REFUSED", str(error))
            move(folder / "part", folder / "out")
        finally:
            if access and self.gateway:
                self.gateway.end(access)
            done.set()
            beat.join()
        self.store.write(*self._move(row, "SUBMITTING", self.name))
        return self.finish(self.get(row.tenant, row.id))

    @contextmanager
    def _leased(self, row: Execution) -> Iterator[None]:
        # Sample: The submission of E-1 needs 60 s and the lease is 30 s. Renew it at once and then each second.
        # Sample: Another host already marked E-1 LOST. Raise StoreConflictError before the submission starts.
        def renew() -> None:
            self.store.write(Update(
                "execution", (row.tenant, row.id), {"lease_until": _later(self.lease_seconds)},
                {"state": row.state, "generation": row.generation},
            ))

        def beat() -> None:
            # Sample: The store does not answer one time. Try again. The state changed. Stop.
            while not done.wait(min(1.0, self.lease_seconds / 4)):
                try:
                    renew()
                except StoreConflictError:
                    return
                except StoreUnavailableError:
                    continue

        renew()
        done = threading.Event()
        worker = threading.Thread(target=beat, daemon=True)
        worker.start()
        try:
            yield
        finally:
            done.set()
            worker.join()

    def _held_again(self, row: Execution) -> str:
        # Sample: E-1 has the same damaged manifest. Keep HOLD and end the lease. A person cancelled E-1. Return CANCELLED.
        with suppress(StoreConflictError):
            self.store.write(Update(
                "execution", (row.tenant, row.id), {"lease_until": utc_now()},
                {"state": "HOLD", "generation": row.generation},
            ))
        return self.get(row.tenant, row.id).state

    def _fail(self, row: Execution, reason: str, log: str = "") -> str:
        # Sample: The command returns 3. Check FAILED, reason EXIT_3, the log end, and no container.
        digest = hashlib.sha256(log.encode()).hexdigest() if log else None
        note = log.strip().replace("\0", "")[-900:] or None
        self.store.write(*self._move(row, "FAILED", self.name, reason, note, digest))
        self._clean(row)
        return "FAILED"

    def finish(self, row: Execution) -> str:
        # Sample: The artifact folder is full. Check HOLD. Free space. Finish again. Check DESTROYED.
        try:
            with self._leased(row):
                submission = submit(
                    self.store, self.artifacts, row, self._folder(row.tenant, row.id) / "out",
                    self._move(row, "SUBMITTED", self.name),
                )
        except StoreConflictError as error:
            now = self.get(row.tenant, row.id)
            if (now.state, now.generation) != (row.state, row.generation):
                raise
            if row.state == "HOLD":
                return self._held_again(row)
            self.store.write(
                *self._move(row, "HOLD", self.name, "MANIFEST_REFUSED", str(error)[:900])
            )
            return "HOLD"
        except StoreUnavailableError:
            raise
        except Exception as error:
            if row.state == "HOLD":
                return self._held_again(row)
            reason = "STORAGE_ERROR" if isinstance(error, OSError) else "MANIFEST_REFUSED"
            note = str(error)[:900] if isinstance(error, ManifestError) else type(error).__name__
            self.store.write(*self._move(row, "HOLD", self.name, reason, note))
            return "HOLD"
        self._auto_accept(row, submission.id)
        return self._destroy(self.get(row.tenant, row.id))

    def _auto_accept(self, row: Execution, submission_id: str) -> None:
        # Sample: Policy accepts METRIC findings. Check one review by policy/v1. A FACT stays PROPOSED.
        # Sample: A box submits 1200 METRIC findings. Check 1200 reviews.
        for kind in sorted(self.policy.auto_accept_kinds):
            for item in self.store.rows(
                "finding", row.tenant, submission_id=submission_id, kind=kind, status="PROPOSED",
                limit=100_000,
            ):
                self.store.review(Review(
                    tenant=row.tenant, id="R-" + item.id[2:], finding_id=item.id,
                    finding_digest=item.digest, decision="ACCEPTED", reviewer=self.policy.name,
                    reason="Automatic kind " + kind, created_at=utc_now(),
                ))

    def _destroy(self, row: Execution) -> str:
        self._clean(row)
        self.store.write(*self._move(row, "DESTROYED", self.name))
        return "DESTROYED"

    def recover(self) -> dict[str, str]:
        # Sample: Controller 1 stopped with 3 boxes. Controller 2 ends each one. Return 3 states.
        result, known, names, full = {}, set(), self.runtime.names(), False
        folders = self._old_folders()
        for tenant in self.store.tenants():
            self._delete_files(tenant)
            rows = self.store.rows("execution", tenant, state=(*WAITING, *ACTIVE), limit=ROWS)
            full = full or len(rows) == ROWS
            for row in rows:
                known |= {self.runtime.name(tenant, row.id), self._folder(tenant, row.id).name}
                if row.state in WAITING:
                    continue
                if (tenant, row.id) in self.mine or (row.lease_until or "") > utc_now():
                    continue
                try:
                    result[row.id] = self._recover(row)
                except StoreConflictError:
                    result[row.id] = self.get(tenant, row.id).state
                except RuntimeUnavailableError:
                    raise
                except Exception as error:
                    # Sample: E-1 has a record that the store cannot keep. Leave E-1. Continue with E-2.
                    result[row.id] = "WAITING: " + type(error).__name__
        if full:
            return result
        for name in names:
            if name not in known:
                self.runtime.destroy(name)
        for folder in folders:
            if folder.name not in known:
                shutil.rmtree(folder, ignore_errors=True)
        return result

    def _old_folders(self) -> list[Path]:
        # Sample: A caller stopped 2 days ago during a copy. Return its folder. Do not return a copy of this hour.
        found, limit = [], time.time() - OLD_SECONDS
        for path in self.staging.iterdir():
            try:
                if STAGED.fullmatch(path.name) and path.stat().st_mtime < limit:
                    found.append(path)
            except FileNotFoundError:
                continue
        return found

    def _recover(self, row: Execution) -> str:
        # Sample: E-1 is SUBMITTED. Destroy it. E-2 is RUNNING with full output. Submit it. E-3 has no output. Mark it LOST.
        # Sample: E-4 is on HOLD and its output is on host 1. Host 2 leaves it. The hold time ends at 10:00. Host 1 can mark it FAILED from 10:00. Host 2 marks it LOST at 10:10.
        # Sample: E-6 is on HOLD without output. The store permits one host only. Mark it LOST at once.
        # Sample: Host 1 renews the lease of E-5 after this read. The change to LOST conflicts.
        held = (self._folder(row.tenant, row.id) / "out").is_dir()
        if row.state == "SUBMITTED":
            submission = self.store.one("submission", row.tenant, execution_id=row.id)
            if submission is not None:
                self._auto_accept(row, submission.id)
            return self._destroy(row)
        events = self.store.rows(
            "execution_event", row.tenant, execution_id=row.id, state="HOLD", limit=1
        )
        limit = self.policy.hold_seconds + (0 if held else HOST_SECONDS)
        expired = bool(events) and _later(-limit) > events[0].created_at
        if held and not expired:
            return self.finish(row)
        away = row.state == "HOLD" and self.store.capabilities.multi_controller
        if away and not expired:
            return "HOLD"
        state, reason = ("FAILED", "HOLD_EXPIRED") if held else (
            "LOST", "HOLD_HOST_LOST" if away else "CONTROLLER_LOST")
        self.store.write(*self._move(row, state, self.name, reason, lease=row.lease_until))
        self._clean(row)
        return state

    def retry(self, tenant: str, execution_id: str, source: Path, spec: BoxSpec) -> Execution:
        # Sample: E-1 is LOST. Request attempt 2 two times. Return one new box with parent E-1.
        row = self.get(tenant, execution_id)
        if row.state not in ("LOST", "FAILED") or row.goal == DELETED:
            raise StoreConflictError("Only a LOST or FAILED box can have a retry")
        return self.request(
            tenant=tenant, kind=row.kind, goal=row.goal, spec=spec, source=source,
            actor=Actor(self.name), parent_id=row.id, request_key="retry:" + row.id,
        )

    def run(self, row: Execution) -> str:
        # Sample: Run E-1 only. Box E-2 also waits. Check that E-2 stays APPROVED.
        held = self.claim(row.tenant, row.id)
        return self.execute(held) if held else self.get(row.tenant, row.id).state

    def run_all(
        self, max_active: int = 4, stop: threading.Event | None = None,
        recover_seconds: float | None = None,
    ) -> dict[str, str]:
        # Sample: Run 200 approved boxes with a limit of 8. Never hold more than 8 boxes.
        # Sample: Box E-1 needs 1 hour. Request E-2 after 5 minutes. Start E-2 in a free slot at once.
        checked = time.monotonic()
        result: dict[str, str] = {}
        active: dict[Future[str], str] = {}
        with ThreadPoolExecutor(max_active) as pool:
            while True:
                while (
                    len(active) < max_active and not (stop and stop.is_set())
                    and (row := self.claim()) is not None
                ):
                    active[pool.submit(self.execute, row)] = row.id
                if not active:
                    return result
                for item in wait(active, timeout=0.5, return_when=FIRST_COMPLETED).done:
                    result[active.pop(item)] = item.result()
                if recover_seconds is not None and time.monotonic() - checked > recover_seconds:
                    checked = time.monotonic()
                    with suppress(StoreUnavailableError, RuntimeUnavailableError):
                        self.recover()

    def continuation(
        self, tenant: str, workflow_id: str, plan_revision: int, input_digest: str
    ) -> dict[str, Any] | None:
        # Sample: Box 1 did partitions 1 to 12. Return next action 13. A new input raises StaleContinuationError.
        found = self.store.rows(
            "continuation", tenant, workflow_id=workflow_id, newest=True, limit=1
        )
        if not found:
            return None
        last = found[0]
        if (last.plan_revision, last.input_digest) != (plan_revision, input_digest):
            raise StaleContinuationError("The plan or the input changed")
        if self.get(tenant, last.execution_id).goal == DELETED:
            raise StaleContinuationError("A person deleted the box of this plan")
        accepted = [
            row for box in self.store.rows("execution", tenant, workflow_id=workflow_id) if box.goal != DELETED
            for row in self.store.rows("finding", tenant, execution_id=box.id, status="ACCEPTED")
        ]
        return {"continuation": last, "findings": accepted}
