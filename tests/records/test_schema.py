from __future__ import annotations

import secrets
import sqlite3
from dataclasses import replace

import pytest
from conftest import NOW, finding, world

from agencution.records import (
    TABLES, Evidence, FindingLink, Review, SchemaMismatchError, apply_postgres, apply_sqlite,
    columns, open_sqlite,
)


def refused(db, action):
    with pytest.raises(Exception) as caught:
        action()
    assert type(caught.value).__module__.split(".")[0] in ("sqlite3", "psycopg"), caught.value
    return str(caught.value)


def review(decision="ACCEPTED", **changes):
    base = Review(tenant="oil", id="R-1", finding_id="F-1", finding_digest=finding().digest,
                  decision=decision, reviewer="priya", reason="Reproduced", created_at=NOW)
    return replace(base, **changes)


class TestSchema:
    def test_columns_match_models(self, db):
        # Sample: Compare the 10 tables with the models. Check the same column names in both databases.
        for table in TABLES:
            if db.dialect == "sqlite":
                held = {r[1] for r in db.run(f"PRAGMA table_info({table})")}
            else:
                held = {r[0] for r in db.run(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'agencution' AND table_name = ?", (table,))} - {"search"}
            assert held == set(columns(table)), table

    def test_apply_twice(self, db):
        # Sample: Apply version 1 again. Check no new version and finding F-1 still present.
        db.add(*world())
        if db.dialect == "postgres":
            db.raw.autocommit = False
            assert apply_postgres(db.raw) == []
        else:
            assert apply_sqlite(db.raw) == []
        assert db.run("SELECT id FROM {}finding") == [("F-1",)]

    def test_changed_version_refused(self, db):
        # Sample: Change the stored digest of version 1. Check SchemaMismatchError.
        name = "public.agencution_schema_migration" if db.dialect == "postgres" else "schema_migration"
        db.run(f"UPDATE {name} SET digest = 'x'")
        if db.dialect == "postgres":
            db.raw.autocommit = False
        with pytest.raises(SchemaMismatchError):
            (apply_postgres if db.dialect == "postgres" else apply_sqlite)(db.raw)


class TestRules:
    def test_repeat_submission_refused(self, db):
        # Sample: Send manifest M-1 of box E-1 as S-1 and S-2. Check one submission.
        rows = world()
        db.add(*rows)
        refused(db, lambda: db.add(replace(rows[2], id="S-2")))
        assert db.run("SELECT count(*) FROM {}submission") == [(1,)]

    def test_content_is_fixed(self, db):
        # Sample: Change the title of F-1. Check a refusal and the old title.
        db.add(*world())
        message = refused(db, lambda: db.run("UPDATE {}finding SET title = 'No defect'"))
        assert "cannot change" in message
        assert db.run("SELECT title FROM {}finding") == [("Refund posts twice after a retry",)]

    def test_new_finding_is_proposed(self, db):
        # Sample: Insert F-2 as ACCEPTED. Check a refusal.
        db.add(*world())
        assert "PROPOSED" in refused(db, lambda: db.add(finding(2, status="ACCEPTED")))

    def test_status_needs_review(self, db):
        # Sample: Accept F-1 with no review. Check a refusal. Add review R-1. Check ACCEPTED.
        db.add(*world())
        accept = "UPDATE {}finding SET status = 'ACCEPTED' WHERE id = 'F-1'"
        assert "needs a review" in refused(db, lambda: db.run(accept))
        db.add(review())
        db.run(accept)
        assert db.run("SELECT status FROM {}finding") == [("ACCEPTED",)]

    def test_review_binds_digest(self, db):
        # Sample: Review F-1 with another digest. Check a refusal.
        db.add(*world())
        refused(db, lambda: db.add(review(finding_digest="b" * 64)))

    def test_no_cross_tenant_link(self, db):
        # Sample: Link oil finding F-1 to gas finding F-9. Check a refusal.
        db.add(*world("oil"), *world("gas"), finding(9, tenant="gas"))
        refused(db, lambda: db.add(FindingLink(
            tenant="oil", id="L-9", finding_id="F-1", relation="SUPPORTS",
            target_finding_id="F-9", created_at=NOW)))

    def test_evidence_has_one_source(self, db):
        # Sample: Add evidence with no artifact and no reference. Check a refusal.
        db.add(*world())
        refused(db, lambda: db.add(Evidence(
            tenant="oil", id="V-2", finding_id="F-1", locator={}, created_at=NOW)))

    def test_text_search(self, db):
        # Sample: Search "refunds" among F-1 and F-2. Check only F-1.
        db.add(*world(), finding(2, title="Gas price is missing", statement="No mark for March."))
        if db.dialect == "sqlite":
            hits = db.run("SELECT id FROM finding_search WHERE finding_search MATCH 'refunds'")
        else:
            hits = db.run("SELECT id FROM {}finding WHERE search @@ websearch_to_tsquery('english', 'refunds')")
        assert hits == [("F-1",)]


@pytest.fixture
def login(postgres_db):
    import psycopg

    opened, names = [], []

    def make(role, tenant):
        # Sample: Make a login with role agencution_reader and tenant oil.
        name, password = "u_" + secrets.token_hex(5), secrets.token_hex(8)
        postgres_db.run(f"CREATE ROLE {name} LOGIN PASSWORD '{password}' IN ROLE {role}")
        postgres_db.run("INSERT INTO agencution.tenant_access VALUES (?, ?)", (name, tenant))
        target = postgres_db.url.split("@")[1]
        raw = psycopg.connect(f"postgresql://{name}:{password}@{target}", autocommit=True)
        opened.append(raw)
        names.append(name)
        return type(postgres_db)("postgres", raw)

    yield make
    for raw in opened:
        raw.close()
    for name in names:
        postgres_db.run(f"DROP ROLE {name}")


class TestSharedAccessPostgres:
    def test_reader_sees_own_tenant(self, postgres_db, login):
        # Sample: Log in as the oil reader. Check oil rows only, in all tables. A client setting changes nothing.
        postgres_db.add(*world("oil"), *world("gas"))
        reader = login("agencution_reader", "oil")
        reader.run("SET agencution.tenant = 'gas'")
        for table in set(TABLES) - {"review"}:
            assert set(reader.run(f"SELECT tenant FROM {{}}{table}")) == {("oil",)}, table

    def test_reader_cannot_write(self, postgres_db, login):
        # Sample: Insert, update and delete as the reader. Check three refusals.
        postgres_db.add(*world())
        reader = login("agencution_reader", "oil")
        for action in (lambda: reader.add(finding(2)),
                       lambda: reader.run("UPDATE {}finding SET status = 'ACCEPTED'"),
                       lambda: reader.run("DELETE FROM {}finding"),
                       lambda: reader.run("SELECT * FROM {}tenant_access")):
            assert "permission denied" in refused(reader, action)

    def test_other_module_joins(self, postgres_db, login):
        # Sample: Tunrai holds alignment ALIGNED for F-1 in its schema. Join it to the shared finding.
        postgres_db.add(*world())
        reader = login("agencution_reader", "oil")
        name = reader.run("SELECT current_user")[0][0]
        postgres_db.run(f"CREATE SCHEMA tunrai AUTHORIZATION {name}")
        reader.run("CREATE TABLE tunrai.alignment (finding_id TEXT, verdict TEXT)")
        reader.run("INSERT INTO tunrai.alignment VALUES ('F-1', 'ALIGNED')")
        assert reader.run("SELECT f.title, a.verdict FROM {}finding f JOIN tunrai.alignment a "
                          "ON a.finding_id = f.id") == [("Refund posts twice after a retry", "ALIGNED")]
        postgres_db.run("DROP SCHEMA tunrai CASCADE")

    def test_writer_cannot_accept(self, postgres_db, login):
        # Sample: Write the world as the submit API. Then review, accept and delete. Check three refusals.
        writer = login("agencution_writer", "oil")
        writer.add(*world())
        for action in (lambda: writer.add(review()),
                       lambda: writer.run("UPDATE {}finding SET status = 'ACCEPTED'"),
                       lambda: writer.run("DELETE FROM {}finding")):
            assert "permission denied" in refused(writer, action)

    def test_writer_other_tenant_refused(self, postgres_db, login):
        # Sample: Write gas rows as the oil writer. Check a row security refusal.
        writer = login("agencution_writer", "oil")
        assert "row-level security" in refused(writer, lambda: writer.add(*world("gas")))

    def test_reviewer_accepts(self, postgres_db, login):
        # Sample: Add review R-1 as the reviewer. Accept F-1. Check ACCEPTED.
        postgres_db.add(*world())
        reviewer = login("agencution_reviewer", "oil")
        reviewer.add(review())
        reviewer.run("UPDATE {}finding SET status = 'ACCEPTED'")
        assert reviewer.run("SELECT status FROM {}finding") == [("ACCEPTED",)]


class TestSharedAccessSqlite:
    def test_attach_read_only(self, sqlite_db, tmp_path):
        # Sample: Attach the file as agencution from the Tunrai database. Read F-1. Check that a write fails.
        sqlite_db.add(*world())
        other = sqlite3.connect((tmp_path / "tunrai.db").as_uri(), uri=True)
        other.execute("ATTACH DATABASE ? AS agencution", (sqlite_db.url.as_uri() + "?mode=ro",))
        assert other.execute("SELECT id FROM agencution.finding").fetchall() == [("F-1",)]
        with pytest.raises(sqlite3.OperationalError):
            other.execute("DELETE FROM agencution.finding")
        other.close()

    def test_open_read_only(self, sqlite_db):
        # Sample: Open the file read-only. Read F-1. Check that a write fails.
        sqlite_db.add(*world())
        reader = open_sqlite(sqlite_db.url, readonly=True)
        assert reader.execute("SELECT id FROM finding").fetchone()[0] == "F-1"
        with pytest.raises(sqlite3.OperationalError):
            reader.execute("DELETE FROM finding")
        reader.close()
