from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Protocol

WHO = {
    "GIT_AUTHOR_NAME": "agencution", "GIT_AUTHOR_EMAIL": "agencution@localhost",
    "GIT_COMMITTER_NAME": "agencution", "GIT_COMMITTER_EMAIL": "agencution@localhost",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
}


class PullRequestPort(Protocol):
    def find(self, branch: str) -> str | None: ...

    def create(self, branch: str, base: str, title: str, body: str) -> str: ...


class GitError(RuntimeError):
    pass


class GitRepository:
    def __init__(self, path: str | Path, main: str = "main", remote: str | None = None) -> None:
        # Sample: Open a bare repository with branch main. With remote origin, read and push that remote.
        self.path, self.main, self.remote = Path(path).resolve(), main, remote

    def _git(self, *args: str, data: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
        done = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(self.path), *args],  # noqa: S607
            input=data, capture_output=True, timeout=60, check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **WHO, **(env or {})},
        )
        if done.returncode:
            raise GitError(done.stderr.decode(errors="replace").strip()[-300:] or args[0])
        return done.stdout

    def head(self, branch: str | None = None) -> str:
        # Sample: Read main. Return its commit ID.
        name = f"refs/heads/{branch or self.main}"
        if self.remote and branch is None:
            self._git("fetch", "--quiet", self.remote, f"+{name}:{name}")
        return self._git("rev-parse", "--verify", name).decode().strip()

    def export(self, commit: str, target: Path) -> None:
        # Sample: Export commit C-1 to a folder with no .git folder. A link in the tree raises GitError.
        target.mkdir(parents=True)
        items = []
        for line in self._git("ls-tree", "-r", "-z", commit).split(b"\0")[:-1]:
            info, _, raw = line.partition(b"\t")
            mode, kind, blob = info.split()
            name = os.fsdecode(raw)
            if kind != b"blob" or mode == b"120000":
                raise GitError("The commit has a link or a special file")
            if any(p in ("..", ".git") or set(p) & set('\\:') for p in name.split("/")):
                raise GitError("The commit has an unsafe path")
            items.append((name, mode, blob))
        data = self._git("cat-file", "--batch", data=b"".join(i[2] + b"\n" for i in items))
        place = 0
        for name, mode, _ in items:
            start = data.index(b"\n", place) + 1
            size = int(data[place:start].split()[2])
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with path.open("xb") as handle:
                    handle.write(data[start:start + size])
            except OSError as error:
                raise GitError("The commit has a path that this host cannot store") from error
            path.chmod(0o755 if mode == b"100755" else 0o644)
            place = start + size + 1

    def commit(self, base: str, change: Path, protected: tuple[str, ...], message: str) -> str:
        # Sample: Put change/refund.py on commit C-1. Repeat it. Return the same commit ID.
        with tempfile.TemporaryDirectory() as folder:
            env = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
            self._git("read-tree", base, env=env)
            lines, paths = [], []
            for path in sorted(p for p in change.rglob("*") if p.is_file()):
                name = path.relative_to(change).as_posix()
                if name == "deleted.txt":
                    for gone in path.read_text(encoding="utf-8").splitlines():
                        paths.append(gone)
                        lines.append(f"0 {'0' * 40}\t{gone}")
                    continue
                paths.append(name)
                blob = self._git("hash-object", "-w", "--stdin", data=path.read_bytes())
                lines.append(f"100644 {blob.decode().strip()}\t{name}")
            for name in paths:
                parts = PurePosixPath(name).parts
                if ".." in parts or any(name == p or name.startswith(p.rstrip("/") + "/") for p in protected):
                    raise GitError("The change touches a protected path: " + name)
            if not lines:
                raise GitError("The change is empty")
            text = "".join(line + "\0" for line in lines).encode()
            self._git("update-index", "-z", "--index-info", data=text, env=env)
            tree = self._git("write-tree", env=env).decode().strip()
        if tree == self._git("rev-parse", base + "^{tree}").decode().strip():
            raise GitError("The change has no effect")
        return self._git("commit-tree", tree, "-p", base, "-m", message).decode().strip()

    def merge(self, main: str, commit: str, message: str) -> str:
        # Sample: Merge C-2 with a newer main. Return a commit with two parents. A conflict raises GitError.
        tree = self._git("merge-tree", "--write-tree", main, commit).decode().splitlines()[0]
        return self._git("commit-tree", tree, "-p", main, "-p", commit, "-m", message).decode().strip()

    def set_branch(self, branch: str, commit: str) -> None:
        # Sample: Set agencution/pay-101 to C-2. With a remote, push the branch there.
        self._git("update-ref", f"refs/heads/{branch}", commit)
        if self.remote:
            self._git("push", "--quiet", self.remote, f"+{commit}:refs/heads/{branch}")

    def advance_main(self, commit: str, expected: str) -> bool:
        # Sample: Main moved from C-1 to C-9. Advance from C-1. Return False and keep C-9.
        try:
            if self.remote:
                name = f"refs/heads/{self.main}"
                self._git("push", "--quiet", f"--force-with-lease={name}:{expected}", self.remote, f"{commit}:{name}")
            else:
                self._git("update-ref", f"refs/heads/{self.main}", commit, expected)
        except GitError:
            if self.head() == expected:
                raise
            return False
        return True

    def contains(self, commit: str) -> bool:
        # Sample: Main holds C-2. Return True.
        common = self._git("merge-base", commit, self.head()).decode().strip()
        return common == commit
