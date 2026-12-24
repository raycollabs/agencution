from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agencution.contracts.digest import canonical_digest
from agencution.records import TABLES, apply_sqlite, table_of, to_dict
from agencution.stores.base import Insert, Operation, StoreUnavailableError, Update
from agencution.stores.lock import FolderLock
from agencution.stores.sqlite import SqliteStore


def _encode(operation: Operation) -> dict[str, Any]:
    # Sample: Encode the insert of F-1. Return its table name and its row.
    if isinstance(operation, Insert):
        return {"insert": table_of(operation.record), "row": to_dict(operation.record)}
    return {
        "update": operation.table,
        "key": list(operation.key),
        "changes": operation.changes,
        "expect": {
            k: list(v) if isinstance(v, tuple) else v for k, v in operation.expect.items()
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
        if readonly:
            if not self.commits.is_dir():
                raise StoreUnavailableError("The store has no data yet")
        else:
            self.commits.mkdir(parents=True, exist_ok=True)
            self.guard = FolderLock(self.root / "store.lock")
        try:
            self._load()
        except BaseException:
            if self.guard:
                self.guard.release()
            raise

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
            for item in document["operations"]:
                self._apply(_decode(item))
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
        body: dict[str, Any] = {
            "sequence": self.sequence + 1,
            "previous": self.previous,
            "operations": [_encode(operation) for operation in operations],
        }
        digest = canonical_digest(body)
        target = self.commits / f"{body['sequence']:08d}.json"
        temporary = target.with_suffix(".tmp")
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                json.dump({**body, "digest": digest}, handle, indent=1, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(target)
        except OSError as error:
            raise StoreUnavailableError(type(error).__name__) from error
        self.db.execute("COMMIT")
        self.sequence, self.previous = body["sequence"], digest
        if sys.platform != "win32":
            folder = os.open(self.commits, os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
