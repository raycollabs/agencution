from __future__ import annotations

from agencution.stores.base import (
    Capabilities,
    CapabilityError,
    Hit,
    Insert,
    SqlStore,
    StoreConflictError,
    StoreUnavailableError,
    Update,
    utc_now,
)
from agencution.stores.copy import copy_store
from agencution.stores.filesystem import FilesystemStore
from agencution.stores.postgres import PostgresStore
from agencution.stores.sqlite import SqliteStore


def open_store(url: str, *, migrate: bool = False, readonly: bool = False) -> SqlStore:
    # Sample: Open sqlite:work/agencution.db. Return SqliteStore. Open mysql:x. Raise ValueError.
    if url.startswith(("postgresql://", "postgres://")):
        return PostgresStore(url, migrate=migrate)
    kind, _, path = url.partition(":")
    if kind == "sqlite" and path:
        return SqliteStore(path, readonly=readonly)
    if kind == "filesystem" and path:
        return FilesystemStore(path, readonly=readonly)
    raise ValueError("Use sqlite:PATH, filesystem:PATH or postgresql://URL")


__all__ = [
    "Capabilities",
    "CapabilityError",
    "FilesystemStore",
    "Hit",
    "Insert",
    "PostgresStore",
    "SqlStore",
    "SqliteStore",
    "StoreConflictError",
    "StoreUnavailableError",
    "Update",
    "copy_store",
    "open_store",
    "utc_now",
]
