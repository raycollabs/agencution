from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from dataclasses import replace

import pytest
from conftest import finding, world

from agencution.records import TABLES, FindingLink, Review
from agencution.stores import (
    CapabilityError, FilesystemStore, Insert, SqliteStore, StoreConflictError,
    StoreUnavailableError, Update, copy_store,
)
from agencution.stores import open_store
from agencution.stores import filesystem as filesystem_module

AT = "2026-12-24T10:00:00.000000Z"
KINDS = ("filesystem", "sqlite", "postgres")


@pytest.fixture(params=KINDS)
def store(request, make):
    return make(request.param)


def rows(tenant="oil"):
    return [replace(r, created_at=AT) for r in world(tenant)]


def accept(store, number=1, tenant="oil", decision="ACCEPTED"):
    held = store.one("finding", tenant, id=f"F-{number}")
    store.review(Review(tenant=tenant, id=f"R-{number}-{decision}", finding_id=held.id,
                        finding_digest=held.digest, decision=decision, reviewer="priya",
                        reason="Reproduced", created_at=AT))


class TestStoreContract:
    def test_same_result(self, store):
        # Sample: Write the 9 rows of box E-1. Read them. Check equal rows in each store.
        wanted = rows()
        store.write(*map(Insert, wanted))
        assert [r for table in TABLES for r in store.rows(table, "oil")] == wanted

    def test_one_transaction(self, store):
        # Sample: Write 5 findings with a bad third one. Check no finding.
        store.write(*map(Insert, rows()[:4]))
        batch = [finding(n) for n in range(1, 6)]
        batch[2] = replace(batch[2], kind="GUESS")
        with pytest.raises(StoreConflictError):
            store.write(*map(Insert, batch))
        assert store.rows("finding", "oil") == []

    def test_compare_and_set(self, store):
        # Sample: Two callers move E-1 from REQUESTED to RUNNING. The second one gets a conflict.
        store.write(Insert(rows()[0]))
        move = Update("execution", ("oil", "E-1"), {"state": "RUNNING"}, {"state": "REQUESTED"})
        store.write(move)
        with pytest.raises(StoreConflictError):
            store.write(move)

    def test_correction_keeps_history(self, store):
        # Sample: F-2 supersedes F-1. Search returns F-2. The history holds both.
        store.write(*map(Insert, rows()))
        store.write(Insert(finding(2, statement="The refund posts three times.")),
                    Insert(FindingLink(tenant="oil", id="L-2", finding_id="F-2", created_at=AT,
                                       relation="SUPERSEDES", target_finding_id="F-1")))
        accept(store, 1, decision="SUPERSEDED")
        assert [h.finding.id for h in store.search("oil", "refund")] == ["F-2"]
        assert len(store.rows("finding", "oil")) == 2

    def test_permission_before_rank(self, store):
        # Sample: The best match belongs to gas and another is RESTRICTED. The oil search returns F-1 only.
        store.write(*map(Insert, rows("oil")), *map(Insert, rows("gas")))
        store.write(Insert(finding(5, tenant="gas", title="refund refund refund")),
                    Insert(finding(6, title="refund secret", sensitivity="RESTRICTED")))
        assert [h.finding.id for h in store.search("oil", 'refund" OR (')] == ["F-1"]
        assert {h.finding.tenant for h in store.search("oil", "refund")} == {"oil"}

    def test_missing_capability(self, make):
        # Sample: Ask for two controllers on SQLite and on files. Check a refusal. PostgreSQL permits it.
        for kind in ("sqlite", "filesystem"):
            with pytest.raises(CapabilityError):
                make(kind).require("multi_controller")
        make("postgres").require("multi_controller")


