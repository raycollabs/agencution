from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from agencution.records import DELETED, apply_postgres, columns
from agencution.stores.base import Capabilities, Hit, Operation, SqlStore, StoreUnavailableError

LINE: dict[str, Any] = {"keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3}


class PostgresStore(SqlStore):
    capabilities = Capabilities(multi_controller=True, row_security=True)
    prefix = "agencution."
    mark = "%s"

    def __init__(self, url: str, *, migrate: bool = False) -> None:
        # Sample: Open with the writer login. Write E-1. Stop the server. The next write raises StoreUnavailableError.
        import psycopg

        super().__init__()
        self.url = url
        self.errors = (psycopg.Error,)
        self.conflicts = (
            psycopg.IntegrityError, psycopg.DataError, psycopg.errors.DatatypeMismatch,
            psycopg.errors.ProgramLimitExceeded,
        )
        self.db: Any = None
        if migrate:
            try:
                with psycopg.connect(url, connect_timeout=5) as owner:
                    apply_postgres(owner)
            except psycopg.Error as error:
                raise StoreUnavailableError(type(error).__name__) from error

    def _open(self) -> Any:
        # Sample: The server drops the connection. The next call opens a new one.
        # Sample: Another program holds a row for 10 minutes. The call ends with an error after 30 s.
        if self.db is None or self.db.closed or self.db.broken:
            import psycopg

            self.db = psycopg.connect(self.url, connect_timeout=5, autocommit=True, **LINE)
            self.db.execute("SET statement_timeout = '60s'")
            self.db.execute("SET lock_timeout = '30s'")
        return self.db

    def _execute(self, sql: str, args: Sequence[Any] = ()) -> Any:
        return self._open().execute(sql, args)

    def _begin(self) -> None:
        self._open().execute("BEGIN")

    def _commit(self, operations: Sequence[Operation]) -> None:
        self.db.execute("COMMIT")

    def _rollback(self) -> None:
        if self.db is None:
            return
        try:
            if self.db.info.transaction_status != 0:
                self.db.execute("ROLLBACK")
        except self.errors:
            self.db.close()

    def close(self) -> None:
        if self.db is not None:
            self.db.close()

    def search(
        self,
        tenant: str,
        text: str,
        *,
        limit: int = 10,
        statuses: tuple[str, ...] = ("PROPOSED", "ACCEPTED"),
        sensitivities: tuple[str, ...] = ("PUBLIC", "INTERNAL"),
    ) -> list[Hit]:
        # Sample: Search "refund retry" for tenant oil. Match one or both words. Return F-1 first.
        import re

        words = re.findall(r"\w+", text)
        if not words or not 1 <= limit <= 100:
            raise ValueError("Search needs words and a limit of 1 to 100")
        test, args = self._where(
            {"f.tenant": tenant, "f.status": statuses, "f.sensitivity": sensitivities}
        )
        names = ", ".join("f." + name for name in columns("finding"))
        found = self._read(
            "finding",
            f"SELECT {names}, ts_rank_cd(f.search, q) AS score "
            "FROM agencution.finding f, websearch_to_tsquery('english', %s) q "
            f"WHERE f.search @@ q AND f.title <> '{DELETED}' AND {test} ORDER BY score DESC, f.id LIMIT {int(limit)}",
            [" or ".join(words), *args],
        )
        return [Hit(self._record("finding", row[:-1]), float(row[-1])) for row in found]
