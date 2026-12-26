from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

WHO = {
    "GIT_AUTHOR_NAME": "agencution", "GIT_AUTHOR_EMAIL": "agencution@localhost",
    "GIT_COMMITTER_NAME": "agencution", "GIT_COMMITTER_EMAIL": "agencution@localhost",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
}
REDIRECTS = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
})
DELETED = "deleted.txt"
SHORT_NAME = re.compile(r"[^.]{1,6}~[0-9]+(\.[^.]{0,3})?")


@dataclass(frozen=True)
class Pull:
    # Sample: Priya uses "Squash and merge" for C-2. Read state merged, head C-2 and merged S-1.
    url: str
    state: str = "open"
    head: str = ""
    base: str = ""
    merged: str | None = None


class PullRequestPort(Protocol):
    def find(self, branch: str) -> Pull | None: ...

    def create(self, branch: str, base: str, title: str, body: str) -> str: ...

    def check(self, commit: str, state: str, text: str) -> None: ...


class GitError(RuntimeError):
    pass


def _fold(name: str) -> str:
    # Sample: Read .GitHub/CI.yml. Return .github/ci.yml.
    return unicodedata.normalize("NFC", name).casefold()


def unsafe(name: str) -> bool:
    # Sample: Read GITHUB~1/ci.yml, ".github./x" or a name with a hidden character. Return True.
    return not name.isprintable() or any(
        part in ("", ".", "..") or part != part.rstrip(". ") or set(part) & set('\\:')
        or _fold(part) == ".git" or SHORT_NAME.fullmatch(part) for part in name.split("/")
    )


def _guards(protected: tuple[str, ...]) -> list[str]:
    # Sample: Read .github/ and **/.gitattributes. Return .github and **/.gitattributes. Read "/". Raise ValueError.
    found = []
    for entry in protected:
        name = entry.removesuffix("/")
        last = name.removeprefix("**/")
        if unsafe(last) or (last != name and "/" in last):
            raise ValueError(f"The protected path is not valid: {entry!r}")
        found.append(_fold(name))
    return found


def _guarded(name: str, guards: list[str]) -> bool:
    # Sample: Protect .github and **/.gitattributes. Return True for .GitHub/ci.yml and src/.gitattributes.
    text = _fold(name)
    return any(
        text.rpartition("/")[2] == guard[3:] if guard.startswith("**/")
        else (text + "/").startswith(guard + "/") for guard in guards
    )


class ChangeRefusedError(GitError):
    pass


