from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from agencution.records import DELETED, apply_sqlite, columns, open_sqlite
from agencution.stores.base import (
    Capabilities,
    Hit,
    Operation,
    SqlStore,
    StoreUnavailableError,
    deletes,
)
from agencution.stores.lock import FolderLock


class SqliteStore(SqlStore):
    capabilities = Capabilities(multi_controller=False, row_security=False)
    errors = (sqlite3.OperationalError, sqlite3.DatabaseError)
    conflicts = (sqlite3.IntegrityError,)

    def __init__(self, path: str | Path, *, readonly: bool = False) -> None:
        # Sample: Open agencution.db two times for writing. The second open raises StoreConflictError.
        super().__init__()
        self.path = Path(path).resolve()
        self.guard: FolderLock | None = None
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.guard = FolderLock(self.path.with_name(self.path.name + ".lock"))
        elif not self.path.is_file():
            raise StoreUnavailableError("The store has no data yet")
        try:
            self.db = open_sqlite(self.path, readonly=readonly)
            if not readonly:
                apply_sqlite(self.db)
        except BaseException:
            if self.guard:
                self.guard.release()
            raise

    def _execute(self, sql: str, args: Sequence[Any] = ()) -> Any:
        return self.db.execute(sql, args)

    def _begin(self) -> None:
        self.db.execute("BEGIN IMMEDIATE")

    def _commit(self, operations: Sequence[Operation]) -> None:
        # Sample: Delete the texts of box E-1. Read the bytes of agencution.db. Do not find the old title.
        self.db.execute("COMMIT")
        if deletes(operations):
            with suppress(sqlite3.OperationalError):
                self.db.execute("INSERT INTO finding_search (finding_search) VALUES ('optimize')")
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    def _rollback(self) -> None:
        if self.db.in_transaction:
            self.db.execute("ROLLBACK")

    def close(self) -> None:
        self.db.close()
        if self.guard:
            self.guard.release()

    def search(
        self,
        tenant: str,
        text: str,
        *,
        limit: int = 10,
        statuses: tuple[str, ...] = ("PROPOSED", "ACCEPTED"),
        sensitivities: tuple[str, ...] = ("PUBLIC", "INTERNAL"),
    ) -> list[Hit]:
        # Sample: Search 'refund "x' for tenant oil. Quote each word. Return F-1.
        words = re.findall(r"\w+", text)
        if not words or not 1 <= limit <= 100:
            raise ValueError("Search needs words and a limit of 1 to 100")
        query = " OR ".join(f'"{word}"' for word in words)
        test, args = self._where(
            {"f.tenant": tenant, "f.status": statuses, "f.sensitivity": sensitivities}
        )
        names = ", ".join("f." + name for name in columns("finding"))
        found = self._read(
            "finding",
            f"SELECT {names}, -bm25(finding_search, 0, 0, 2.0, 1.0) AS score "
            "FROM finding_search JOIN finding f "
            "ON f.tenant = finding_search.tenant AND f.id = finding_search.id "
            f"WHERE finding_search MATCH ? AND f.title <> '{DELETED}' AND {test} ORDER BY score DESC, f.id LIMIT {int(limit)}",
            [query, *args],
        )
        return [Hit(self._record("finding", row[:-1]), float(row[-1])) for row in found]