class TestFilesystem:
    def test_reopen_and_partial_file(self, make):
        # Sample: Write E-1. Add a temporary file of a stopped commit. Open again. Check E-1 only.
        store = make("filesystem")
        store.write(*map(Insert, rows()))
        store.close()
        (store.commits / "00000002.tmp").write_text('{"sequence": 2, "oper')
        again = FilesystemStore(store.root)
        assert again.rows("finding", "oil") == [rows()[4]]
        again.close()

    def test_failed_rename(self, make, monkeypatch):
        # Sample: The disk refuses the rename. Check no row in memory and none after a new open.
        store = make("filesystem")
        monkeypatch.setattr(filesystem_module.Path, "replace",
                            lambda *_: (_ for _ in ()).throw(OSError("full")))
        with pytest.raises(StoreUnavailableError):
            store.write(Insert(rows()[0]))
        monkeypatch.undo()
        assert store.rows("execution", "oil") == []
        store.write(Insert(rows()[0]))
        store.close()
        again = FilesystemStore(store.root)
        assert len(again.rows("execution", "oil")) == 1
        again.close()

    def test_changed_file_detected(self, make):
        # Sample: Change the goal in commit 1 by hand. The next open names the damaged file.
        store = make("filesystem")
        store.write(Insert(rows()[0]))
        store.close()
        path = store.commits / "00000001.json"
        document = json.loads(path.read_text())
        document["operations"][0]["row"]["goal"] = "Other"
        path.write_text(json.dumps(document))
        with pytest.raises(StoreUnavailableError, match="00000001"):
            FilesystemStore(store.root)

    @pytest.mark.parametrize("kind", ["sqlite", "filesystem"])
    def test_second_controller_refused(self, make, kind):
        # Sample: Controller 2 opens the same store in another process. Check a clear refusal.
        store = make(kind)
        path = store.path if kind == "sqlite" else store.root
        code = f"from agencution.stores import open_store; open_store({kind + ':' + str(path)!r})"
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert done.returncode != 0 and "Another controller" in done.stderr


class TestStopDuringCommit:
    @pytest.mark.parametrize("kind", ["sqlite", "filesystem"])
    @pytest.mark.parametrize("step", range(1, 12, 2))
    def test_all_or_nothing(self, tmp_path, kind, step):
        # Sample: Stop the process at write step 5 of a submission. Open again. Check all rows or none.
        url = f"{kind}:{tmp_path / 'store'}"
        code = textwrap.dedent(f"""
            import os, sys
            sys.path.insert(0, {str(tmp_path.parent)!r})
            from agencution.records import Execution, Submission
            from agencution.stores import Insert, open_store
            store = open_store({url!r})
            left = [{step}]
            real, commit = store._execute, store._commit
            def hit():
                left[0] -= 1
                if not left[0]:
                    os._exit(9)
            def execute(*a):
                hit(); return real(*a)
            def finish(ops):
                hit(); commit(ops); hit()
            store._execute, store._commit = execute, finish
            d = "a" * 64
            ops = [Insert(Execution(tenant="oil", id=f"E-{{n}}", workflow_id="W", kind="k", goal="g",
                   spec_digest=d, input_digest=d, created_at={AT!r})) for n in range(9)]
            store.write(*ops)
            os._exit(9)
        """)
        assert subprocess.run([sys.executable, "-c", code]).returncode == 9
        from agencution.stores import open_store

        store = open_store(url)
        assert len(store.rows("execution", "oil")) == (9 if step == 11 else 0)
        store.close()


class TestSqlite:
    def test_reader_sees_whole_commits(self, make):
        # Sample: Read during an open write. Check 0 rows. Commit. Check 1 row.
        store = make("sqlite")
        reader = SqliteStore(store.path, readonly=True)
        store._begin()
        store._apply(Insert(rows()[0]))
        assert reader.rows("execution", "oil") == []
        store._commit(())
        assert len(reader.rows("execution", "oil")) == 1
        reader.close()


