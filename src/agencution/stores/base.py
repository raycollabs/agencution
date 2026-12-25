from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from agencution.records import (
    JSON_COLUMNS,
    KEYS,
    TABLES,
    ExecutionEvent,
    Finding,
    Record,
    Review,
    columns,
    table_of,
    to_dict,
)


class StoreConflictError(RuntimeError):
    pass


class StoreUnavailableError(RuntimeError):
    pass


class CapabilityError(RuntimeError):
    pass


@dataclass(frozen=True)
class Capabilities:
    multi_controller: bool
    row_security: bool
    text_search: bool = True
    vector_search: bool = False


@dataclass(frozen=True)
class Insert:
    record: Record


@dataclass(frozen=True)
class Update:
    table: str
    key: tuple[Any, ...]
    changes: dict[str, Any]
    expect: dict[str, Any] = field(default_factory=dict)


Operation = Insert | Update


def deletes(operations: Sequence[Operation]) -> bool:
    # Sample: Pass the DELETED event of box E-1. Return True. Pass finding F-1. Return False.
    return any(
        isinstance(o, Insert) and isinstance(o.record, ExecutionEvent)
        and o.record.event_type == "DELETED" for o in operations
    )


@dataclass(frozen=True)
class Hit:
    finding: Finding
    score: float


def utc_now() -> str:
    # Sample: Read the clock at 10:00 UTC. Return 2026-12-24T10:00:00.000001Z or a similar text.
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _plain(value: Any) -> Any:
    # Sample: Pass a PostgreSQL time of 10:00 UTC. Return the text with six decimals and Z.
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return value


def _stored(name: str, value: Any) -> Any:
    # Sample: Pass created_at 2026-12-24T10:00:00Z. Return it with six decimals. Pass no zone. Raise ValueError.
    if name in JSON_COLUMNS:
        return json.dumps(value, ensure_ascii=False)
    if value is not None and name.endswith(("_at", "_until")):
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            raise ValueError("A time value needs a zone")
        return _plain(moment)
    return value


