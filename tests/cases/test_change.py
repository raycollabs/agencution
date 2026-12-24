from __future__ import annotations

import hashlib
import subprocess

import pytest

from agencution.delivery import GitRepository
from agencution.delivery.git import GitError

ZERO = "0 " + "0" * 40 + "\t"
SHA = hashlib.sha1(b"blob 4\0evil").hexdigest()  # noqa: S324
PROTECTED = (".github", "tests/unit")


def git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    # Sample: Build a repository with a protected workflow, a protected test, a script with mode 755 and app.py.
    path = tmp_path / "repo"
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "core.autocrlf", "false", cwd=path)
    for name in (".github/ci.yml", "tests/unit/test_a.py", "run.sh", "app.py", "old.py"):
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text("safe")
    git("add", ".", cwd=path)
    git("update-index", "--chmod=+x", "run.sh", cwd=path)
    git("commit", "-qm", "Start", cwd=path)
    return GitRepository(path)


def change(tmp_path, files):
    folder = tmp_path / "change"
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(text.encode())
    return folder


class TestProtectedPaths:
    @pytest.mark.parametrize("files", [
        {"deleted.txt": f"old.py\0{ZERO}.github/ci.yml\n"},
        {"x.txt": "evil", "deleted.txt": f"old.py\0" f"100644 {SHA}\t.github/ci.yml\n"},
        {"tests": "a file"},
        {".GITHUB/ci.yml": "evil"},
        {".github/new.yml": "evil"},
        {"deleted.txt": ".github/ci.yml\n"},
        {"app.py": "2", "deleted.txt": "./.github/ci.yml\n"},
        {"app.py": "2", "deleted.txt": "../x\n"},
    ], ids=["nul-delete", "nul-replace", "parent-file", "letter-case", "new-file", "delete", "dot", "parent"])
    def test_attack_is_refused(self, repo, tmp_path, files):
        # Sample: The deletion list has a NUL byte and then .github/ci.yml. Check GitError.
        with pytest.raises(GitError):
            repo.commit(repo.head(), change(tmp_path, files), PROTECTED, "Fix")

    def test_good_change(self, repo, tmp_path):
        # Sample: Change run.sh, add new.py and delete old.py. Check that run.sh keeps mode 755 and the protected files stay.
        folder = change(tmp_path, {"run.sh": "echo 2", "new.py": "1", "deleted.txt": "old.py\r\n\r\n"})
        commit = repo.commit(repo.head(), folder, PROTECTED, "Fix")
        lines = git("ls-tree", "-r", commit, cwd=repo.path).splitlines()
        modes = {line.split("\t")[1]: line.split()[0] for line in lines}
        assert modes == {".github/ci.yml": "100644", "tests/unit/test_a.py": "100644",
                         "run.sh": "100755", "app.py": "100644", "new.py": "100644"}


class TestBranch:
    @pytest.mark.parametrize("remote", [False, True])
    def test_commit_of_a_person_stays(self, repo, tmp_path, remote):
        # Sample: Agencution sets branch p to C-2. A person adds C-3. Set C-2 again. Return False and keep C-3.
        other = repo
        if remote:
            bare = tmp_path / "bare.git"
            git("clone", "-q", "--bare", str(repo.path), str(bare), cwd=tmp_path)
            git("clone", "-q", "--bare", str(bare), str(tmp_path / "local.git"), cwd=tmp_path)
            repo, other = GitRepository(tmp_path / "local.git", remote="origin"), GitRepository(bare)
        mine = repo.commit(repo.head(), change(tmp_path, {"app.py": "2"}), (), "Mine")
        assert repo.set_branch("p", mine) and repo.set_branch("p", mine)
        assert git("rev-parse", "refs/heads/p", cwd=other.path).strip() == mine
        theirs = other.commit(mine, change(tmp_path, {"app.py": "3"}), (), "Theirs")
        git("update-ref", "refs/heads/p", theirs, cwd=other.path)
        assert repo.set_branch("p", mine) is False
        assert git("rev-parse", "refs/heads/p", cwd=other.path).strip() == theirs

    def test_other_git_folder(self, repo, tmp_path, monkeypatch):
        # Sample: GIT_DIR points to another repository. Check that the head of this repository is read.
        head = repo.head()
        monkeypatch.setenv("GIT_DIR", str(tmp_path / "absent"))
        assert repo.head() == head
