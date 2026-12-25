from __future__ import annotations

import hashlib
import os
import secrets
import time
from collections.abc import Callable
from pathlib import Path


class FolderArtifacts:
    def __init__(self, root: str | Path) -> None:
        # Sample: Open the folder work/artifacts. Create it when it is absent.
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, tenant: str, digest: str) -> Path:
        # Sample: Tenant oil and digest ab12... give <oil folder>/ab/ab12.... A short digest raises ValueError.
        if len(digest) != 64 or set(digest) - set("0123456789abcdef"):
            raise ValueError("The artifact digest is invalid")
        owner = hashlib.sha256(tenant.encode()).hexdigest()[:24]
        return self.root / owner / digest[:2] / digest

    def put(self, tenant: str, source: Path, digest: str) -> None:
        # Sample: Store one.json two times. Keep one file. A changed file raises ValueError.
        target = self.path(tenant, digest)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("The artifact changed after its manifest")
        if self._holds(target, digest):
            return
        temporary = target.with_name(target.name + "." + secrets.token_hex(4) + ".tmp")
        try:
            with temporary.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            for last in (False,) * 9 + (True,):
                try:
                    temporary.replace(target)
                    return
                except PermissionError:
                    if self._holds(target, digest):
                        return
                    if last:
                        raise
                    time.sleep(0.05)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _holds(target: Path, digest: str) -> bool:
        # Sample: Box 2 replaces ab12... now. The read gets PermissionError. Return False.
        try:
            return hashlib.sha256(target.read_bytes()).hexdigest() == digest
        except (FileNotFoundError, PermissionError):
            return False

    def remove(self, tenant: str, digest: str, used: Callable[[], bool]) -> None:
        # Sample: No box uses ab12... now. Delete the file. Box 2 submits the same file during this. Put it back.
        target = self.path(tenant, digest)
        if target.exists() and not used():
            target.replace(target.with_name(f"{digest}.{secrets.token_hex(4)}.old"))
        for aside in target.parent.glob(digest + ".*.old"):
            if used() and not target.exists():
                aside.replace(target)
            else:
                aside.unlink(missing_ok=True)

    def get(self, tenant: str, digest: str) -> bytes:
        # Sample: Read a stored file. Return its bytes. A damaged file raises ValueError.
        data = self.path(tenant, digest).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("The stored artifact is damaged")
        return data