class GitRepository:
    def __init__(self, path: str | Path, main: str = "main", remote: str | None = None) -> None:
        # Sample: Open a bare repository with branch main. With remote origin, read and push that remote.
        self.path, self.main, self.remote = Path(path).resolve(), main, remote
        self.lock = threading.Lock()

    def _git(self, *args: str, data: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
        held = {k: v for k, v in os.environ.items() if k not in REDIRECTS}
        done = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(self.path), *args],  # noqa: S607
            input=data, capture_output=True, timeout=60, check=False,
            env={**held, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1", **WHO, **(env or {})},
        )
        if done.returncode:
            raise GitError(done.stderr.decode(errors="replace").strip()[-300:] or args[0])
        return done.stdout

    def head(self, branch: str | None = None) -> str:
        # Sample: Read main. Return its commit ID.
        name = f"refs/heads/{branch or self.main}"
        if self.remote and branch is None:
            with self.lock:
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
            if any(p == ".." or p.casefold() == ".git" or set(p) & set('\\:') for p in name.split("/")):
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

    def changed(self, old: str, new: str) -> set[str]:
        # Sample: C-2 changes refund.py and deletes old.py. Return both names.
        raw = self._git("diff-tree", "-r", "-z", "--no-renames", "--name-only", old, new)
        return {os.fsdecode(name) for name in raw.split(b"\0") if name}

    def holds(self, commit: str, name: str) -> bool:
        # Sample: Commit C-1 has refund.py. Return True. It has no tests/test_gh_7.py. Return False.
        return bool(self._git("ls-tree", "--full-tree", commit, "--", ":(literal)" + name))

    def base(self, one: str, two: str) -> str:
        return self._git("merge-base", one, two).decode().strip()

    @staticmethod
    def _deleted(path: Path) -> list[str]:
        # Sample: Read "old.py" and an empty line. Return old.py. A NUL byte or ../x raises GitError.
        try:
            names = [n for n in path.read_text(encoding="utf-8").splitlines() if n]
        except UnicodeDecodeError:
            raise ChangeRefusedError("The list of deleted files is not UTF-8") from None
        for name in names:
            if not name.isprintable() or {"", ".", ".."} & set(name.split("/")):
                raise ChangeRefusedError("The list of deleted files has an unsafe path")
        return names

    def commit(
        self, base: str, change: Path, protected: tuple[str, ...], message: str, free: tuple[str, ...] = (),
    ) -> str:
        # Sample: Put change/refund.py on commit C-1. Repeat it. Return the same commit ID. A script keeps mode 755.
        # Sample: The folder tests is protected and the new triage test tests/test_gh_7.py is free. Accept that file only.
        guards = _guards(protected)
        scripts = {
            os.fsdecode(line.partition(b"\t")[2])
            for line in self._git("ls-tree", "-r", "-z", base).split(b"\0")
            if line.startswith(b"100755 ")
        }
        with tempfile.TemporaryDirectory() as folder:
            env = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
            self._git("read-tree", base, env=env)
            lines = []
            for path in sorted(p for p in change.rglob("*") if p.is_file()):
                name = path.relative_to(change).as_posix()
                if name == DELETED:
                    lines += [f"0 {'0' * 40}\t{gone}" for gone in self._deleted(path)]
                    continue
                if unsafe(name):
                    raise ChangeRefusedError("The change has an unsafe path")
                blob = self._git("hash-object", "-w", "--stdin", data=path.read_bytes())
                mode = "100755" if name in scripts else "100644"
                lines.append(f"{mode} {blob.decode().strip()}\t{name}")
            if not lines:
                raise ChangeRefusedError("The change is empty")
            text = "".join(line + "\0" for line in lines).encode()
            self._git("update-index", "-z", "--index-info", data=text, env=env)
            tree = self._git("write-tree", env=env).decode().strip()
        if tree == self._git("rev-parse", base + "^{tree}").decode().strip():
            raise ChangeRefusedError("The change has no effect")
        for name in sorted(self.changed(base, tree)):
            if name not in free and _guarded(name, guards):
                raise ChangeRefusedError("The change touches a protected path: " + name)
        return self._git("commit-tree", tree, "-p", base, "-m", message).decode().strip()

    def merge(self, main: str, commit: str, message: str) -> str:
        # Sample: Merge C-2 with a newer main. Return a commit with two parents. A conflict raises GitError.
        tree = self._git("merge-tree", "--write-tree", main, commit).decode().splitlines()[0]
        return self._git("commit-tree", tree, "-p", main, "-p", commit, "-m", message).decode().strip()

    def same(self, one: str, two: str) -> bool:
        # Sample: Main did not change after C-1. The merge M-1 has the same files as C-2. Return True.
        return self._git("rev-parse", one + "^{tree}") == self._git("rev-parse", two + "^{tree}")

    def made(self, merged: str, commit: str, message: str) -> bool:
        # Sample: Agencution made M-1 from C-1 and C-2. Return True. Priya made M-2 on GitHub. Return False.
        try:
            first = self._git("rev-parse", "--verify", merged + "^1").decode().strip()
            return self.merge(first, commit, message) == merged
        except GitError:
            return False

    def _tip(self, name: str) -> str:
        # Sample: The branch is absent. Return an empty text.
        if self.remote:
            return self._git("ls-remote", self.remote, name).decode().partition("\t")[0]
        return self._git("for-each-ref", "--format=%(objectname)", name).decode().strip()

    def set_branch(self, branch: str, commit: str) -> bool:
        # Sample: Set agencution/pay-101 to C-2. A person added C-3 there. Return False and keep C-3.
        name = f"refs/heads/{branch}"
        tip = self._tip(name)
        if not tip:
            try:
                if self.remote:
                    self._git("push", "--quiet", f"--force-with-lease={name}:", self.remote, f"{commit}:{name}")
                else:
                    self._git("update-ref", name, commit, "0" * 40)
            except GitError:
                if not (tip := self._tip(name)):
                    raise
        if tip not in ("", commit):
            return False
        if self.remote:
            self._git("update-ref", name, commit)
        return True

    def kept(self, branch: str) -> str | None:
        # Sample: GitHub deleted the branch after the merge. Return its last known commit.
        try:
            return self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").decode().strip()
        except GitError:
            return None

    def follow(self, branch: str, commit: str) -> str | None:
        # Sample: Priya uses "Update branch" on GitHub. The branch is M-1 of C-2 and main. Return M-1.
        # Sample: Priya adds her own commit C-3. Return None.
        name = f"refs/heads/{branch}"
        tip = self._tip(name)
        if tip in ("", commit):
            return commit if self.set_branch(branch, commit) else None
        if self.remote:
            with self.lock:
                self._git("fetch", "--quiet", self.remote, f"+{name}:refs/agencution/{branch}")
        if not self._updated(tip, commit):
            return None
        if self.remote:
            self._git("update-ref", name, tip)
        return tip

    def _updated(self, tip: str, commit: str) -> bool:
        # Sample: M-2 joins M-1 and main, and M-1 joins C-2 and main. No file differs from an automatic merge. Return True.
        main = self.head()
        for _ in range(50):
            if tip == commit:
                return True
            parents = self._git("rev-list", "--parents", "-n", "1", tip).decode().split()[1:]
            if len(parents) != 2 or self.base(parents[1], main) != parents[1]:
                return False
            try:
                tree = self._git("merge-tree", "--write-tree", *parents).decode().splitlines()[0]
            except GitError:
                return False
            if tree != self._git("rev-parse", tip + "^{tree}").decode().strip():
                return False
            tip = parents[0]
        return False

    def lines(self, old: str, new: str) -> int:
        # Sample: The change adds 5 lines and removes 2. Return 7. A binary file counts as 1.
        rows = self._git("diff", "--numstat", "--no-renames", old, new).decode(errors="replace").splitlines()
        counts = [row.split("\t")[:2] for row in rows]
        return sum(int(n) if n.isdigit() else 0 for pair in counts for n in pair) + sum(c == ["-", "-"] for c in counts)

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
        # Sample: Main holds C-2. Return True. A force push removed S-1 and no copy exists. Return False.
        main = self.head()
        try:
            return self.base(commit, main) == commit
        except GitError:
            return False

    def landed(self, commit: str) -> str | None:
        # Sample: Main gets C-9, then M-1 with C-2, then C-10. Look for C-2. Return M-1.
        # Sample: Main moves forward to C-2 with no merge commit. Return C-2. Main does not hold C-3. Return None.
        main = self.head()
        if self.base(commit, main) != commit:
            return None
        names = self._git("rev-list", "--first-parent", f"{commit}..{main}").decode().split()
        low, high = 0, len(names)
        while low < high:
            middle = (low + high) // 2
            if self.base(commit, names[middle]) == commit:
                low = middle + 1
            else:
                high = middle
        if not low:
            return commit
        first = self._git("rev-parse", names[low - 1] + "^1").decode().strip()
        return commit if first == commit else names[low - 1]
