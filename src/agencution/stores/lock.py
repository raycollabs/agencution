from __future__ import annotations

import os
import sys
from pathlib import Path


class FolderLock:
    def __init__(self, path: Path) -> None:
        # Sample: Controller 1 holds the lock file. Controller 2 raises StoreConflictError.
        from agencution.stores.base import StoreConflictError

        self.handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(self.handle, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.handle)
            self.handle = -1
            raise StoreConflictError("Another controller uses this store") from None

    def release(self) -> None:
        # Sample: Release two times. No error.
        if self.handle >= 0:
            os.close(self.handle)
            self.handle = -1
