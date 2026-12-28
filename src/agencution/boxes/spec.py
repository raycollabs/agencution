from __future__ import annotations

import hashlib
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from agencution.contracts.digest import canonical_digest

IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@-]{0,200}")
HOST = re.compile(r"[a-z0-9.-]{1,253}:[0-9]{1,5}")


@dataclass(frozen=True)
class BoxSpec:
    image: str
    command: tuple[str, ...]
    seconds: int = 60
    cpus: float = 1.0
    memory_mb: int = 512
    pids: int = 64
    output_mb: int = 64
    allow_hosts: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    model_usd: float = 0
    session: bool = False
    work_mb: int = 0

    def __post_init__(self) -> None:
        # Sample: Set seconds 0, cpus infinity, host "*" or port 0. Raise ValueError.
        limits = (self.seconds, self.cpus, self.memory_mb, self.pids, self.output_mb)
        if not IMAGE.fullmatch(self.image) or bool(self.command) == self.session or not all(
            math.isfinite(limit) and limit > 0 for limit in limits
        ):
            raise ValueError("The box spec has an invalid image, command or limit")
        if not math.isfinite(self.work_mb) or self.work_mb < 0:
            raise ValueError("The size of the work folder is not valid")
        if not math.isfinite(self.model_usd) or self.model_usd < 0:
            raise ValueError("The model cost limit is not valid")
        if any(
            not HOST.fullmatch(host) or not 1 <= int(host.rsplit(":", 1)[1]) <= 65535
            for host in self.allow_hosts
        ):
            raise ValueError("An allowed host needs the form name:port")

    @property
    def digest(self) -> str:
        # Sample: A box of an older version has no model limit and no session. Return the same digest as before.
        held = asdict(self)
        for name in ("model_usd", "session", "work_mb"):
            if not held[name]:
                del held[name]
        return canonical_digest(held)


def folder_files(root: Path) -> dict[str, str]:
    # Sample: Read cv/one.txt. Return its path and SHA-256. A symbolic link raises ValueError.
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or getattr(path, "is_junction", bool)():
            raise ValueError("A box folder cannot contain a link")
        if path.is_file():
            with path.open("rb") as handle:
                checksum = hashlib.file_digest(handle, "sha256").hexdigest()
            result[path.relative_to(root).as_posix()] = checksum
    return result


def folder_digest(root: Path) -> str:
    # Sample: Change one letter in one.txt. Check another digest.
    return canonical_digest(folder_files(root))
