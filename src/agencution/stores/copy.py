from __future__ import annotations

from dataclasses import replace
from typing import Any

from agencution.records import KEYS, TABLES, to_dict
from agencution.stores.base import Insert, Operation, SqlStore, StoreConflictError, Update


def _key(table: str, record: Any) -> tuple[Any, ...]:
    return tuple(getattr(record, name) for name in KEYS[table])


def copy_store(source: SqlStore, target: SqlStore, batch: int = 200) -> dict[str, int]:
    # Sample: Copy 1,000 findings. Stop at 500. Copy again. Check 1,000 equal rows and no duplicate.
    counts = dict.fromkeys(TABLES, 0)
    for tenant in source.tenants():
        late: list[tuple[Any, Any]] = []
        for table in TABLES:
            wanted = source.rows(table, tenant, limit=100_000)
            if len(wanted) == 100_000:
                raise ValueError("The copy limit is 99,999 rows for each table and tenant")
            held = {_key(table, r): r for r in target.rows(table, tenant, limit=100_000)}
            if table == "execution":
                wanted = _parents_first(wanted)
            missing: list[Operation] = []
            for record in wanted:
                other = held.get(_key(table, record))
                fresh = replace(record, status="PROPOSED") if table == "finding" else record
                if other is None:
                    missing.append(Insert(fresh))
                elif table == "finding":
                    if other.digest != record.digest:
                        raise StoreConflictError("The target has another finding with this ID")
                elif to_dict(other) != to_dict(record):
                    raise StoreConflictError(f"The target has another {table} row with this key")
                if table == "finding" and (other or fresh).status != record.status:
                    late.append((other or fresh, record))
            for start in range(0, len(missing), batch):
                target.write(*missing[start : start + batch])
            counts[table] += len(wanted)
        for before, record in late:
            target.write(
                Update(
                    "finding",
                    (tenant, record.id),
                    {"status": record.status},
                    {"status": before.status},
                )
            )
        for table in TABLES:
            left = {_key(table, r): to_dict(r) for r in source.rows(table, tenant, limit=100_000)}
            right = {_key(table, r): to_dict(r) for r in target.rows(table, tenant, limit=100_000)}
            if any(right.get(key) != row for key, row in left.items()):
                raise StoreConflictError(f"The {table} rows differ after the copy")
    return counts


def _parents_first(records: list[Any]) -> list[Any]:
    # Sample: Box E-2 has parent E-1 and the same time. Return E-1 before E-2.
    waiting = {record.id: record for record in records}
    result: list[Any] = []
    while waiting:
        ready = [r for r in waiting.values() if r.parent_id not in waiting]
        if not ready:
            raise StoreConflictError("The execution parents form a loop")
        for record in ready:
            result.append(record)
            del waiting[record.id]
    return result
