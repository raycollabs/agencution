from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agencution.contracts.digest import canonical_digest
from agencution.records import TABLES, apply_sqlite, columns, table_of, to_dict
from agencution.stores.base import Insert, Operation, StoreUnavailableError, Update, deletes
from agencution.stores.lock import FolderLock
from agencution.stores.sqlite import SqliteStore


def _encode(operation: Operation) -> dict[str, Any]:
    # Sample: Encode the insert of F-1. Return its table name and its row.
    # Sample: Encode LOST for E-1 with an expected lease time. Leave out the lease time. The store opens again.
    if isinstance(operation, Insert):
        return {"insert": table_of(operation.record), "row": to_dict(operation.record)}
    return {
        "update": operation.table,
        "key": list(operation.key),
        "changes": operation.changes,
        "expect": {
            k: list(v) if isinstance(v, tuple) else v for k, v in operation.expect.items()
            if k != "lease_until"
        },
    }


def _decode(item: dict[str, Any]) -> Operation:
    # Sample: Decode the JSON of F-1. Return an insert with the same finding.
    if "insert" in item:
        return Insert(TABLES[item["insert"]](**item["row"]))
    expect = {k: tuple(v) if isinstance(v, list) else v for k, v in item["expect"].items()}
    return Update(item["update"], tuple(item["key"]), item["changes"], expect)


class FilesystemStore(SqliteStore):
    def __init__(self, root: str | Path, *, readonly: bool = False) -> None:
        # Sample: Open a folder with 3 commit files and 1 temporary file. Load the 3 commits.
        # Sample: Controller 1 holds the folder. Open it with readonly. Read the 3 commits. A write is refused.
        super(SqliteStore, self).__init__()
        self.root = Path(root).resolve()
        self.commits = self.root / "commits"
        self.readonly, self.guard = readonly, None
        self.fresh, self.old = self.root / "commits.new", self.root / "commits.old"
        self.rewrite = False
        if readonly:
            if not self.commits.is_dir():
                raise StoreUnavailableError("The store has no data yet")
        else:
            self.root.mkdir(parents=True, exist_ok=True)
            self.guard = FolderLock(self.root / "store.lock")
        try:
            if not readonly:
                self._settle()
            self._load()
            if self.rewrite and not readonly:
                self._compact()
        except BaseException:
            if self.guard:
                self.guard.release()
            raise

    def _settle(self) -> None:
        # Sample: The computer stopped between two renames. Use the new folder. Remove the old one.
        if not self.commits.is_dir() and self.old.is_dir():
            (self.fresh if self.fresh.is_dir() else self.old).replace(self.commits)
        for folder in (self.fresh, self.old):
            if folder.is_dir():
                shutil.rmtree(folder)
        self.commits.mkdir(exist_ok=True)

    def _compact(self) -> None:
        # Sample: Hold 40 commits. Delete the texts of box E-1. Write one commit with the present rows. Remove the 40 old files.
        operations: list[Operation] = []
        for table in TABLES:
            names = ", ".join(columns(table))
            for row in self.db.execute(f"SELECT {names} FROM {table} ORDER BY rowid").fetchall():
                item = _encode(Insert(self._record(table, row)))
                if table == "finding":
                    item["row"]["status"] = "PROPOSED"
                operations.append(_decode(item))
        for row in self.db.execute(
            "SELECT tenant, id, status FROM finding WHERE status <> 'PROPOSED'"
        ).fetchall():
            operations.append(Update("finding", (row[0], row[1]), {"status": row[2]}))
        try:
            if self.fresh.is_dir():
                shutil.rmtree(self.fresh)
            self.fresh.mkdir()
            digest = self._save(self.fresh, 1, "", operations)
            for last in (False,) * 19 + (True,):
                try:
                    if self.commits.is_dir():
                        self.commits.replace(self.old)
                    self.fresh.replace(self.commits)
                    break
                except PermissionError:
                    if last:
                        raise
                    time.sleep(0.1)
            self.sequence, self.previous, self.rewrite = 1, digest, False
            shutil.rmtree(self.old)
        except OSError:
            if not self.commits.is_dir():
                self.old.replace(self.commits)

    def _load(self) -> None:
        # Sample: Change one letter in commit 2. Raise StoreUnavailableError that names the file.
        for old in () if self.readonly else self.commits.glob("*.tmp"):
            old.unlink()
        self.db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA foreign_keys = ON")
        apply_sqlite(self.db)
        self.sequence, self.previous = 0, ""
        for path in sorted(self.commits.glob("*.json")):
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
                body = {k: document[k] for k in ("sequence", "previous", "operations")}
                valid = (
                    canonical_digest(body) == document["digest"]
                    and body["sequence"] == self.sequence + 1
                    and body["previous"] == self.previous
                )
            except (ValueError, KeyError, TypeError):
                valid = False
            if not valid:
                raise StoreUnavailableError("A commit file is damaged: " + path.name)
            self.db.execute("BEGIN")
            made = [_decode(item) for item in document["operations"]]
            for operation in made:
                self._apply(operation)
            self.rewrite = self.rewrite or (body["sequence"] > 1 and deletes(made))
            self.db.execute("COMMIT")
            self.sequence, self.previous = body["sequence"], document["digest"]

    def _commit(self, operations: Sequence[Operation]) -> None:
        # Sample: Commit 5 findings as 00000004.json. Stop before the rename. Check no new commit.
        # Sample: Commit a new lease time only. Keep it in memory and add no file.
        if self.readonly:
            raise StoreUnavailableError("The store is open for reading only")
        if all(isinstance(o, Update) and set(o.changes) == {"lease_until"} for o in operations):
            self.db.execute("COMMIT")
            return
        try:
            digest = self._save(self.commits, self.sequence + 1, self.previous, operations)
        except OSError as error:
            raise StoreUnavailableError(type(error).__name__) from error
        self.db.execute("COMMIT")
        self.sequence, self.previous = self.sequence + 1, digest
        self.rewrite = self.rewrite or deletes(operations)
        if self.rewrite:
            self._compact()

    @staticmethod
    def _save(folder: Path, sequence: int, previous: str, operations: Sequence[Operation]) -> str:
        # Sample: Save commit 4. Stop before the rename. Check that 00000004.json is absent.
        body: dict[str, Any] = {
            "sequence": sequence, "previous": previous,
            "operations": [_encode(operation) for operation in operations],
        }
        digest = canonical_digest(body)
        target = folder / f"{sequence:08d}.json"
        temporary = target.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump({**body, "digest": digest}, handle, indent=1, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(target)
        if sys.platform != "win32":
            held = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(held)
            finally:
                os.close(held)
        return digest
