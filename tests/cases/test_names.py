from __future__ import annotations

import os
import subprocess

import pytest

from agencution.delivery import GitRepository
from agencution.delivery.git import ChangeRefusedError, GitError


def git(path, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-C", str(path), *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    # Sample: Build a repository with .github/ci.yml, tests/unit/a.py and app.py.
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "core.autocrlf", "false")
    for name in (".github/ci.yml", "tests/unit/a.py", "app.py"):
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text("safe")
    git(path, "add", ".")
    git(path, "commit", "-qm", "Start")
    return GitRepository(path)


def change(tmp_path, name, data=b"evil"):
    path = tmp_path / "change" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return tmp_path / "change"


class TestNames:
    @pytest.mark.parametrize("name", ["GITHUB~1/ci.yml", ".git\u200chub/ci.yml", ".git/config", "a/GIT~1"])
    def test_other_name_of_one_folder(self, repo, tmp_path, name):
        # Sample: Windows opens .github for the short name GITHUB~1. Check a refusal.
        with pytest.raises(ChangeRefusedError):
            repo.commit(repo.head(), change(tmp_path, name), (".github",), "Fix")

    @pytest.mark.skipif(os.name == "nt", reason="Windows cannot store these names")
    @pytest.mark.parametrize("name", [".github./ci.yml", ".github /ci.yml", ".github\\ci.yml", "a:b"])
    def test_windows_name(self, repo, tmp_path, name):
        # Sample: Windows opens .github for the name ".github.". Check a refusal on Linux too.
        with pytest.raises(ChangeRefusedError):
            repo.commit(repo.head(), change(tmp_path, name), (".github",), "Fix")

    def test_damaged_deletion_list(self, repo, tmp_path):
        # Sample: deleted.txt has bytes that are not UTF-8. Check a refusal.
        with pytest.raises(ChangeRefusedError):
            repo.commit(repo.head(), change(tmp_path, "deleted.txt", b"app\xff.py\n"), (), "Fix")

    @pytest.mark.parametrize("entry", ["", "/", "./tests", "tests//unit", "../x", "/tests", "**/a/b", "a\\b"])
    def test_wrong_protected_entry(self, repo, tmp_path, entry):
        # Sample: Protect "/". Check ValueError. The flow does not hide this error as a bad fix.
        with pytest.raises(ValueError):
            repo.commit(repo.head(), change(tmp_path, "app.py"), (entry,), "Fix")

    @pytest.mark.parametrize("name", [".gitattributes", "src/.GitAttributes"])
    def test_file_name_in_each_folder(self, repo, tmp_path, name):
        # Sample: Protect **/.gitattributes. A fix adds src/.GitAttributes. Check a refusal.
        with pytest.raises(ChangeRefusedError):
            repo.commit(repo.head(), change(tmp_path, name), ("**/.gitattributes",), "Fix")

    def test_replaced_commit(self, repo, tmp_path):
        # Sample: A replace reference hides a change of .github/ci.yml. Check that changed still shows it.
        base = repo.head()
        bad = repo.commit(base, change(tmp_path, ".github/ci.yml"), (), "Bad")
        git(repo.path, "replace", bad, base)
        assert repo.changed(base, bad) == {".github/ci.yml"}

    def test_store_fault_is_not_a_bad_fix(self, repo, tmp_path):
        # Sample: The base commit is absent. Check GitError and not ChangeRefusedError.
        with pytest.raises(GitError) as error:
            repo.commit("0" * 40, change(tmp_path, "app.py"), (), "Fix")
        assert not isinstance(error.value, ChangeRefusedError)
