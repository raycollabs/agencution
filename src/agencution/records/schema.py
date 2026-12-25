from __future__ import annotations

import hashlib
import sqlite3
from importlib.resources import files
from pathlib import Path
from typing import Any

VERSIONS = (1, 2)
LOCK_ID = 4_702_611_224


class SchemaMismatchError(RuntimeError):
    pass


def script(dialect: str, version: int) -> str:
    # Sample: Read sqlite version 1. Return the text of sqlite_0001.sql.
    if dialect not in ("postgres", "sqlite") or version not in VERSIONS:
        raise ValueError("Unknown schema dialect or version")
    name = f"{dialect}_{version:04d}.sql"
    return files("agencution.records").joinpath("sql", name).read_text(encoding="utf-8")


def _pending(dialect: str, held: dict[int, str]) -> list[tuple[int, str, str]]:
    # Sample: Hold version 1 with another digest. Raise SchemaMismatchError. Hold none. Return version 1.
    if set(held) - set(VERSIONS):
        raise SchemaMismatchError("The database has a newer schema version")
    result = []
    for version in VERSIONS:
        text = script(dialect, version)
        digest = hashlib.sha256(text.encode()).hexdigest()
        if version not in held:
            result.append((version, digest, text))
        elif held[version] != digest:
            raise SchemaMismatchError(f"Schema version {version} has a different digest")
    return result


def open_sqlite(path: str | Path, *, readonly: bool = False) -> sqlite3.Connection:
    # Sample: Open agencution.db read-only. Read one finding. An insert raises OperationalError.
    target = Path(path).resolve()
    db = sqlite3.connect(
        target.as_uri() + ("?mode=ro" if readonly else ""), uri=True, isolation_level=None, check_same_thread=False
    )
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout = 5000")
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA secure_delete = ON")
    if readonly:
        db.execute("PRAGMA query_only = ON")
    else:
        db.execute("PRAGMA journal_mode = WAL")
    return db


def apply_sqlite(db: sqlite3.Connection) -> list[int]:
    # Sample: Apply to an empty file. Return [1, 2]. Apply again. Return [].
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS schema_migration "
            "(version INTEGER PRIMARY KEY, digest TEXT NOT NULL)"
        )
        held = dict(db.execute("SELECT version, digest FROM schema_migration").fetchall())
        pending = _pending("sqlite", held)
        for version, digest, text in pending:
            for statement in _statements(text):
                db.execute(statement)
            db.execute("INSERT INTO schema_migration VALUES (?, ?)", (version, digest))
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    return [version for version, _, _ in pending]


def _statements(text: str) -> list[str]:
    # Sample: Split one table and one trigger with two inner semicolons. Return two statements.
    result, part = [], ""
    for line in text.splitlines(keepends=True):
        part += line
        if sqlite3.complete_statement(part):
            result.append(part)
            part = ""
    if part.strip():
        raise ValueError("The schema script has an incomplete statement")
    return result


def apply_postgres(db: Any) -> list[int]:
    # Sample: Apply with a psycopg owner connection. Return [1, 2]. Apply again. Return [].
    try:
        with db.cursor() as cursor:
            cursor.execute(f"SELECT pg_advisory_xact_lock({LOCK_ID})")
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS public.agencution_schema_migration "
                "(version INTEGER PRIMARY KEY, digest TEXT NOT NULL)"
            )
            cursor.execute("SELECT version, digest FROM public.agencution_schema_migration")
            held = {int(row[0]): str(row[1]) for row in cursor.fetchall()}
            pending = _pending("postgres", held)
            for version, digest, text in pending:
                cursor.execute(text)
                cursor.execute(
                    "INSERT INTO public.agencution_schema_migration VALUES (%s, %s)",
                    (version, digest),
                )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return [version for version, _, _ in pending]
