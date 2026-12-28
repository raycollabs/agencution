import json
import shutil
import threading
import time

import pytest

from agencution.boxes import Controller
from agencution.stores import FilesystemStore, PostgresStore, StoreConflictError
from test_faults import FINDING, SPEC, Fake, ask

GOOD = {"findings": [{**FINDING, "evidence": [{"reference": "r"}]}]}
BAD = {"findings": [{"kind": 1}]}


@pytest.fixture
def hosts(build, make, tmp_path):
    opened = []

    def new(document, lease=0.4, hold=86_400):
        # Sample: Two hosts have one PostgreSQL database, separate connections and separate staging folders.
        one = build(make("postgres"), lease_seconds=lease, policy={"hold_seconds": hold})
        one.runtime = Fake(document)
        opened.append(PostgresStore(one.store.url))
        two = Controller(opened[-1], one.artifacts, Fake(GOOD), tmp_path / "staging-2", one.policy, lease_seconds=lease)
        return one, two

    yield new
    for store in opened:
        store.close()


def count(c, table):
    return len(c.store.rows(table, "pay"))


def correct(c, row):
    # Sample: A person corrects the manifest of E-1 on its host.
    (c._folder("pay", row.id) / "out" / "manifest.json").write_text(json.dumps(GOOD))


class TestTwoHosts:
    def test_hold_stays_with_its_host(self, hosts, tmp_path):
        # Sample: Host 1 holds E-1. Its lease ends. Host 2 cleans. Check HOLD. Correct the manifest. Host 1 cleans. Check DESTROYED and one finding.
        one, two = hosts(BAD)
        row = ask(one, tmp_path)
        assert one.run_all() == {row.id: "HOLD"}
        time.sleep(0.5)
        assert two.recover() == {row.id: "HOLD"}
        correct(one, row)
        assert one.recover() == {row.id: "DESTROYED"} and count(one, "finding") == 1

    def test_hold_expires_on_another_host(self, hosts, tmp_path, monkeypatch):
        # Sample: The hold time is 0 s. Host 2 cleans. Check HOLD. Set the extra time of 600 s to 0. Clean again. Check LOST and HOLD_HOST_LOST.
        one, two = hosts(BAD, hold=0)
        row = ask(one, tmp_path)
        one.run_all()
        time.sleep(0.5)
        assert two.recover() == {row.id: "HOLD"}
        monkeypatch.setattr("agencution.boxes.controller.HOST_SECONDS", 0)
        assert two.recover() == {row.id: "LOST"}
        assert two.get("pay", row.id).reason_code == "HOLD_HOST_LOST"

    @pytest.mark.parametrize("slow", ["files", "transaction"])
    def test_slow_submission_is_not_lost(self, hosts, tmp_path, monkeypatch, slow):
        # Sample: The lease is 0.4 s. The files or the transaction need 1.5 s. Host 2 cleans all the time. Check DESTROYED and one finding.
        one, two = hosts(GOOD)
        row, done, seen = ask(one, tmp_path), threading.Event(), []
        target, name = (one.artifacts, "put") if slow == "files" else (one.store, "_apply")
        real = getattr(target, name)

        def late(*args):
            table = type(getattr(args[0], "record", None)).__name__
            if slow == "files" or table == "Finding":
                time.sleep(1.5)
            return real(*args)

        def clean():
            while not done.wait(0.05):
                seen.append(two.recover())

        monkeypatch.setattr(target, name, late)
        worker = threading.Thread(target=clean)
        worker.start()
        try:
            assert one.run_all() == {row.id: "DESTROYED"}
        finally:
            done.set()
            worker.join()
        assert seen and count(one, "finding") == 1 and count(one, "submission") == 1

    def test_renewed_lease_wins(self, hosts, tmp_path):
        # Sample: Host 2 reads the ended lease of E-1. Host 1 renews it. Host 2 writes LOST. Check a conflict and RUNNING.
        one, two = hosts(GOOD, lease=0.1)
        ask(one, tmp_path)
        row = one.claim()
        time.sleep(0.2)
        old = two.get("pay", row.id)
        one.lease_seconds = 30
        with one._leased(row):
            with pytest.raises(StoreConflictError):
                two._recover(old)
        assert two.get("pay", row.id).state == "RUNNING"

    def test_renewed_lease_stops_the_end_of_a_hold(self, hosts, tmp_path):
        # Sample: The hold time of E-1 ended. Read E-1. Renew its lease. Write FAILED with the old read. Check a conflict and HOLD.
        one, _ = hosts(BAD, hold=0)
        row = ask(one, tmp_path)
        one.run_all()
        old = one.get("pay", row.id)
        with one._leased(old), pytest.raises(StoreConflictError):
            one._recover(old)
        assert one.get("pay", row.id).state == "HOLD"
        time.sleep(0.5)
        assert one.recover() == {row.id: "FAILED"}

    def test_lost_during_the_file_copy(self, hosts, tmp_path, monkeypatch):
        # Sample: Host 1 copies the files of E-1 in SUBMITTING. Host 2 marks E-1 LOST and runs the retry. Host 1 submits. Check LOST and one finding.
        one, two = hosts(GOOD, lease=30)
        row, real = ask(one, tmp_path), one.artifacts.put

        def put(*args):
            monkeypatch.setattr(one.artifacts, "put", real)
            now = two.get("pay", row.id)
            assert now.state == "SUBMITTING" and two._recover(now) == "LOST"
            assert two.run(two.retry("pay", row.id, tmp_path / "in", SPEC)) == "DESTROYED"
            return real(*args)

        monkeypatch.setattr(one.artifacts, "put", put)
        assert one.run_all() == {row.id: "LOST"}
        assert (count(one, "finding"), count(one, "submission")) == (1, 1)

    def test_late_host_adds_no_finding(self, hosts, tmp_path):
        # Sample: Host 2 marks E-1 LOST and runs the retry. Host 1 then ends its command. Check LOST and one finding. Retry again. Check the same box.
        one, two = hosts(GOOD, lease=0.1)
        row = ask(one, tmp_path)
        held = one.claim()
        one._beat = lambda *_: None
        time.sleep(0.2)
        assert two.recover() == {row.id: "LOST"}
        again = two.retry("pay", row.id, tmp_path / "in", SPEC)
        assert two.run(again) == "DESTROYED"
        assert one.execute(held) == "LOST"
        assert two.retry("pay", row.id, tmp_path / "in", SPEC).id == again.id
        assert (count(one, "finding"), count(one, "submission")) == (1, 1)