class SqlStore:
    capabilities: Capabilities
    prefix = ""
    mark = "?"
    errors: tuple[type[Exception], ...] = ()
    conflicts: tuple[type[Exception], ...] = ()

    def __init__(self) -> None:
        self.lock = threading.RLock()

    def _execute(self, sql: str, args: Sequence[Any] = ()) -> Any:
        raise NotImplementedError

    def _begin(self) -> None:
        raise NotImplementedError

    def _commit(self, operations: Sequence[Operation]) -> None:
        raise NotImplementedError

    def _rollback(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def require(self, *names: str) -> None:
        # Sample: Ask SQLite for multi_controller. Raise CapabilityError that names it.
        missing = [name for name in names if not getattr(self.capabilities, name)]
        if missing:
            raise CapabilityError("The store does not have: " + ", ".join(missing))

    def write(self, *operations: Operation) -> None:
        # Sample: Write five findings. The third one fails. Check that no row remains.
        with self.lock:
            try:
                self._begin()
                for operation in operations:
                    self._apply(operation)
                self._commit(operations)
            except BaseException as error:
                self._rollback()
                if isinstance(error, self.conflicts):
                    raise StoreConflictError(str(error).splitlines()[0]) from None
                if isinstance(error, self.errors):
                    raise StoreUnavailableError(type(error).__name__) from error
                raise

    def _apply(self, operation: Operation) -> None:
        # Sample: Update E-1 from APPROVED to RUNNING. E-1 is CANCELLED. Raise StoreConflictError.
        if isinstance(operation, Insert):
            table = table_of(operation.record)
            row = to_dict(operation.record)
            names = columns(table)
            values = [_stored(name, row[name]) for name in names]
            marks = ", ".join([self.mark] * len(names))
            self._execute(
                f"INSERT INTO {self.prefix}{table} ({', '.join(names)}) VALUES ({marks})",
                values,
            )
            return
        known = set(columns(operation.table))
        if not operation.changes or (set(operation.changes) | set(operation.expect)) - known:
            raise ValueError("The update has an unknown column or no change")
        keys = dict(zip(KEYS[operation.table], operation.key, strict=True))
        sets = ", ".join(f"{name} = {self.mark}" for name in operation.changes)
        test, args = self._where({**keys, **operation.expect})
        cursor = self._execute(
            f"UPDATE {self.prefix}{operation.table} SET {sets} WHERE {test}",
            [*(_stored(name, value) for name, value in operation.changes.items()), *args],
        )
        if cursor.rowcount != 1:
            raise StoreConflictError(f"The {operation.table} row changed or is absent")

    def _where(self, wanted: dict[str, Any]) -> tuple[str, list[Any]]:
        # Sample: Pass owner None and state RUNNING. Return owner IS NULL AND state = ?.
        parts: list[str] = []
        args: list[Any] = []
        for name, value in wanted.items():
            if value is None:
                parts.append(f"{name} IS NULL")
            elif isinstance(value, tuple):
                parts.append(f"{name} IN ({', '.join([self.mark] * len(value))})")
                args.extend(value)
            else:
                parts.append(f"{name} = {self.mark}")
                args.append(value)
        return " AND ".join(parts), args

    def _read(self, table: str, sql: str, args: Sequence[Any]) -> list[tuple[Any, ...]]:
        with self.lock:
            try:
                return [tuple(row) for row in self._execute(sql, args).fetchall()]
            except self.errors as error:
                self._rollback()
                raise StoreUnavailableError(type(error).__name__) from error

    def _record(self, table: str, row: Sequence[Any]) -> Any:
        names = columns(table)
        values = {
            name: json.loads(value) if name in JSON_COLUMNS and isinstance(value, str)
            else _plain(value)
            for name, value in zip(names, row, strict=True)
        }
        return TABLES[table](**values)

    def rows(
        self, table: str, tenant: str, *, limit: int = 1000, newest: bool = False, **where: Any
    ) -> list[Any]:
        # Sample: Read findings of tenant oil with status ACCEPTED. Return no gas finding.
        if set(where) - set(columns(table)) or not 1 <= limit <= 100_000:
            raise ValueError("The query has an unknown column or limit")
        test, args = self._where({"tenant": tenant, **where})
        way = " DESC" if newest else ""
        last = "seq" if table == "execution_event" else "id"
        first = "execution_id, " if table == "execution_event" else f"created_at{way}, "
        names = ", ".join(columns(table))
        found = self._read(
            table,
            f"SELECT {names} FROM {self.prefix}{table} WHERE {test} "
            f"ORDER BY {first}{last}{way} LIMIT {int(limit)}",
            args,
        )
        return [self._record(table, row) for row in found]

    def one(self, table: str, tenant: str, **where: Any) -> Any | None:
        # Sample: Read execution E-1. Return it. Read E-9. Return None.
        found = self.rows(table, tenant, limit=1, **where)
        return found[0] if found else None

    def cost(self, tenant: str | None, *, workflow_id: str | None = None, since: str | None = None) -> int:
        # Sample: Ticket PAY-101 has boxes of 0.02 and 0.03 USD. Return 50000 millionths of 1 USD.
        where = {k: v for k, v in (("tenant", tenant), ("workflow_id", workflow_id)) if v is not None}
        test, args = self._where(where)
        if since is not None:
            test += (" AND " if test else "") + f"started_at >= {self.mark}"
            args.append(_stored("started_at", since))
        sql = f"SELECT coalesce(sum(cost_usd_micros), 0) FROM {self.prefix}execution WHERE {test or '1 = 1'}"
        return int(self._read("execution", sql, args)[0][0])

    def tenants(self) -> list[str]:
        # Sample: Hold boxes of oil and gas. Return gas and oil.
        sql = f"SELECT DISTINCT tenant FROM {self.prefix}execution ORDER BY tenant"
        return [str(row[0]) for row in self._read("execution", sql, ())]

    def review(self, review: Review) -> None:
        # Sample: Accept F-1 with its exact digest. Check one review and status ACCEPTED.
        self.write(
            Insert(review),
            Update(
                "finding",
                (review.tenant, review.finding_id),
                {"status": review.decision},
                {"digest": review.finding_digest},
            ),
        )

    def search(
        self,
        tenant: str,
        text: str,
        *,
        limit: int = 10,
        statuses: tuple[str, ...] = ("PROPOSED", "ACCEPTED"),
        sensitivities: tuple[str, ...] = ("PUBLIC", "INTERNAL"),
    ) -> list[Hit]:
        raise NotImplementedError
