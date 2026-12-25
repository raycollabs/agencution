from __future__ import annotations

import hashlib
import threading

import pytest

from agencution.boxes import ActionDeniedError, Actor, BoxSpec, FolderArtifacts, StaleContinuationError
from agencution.records import DELETED, to_dict
from agencution.stores import FilesystemStore, StoreConflictError, copy_store, open_store
from agencution.stores import filesystem as filesystem_module

IMAGE = "python:3.13.7-slim-bookworm"
PRIYA = Actor("priya", frozenset({"operator", "restricted"}), person=True)
CODE = """
import json
open("/out/cv-Zanzibar.txt", "w").write("Zanzibar lives in Lima")
open("/out/rules.txt", "w").write("Same rules")
json.dump({"findings": [{"kind": "FACT", "title": "Zanzibar is an architect", "statement": "Zanzibar has 9 years",
  "data": {"name": "Zanzibar"}, "tags": ["Zanzibar"], "confidence": 0.9, "sensitivity": SENSITIVITY,
  "evidence": [{"file": "cv-Zanzibar.txt", "locator": {"text": "Zanzibar"}}, {"reference": "mail:Zanzibar"}],
  "links": [{"relation": "ABOUT", "ref": "person:Zanzibar"}]}],
  "continuation": {"done": ["Zanzibar"], "remaining": ["Zanzibar 2"], "next_action": "call Zanzibar",
    "open_questions": ["Zanzibar?"], "blockers": ["Zanzibar!"]}}, open("/out/manifest.json", "w"))
"""


def ask(c, tmp_path, goal="Profile of Zanzibar", code=CODE, sensitivity="INTERNAL", workflow=None):
    source = tmp_path / "in"
    source.mkdir(exist_ok=True)
    row = c.request(tenant="oil", kind="work", goal=goal, source=source, actor=Actor("agent-7"), workflow_id=workflow,
                    spec=BoxSpec(image=IMAGE, command=("python", "-c", code.replace("SENSITIVITY", repr(sensitivity)))))
    c.run(row)
    return c.get("oil", row.id)


def bytes_with(folder, word=b"Zanzibar"):
    return [p for p in folder.rglob("*") if p.is_file() and p.name not in ("store.lock",)
            and not p.name.endswith(".lock") and (word in p.name.encode() or word in p.read_bytes())]