class TestPostgres:
    def test_reconnect(self, make):
        # Sample: The server ends the connection. One call fails. The next call reads E-1.
        import psycopg

        store = make("postgres")
        store.write(Insert(rows()[0]))
        with psycopg.connect(store.url, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (store.db.info.backend_pid,))
        with pytest.raises(StoreUnavailableError):
            store.rows("execution", "oil")
        assert len(store.rows("execution", "oil")) == 1

    def test_time_limits(self, make):
        # Sample: Read the limits of the connection. Check 60 s for one command and 30 s for a held row.
        store = make("postgres")
        assert [store._execute(f"SHOW {n}_timeout").fetchone()[0] for n in ("statement", "lock")] == ["1min", "30s"]


class TestStoreCopy:
    def test_three_stores(self, make):
        # Sample: Copy files to SQLite to PostgreSQL. Check equal rows, links and status.
        stores = [make(kind) for kind in KINDS]
        child = replace(rows()[0], id="E-0", parent_id="E-1")
        stores[0].write(*map(Insert, rows()), Insert(child))
        accept(stores[0])
        for left, right in zip(stores, stores[1:]):
            copy_store(left, right)
        for table in TABLES:
            assert stores[0].rows(table, "oil") == stores[2].rows(table, "oil"), table

    def test_interrupted_copy(self, make):
        # Sample: Stop the copy after 500 of 1,000 findings. Copy again. Check 1,000 findings.
        source, target = make("sqlite"), make("postgres")
        source.write(*map(Insert, rows()), *[Insert(finding(n)) for n in range(2, 1001)])
        real, calls = target.write, []

        def stop(*operations):
            calls.append(1)
            if len(calls) == 8:
                raise KeyboardInterrupt
            real(*operations)

        target.write = stop
        with pytest.raises(KeyboardInterrupt):
            copy_store(source, target)
        partial = len(target.rows("finding", "oil", limit=2000))
        assert 0 < partial < 1000
        target.write = real
        copy_store(source, target)
        assert len(target.rows("finding", "oil", limit=2000)) == 1000


class TestReadOnly:
    @pytest.mark.parametrize("kind", ["sqlite", "filesystem"])
    def test_read_during_control(self, tmp_path, kind):
        # Sample: Controller 1 holds the store. Open it for reading. Find F-1. A write is refused. A store with no data gives a clear error.
        url = f"{kind}:{tmp_path / 'store'}"
        with pytest.raises(StoreUnavailableError, match="no data"):
            open_store(url, readonly=True)
        owner = open_store(url)
        owner.write(*[Insert(r) for r in world()])
        reader = open_store(url, readonly=True)
        assert [h.finding.id for h in reader.search("oil", "refund")] == ["F-1"]
        with pytest.raises(StoreUnavailableError):
            reader.write(Update("execution", ("oil", "E-1"), {"state": "APPROVED"}, {}))
        owner.write(Update("execution", ("oil", "E-1"), {"state": "APPROVED"}, {}))
        reader.close()
        owner.close()
        again = open_store(url, readonly=True)
        assert again.one("execution", "oil", id="E-1").state == "APPROVED"
        again.close()

    def test_lease_adds_no_file(self, tmp_path):
        # Sample: Renew the lease of E-1 50 times. Check no new file. Change its state. Open again. Check the state.
        store = open_store(f"filesystem:{tmp_path / 'store'}")
        store.write(*[Insert(r) for r in world()])
        count = len(list((tmp_path / "store/commits").iterdir()))
        for n in range(50):
            store.write(Update("execution", ("oil", "E-1"), {"lease_until": f"2026-12-24T10:00:{n:02d}Z"}, {"generation": 0}))
        assert len(list((tmp_path / "store/commits").iterdir())) == count
        assert store.one("execution", "oil", id="E-1").lease_until.startswith("2026-12-24T10:00:49")
        store.write(Update("execution", ("oil", "E-1"), {"state": "FAILED"}, {"generation": 0}))
        store.close()
        store = open_store(f"filesystem:{tmp_path / 'store'}")
        assert store.one("execution", "oil", id="E-1").state == "FAILED"
        store.close()