class TestOneHost:
    def test_file_store_opens_after_lost(self, build, make, tmp_path):
        # Sample: Renew the lease of E-1 in a file store. It ends. Clean. Open the store again. Check LOST.
        c = build(make("filesystem"), lease_seconds=0.1)
        c.runtime = Fake(GOOD)
        ask(c, tmp_path)
        row = c.claim()
        with c._leased(row):
            time.sleep(0.2)
        c.mine.clear()
        time.sleep(0.2)
        assert c.recover() == {row.id: "LOST"}
        folder = c.store.commits.parent
        c.store.close()
        store = FilesystemStore(folder)
        assert store.one("execution", "pay", id=row.id).state == "LOST"
        store.close()

    @pytest.mark.parametrize("kind", ["sqlite", "filesystem"])
    def test_hold_without_output_is_lost_at_once(self, build, make, tmp_path, kind):
        # Sample: E-1 is on HOLD in a store for one host. Remove its output. Clean. Check LOST and CONTROLLER_LOST. Retry with good output. Check DESTROYED.
        c = build(make(kind), lease_seconds=0.1)
        c.runtime = Fake(BAD)
        row = ask(c, tmp_path)
        assert c.run_all() == {row.id: "HOLD"}
        shutil.rmtree(c._folder("pay", row.id))
        time.sleep(0.2)
        assert c.recover() == {row.id: "LOST"}
        assert c.get("pay", row.id).reason_code == "CONTROLLER_LOST"
        c.runtime = Fake(GOOD)
        assert c.run(c.retry("pay", row.id, tmp_path / "in", SPEC)) == "DESTROYED"

    @pytest.mark.parametrize("kind", ["sqlite", "filesystem"])
    def test_repeated_hold_can_try_again(self, build, make, tmp_path, kind):
        # Sample: The lease is 30 s. Clean a damaged manifest two times. Check HOLD. Correct it. Clean at once. Check DESTROYED.
        c = build(make(kind), lease_seconds=30)
        c.runtime = Fake(BAD)
        row = ask(c, tmp_path)
        assert c.run_all() == {row.id: "HOLD"}
        c._held_again(c.get("pay", row.id))
        assert c.recover() == {row.id: "HOLD"} and c.recover() == {row.id: "HOLD"}
        correct(c, row)
        assert c.recover() == {row.id: "DESTROYED"}