class TestDelete:
    @pytest.mark.parametrize("kind", ["sqlite", "filesystem", "postgres"])
    def test_texts_and_files_are_gone(self, build, make, tmp_path, kind):
        # Sample: Box E-1 has the name Zanzibar in each text field and one file. Delete E-1. Find the name in no row and no file. Keep digests, events and the second box.
        c = build(make(kind))
        one, two = ask(c, tmp_path), ask(c, tmp_path, "Other box", CODE.replace("Zanzibar", "Quito"))
        assert one.state == two.state == "DESTROYED"
        f = c.store.one("finding", "oil", execution_id=one.id)
        files = c.store.rows("artifact", "oil", execution_id=one.id)
        events = c.store.rows("execution_event", "oil", execution_id=one.id)
        assert bytes_with(tmp_path / "artifacts")
        c.delete("oil", one.id, PRIYA, "The person asked for it")
        tables = ("execution", "execution_event", "submission", "artifact", "finding", "evidence", "finding_link", "continuation", "outbox")
        assert "Zanzibar" not in str([c.store.rows(t, "oil") for t in tables])
        assert bytes_with(tmp_path) == []
        now = c.store.one("finding", "oil", id=f.id)
        assert (now.digest, now.kind, now.status, now.title) == (f.digest, "FACT", "PROPOSED", DELETED)
        assert [a.digest for a in c.store.rows("artifact", "oil", execution_id=one.id)] == [a.digest for a in files]
        left = c.store.rows("execution_event", "oil", execution_id=one.id)
        assert left[:-1] == events and (left[-1].event_type, left[-1].actor, left[-1].note) == ("DELETED", "priya", "The person asked for it")
        assert c.store.search("oil", "Zanzibar architect deleted")[0].finding.execution_id == two.id
        assert len(c.store.search("oil", "Zanzibar architect deleted")) == 1
        assert [o.record_id for o in c.store.rows("outbox", "oil", topic="finding.deleted")] == [f.id]
        quito = next(a for a in c.store.rows("artifact", "oil", execution_id=two.id) if a.path.startswith("cv"))
        assert c.artifacts.get("oil", quito.digest) == b"Quito lives in Lima"

    def test_common_file_stays_until_last_box(self, build, tmp_path):
        # Sample: Boxes E-1 and E-2 have the same rules.txt. Delete E-1. The file stays. Delete E-2. The file is gone.
        c = build()
        one, two = ask(c, tmp_path), ask(c, tmp_path, "Second")
        digest = next(a.digest for a in c.store.rows("artifact", "oil", execution_id=one.id) if a.path == "rules.txt")
        c.delete("oil", one.id, PRIYA, "Old")
        assert c.artifacts.get("oil", digest) == b"Same rules"
        c.delete("oil", two.id, PRIYA, "Old")
        assert not [p for p in (tmp_path / "artifacts").rglob("*") if p.is_file()]

    def test_who_and_when(self, build, tmp_path):
        # Sample: An agent, a viewer, an operator without the role restricted, an empty reason, a waiting box and a second delete are refused.
        c = build()
        row = ask(c, tmp_path, sensitivity="RESTRICTED")
        operator = Actor("lee", frozenset({"operator"}), person=True)
        for actor in (Actor("agent-7", frozenset({"operator", "restricted"})), Actor("sam", person=True), operator):
            with pytest.raises(ActionDeniedError):
                c.delete("oil", row.id, actor, "Old")
        with pytest.raises(ValueError, match="reason"):
            c.delete("oil", row.id, PRIYA, " ")
        assert "Zanzibar" in c.get("oil", row.id).goal
        waits = c.request(tenant="oil", kind="release", goal="Wait", source=tmp_path / "in", actor=Actor("a"),
                          spec=BoxSpec(image=IMAGE, command=("true",)))
        with pytest.raises(StoreConflictError):
            c.delete("oil", waits.id, PRIYA, "Old")
        c.delete("oil", row.id, PRIYA, "Old")
        with pytest.raises(StoreConflictError):
            c.delete("oil", row.id, PRIYA, "Old")
        with pytest.raises(ValueError, match="reserved"):
            ask(c, tmp_path, DELETED)

    def test_failed_box(self, build, tmp_path):
        # Sample: Box E-1 fails and its log end has the name Zanzibar. Delete it. The log end is gone. No retry and no dead letter.
        c = build()
        row = ask(c, tmp_path, code="print('Zanzibar'); raise SystemExit(3)")
        assert row.state == "FAILED" and "Zanzibar" in str(c.store.rows("execution_event", "oil"))
        c.delete("oil", row.id, PRIYA, "Old")
        assert "Zanzibar" not in str(c.store.rows("execution_event", "oil")) and c.dead_letters("oil") == []
        with pytest.raises(StoreConflictError):
            c.retry("oil", row.id, tmp_path / "in", BoxSpec(image=IMAGE, command=("true",)))

    def test_deleted_plan_is_stale(self, build, tmp_path):
        # Sample: Box E-1 has the next action. Delete it. The next agent gets StaleContinuationError and not an empty plan.
        c = build()
        row = ask(c, tmp_path, workflow="W-1")
        assert c.continuation("oil", "W-1", 1, row.input_digest)["continuation"].next_action == "call Zanzibar"
        c.delete("oil", row.id, PRIYA, "Old")
        with pytest.raises(StaleContinuationError):
            c.continuation("oil", "W-1", 1, row.input_digest)

    def test_locked_file(self, build, tmp_path, monkeypatch):
        # Sample: Another program holds the file open. The texts are gone and the task waits. Recover deletes the file.
        c = build()
        row = ask(c, tmp_path)
        with monkeypatch.context() as patch:
            patch.setattr(c.artifacts, "remove", lambda *a: (_ for _ in ()).throw(PermissionError()))
            c.delete("oil", row.id, PRIYA, "Old")
        assert c.store.one("outbox", "oil", topic="files.delete").done_at is None and bytes_with(tmp_path / "artifacts")
        c.recover()
        assert c.store.one("outbox", "oil", topic="files.delete").done_at and bytes_with(tmp_path) == []

    def test_copy_of_deleted_box(self, build, make, tmp_path):
        # Sample: Delete E-1. Copy the store to files. Check equal rows and no name in the copy.
        c = build()
        row = ask(c, tmp_path)
        c.delete("oil", row.id, PRIYA, "Old")
        target = make("filesystem")
        copy_store(c.store, target)
        assert to_dict(target.one("finding", "oil")) == to_dict(c.store.one("finding", "oil"))
        assert target.search("oil", "deleted") == [] and bytes_with(tmp_path) == []


class TestSameFileAtOnce:
    def test_box_uses_file_during_removal(self, tmp_path):
        # Sample: The removal starts. Box 2 submits the same file before its end. Check that the file stays.
        store, answers = FolderArtifacts(tmp_path / "a"), [False, True, True]
        (tmp_path / "x").write_bytes(b"Same rules")
        digest = hashlib.sha256(b"Same rules").hexdigest()
        store.put("oil", tmp_path / "x", digest)
        store.remove("oil", digest, lambda: answers.pop(0))
        assert store.get("oil", digest) == b"Same rules"
        store.remove("oil", digest, lambda: False)
        assert not [p for p in (tmp_path / "a").rglob("*") if p.is_file()]

    def test_submit_and_delete_together(self, build, make, tmp_path):
        # Sample: Delete E-1 at the same time as E-2 submits the same rules.txt, 4 times. Check that E-2 can always read it.
        c = build(make("sqlite"))
        for n in range(4):
            one = ask(c, tmp_path, f"First {n}")
            worker = threading.Thread(target=c.delete, args=("oil", one.id, PRIYA, "Old"))
            real = c.artifacts.put

            def put(*args, worker=worker, real=real):
                real(*args)
                if worker.ident is None:
                    worker.start()

            c.artifacts.put = put
            two = ask(c, tmp_path, f"Second {n}")
            worker.join()
            c.artifacts.put = real
            for a in c.store.rows("artifact", "oil", execution_id=two.id):
                c.artifacts.get("oil", a.digest)
            c.delete("oil", two.id, PRIYA, "Old")


class TestRewrittenFiles:
    @pytest.mark.parametrize("step", ["before", "between", "after"])
    def test_stop_during_rewrite(self, build, tmp_path, monkeypatch, step):
        # Sample: Stop before the new folder, between the two renames, or before the old folder is removed. Open again. Check the deletion, all rows and one more write.
        store = FilesystemStore(tmp_path / "store")
        c = build(store)
        row = ask(c, tmp_path)
        real_replace, real_remove = filesystem_module.Path.replace, filesystem_module.shutil.rmtree

        class Stop(BaseException):
            pass

        def replace_(self, target):
            if step == "before" and self.name == "commits" or step == "between" and self.name == "commits.new":
                raise Stop
            return real_replace(self, target)

        def remove(path, *a, **k):
            if step == "after" and str(path).endswith("commits.old"):
                raise Stop
            return real_remove(path, *a, **k)

        with monkeypatch.context() as patch:
            patch.setattr(filesystem_module.Path, "replace", replace_)
            patch.setattr(filesystem_module.shutil, "rmtree", remove)
            with pytest.raises(Stop):
                c.delete("oil", row.id, PRIYA, "Old")
        store.close()
        again = open_store(f"filesystem:{tmp_path / 'store'}")
        assert again.one("execution", "oil", id=row.id).goal == DELETED
        assert len(list((tmp_path / "store/commits").iterdir())) == 1 and bytes_with(tmp_path / "store") == []
        assert not (tmp_path / "store/commits.old").exists() and not (tmp_path / "store/commits.new").exists()
        build(again).recover()
        again.close()
        last = open_store(f"filesystem:{tmp_path / 'store'}")
        assert last.one("outbox", "oil", topic="files.delete").done_at and bytes_with(tmp_path) == []
        last.close()

    def test_folder_in_use(self, build, tmp_path, monkeypatch):
        # Sample: Another program blocks the rename. The deletion is complete in the store. The next write removes the old files.
        store = FilesystemStore(tmp_path / "store")
        c = build(store)
        row = ask(c, tmp_path)
        real = filesystem_module.Path.replace

        def blocked(self, target):
            if self.name == "commits":
                raise PermissionError
            return real(self, target)

        with monkeypatch.context() as patch:
            patch.setattr(filesystem_module.Path, "replace", blocked)
            patch.setattr(filesystem_module.time, "sleep", lambda s: None)
            c.delete("oil", row.id, PRIYA, "Old")
        assert bytes_with(tmp_path / "store")
        ask(c, tmp_path, "Next", "import json; json.dump({}, open('/out/manifest.json', 'w'))")
        assert bytes_with(tmp_path / "store") == []
