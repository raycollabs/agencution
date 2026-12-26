from __future__ import annotations

import json
import os
import secrets
import subprocess
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agencution.records import (
    JSON_COLUMNS, Artifact, Continuation, Evidence, Execution, ExecutionEvent, Finding,
    FindingLink, OutboxItem, Submission, apply_postgres, apply_sqlite, columns, finding_digest,
    open_sqlite, table_of, to_dict,
)

from agencution.boxes import Controller, DockerRuntime, FolderArtifacts, Policy
from agencution.gateway import Gateway, ModelRoute
from agencution.stores import FilesystemStore, PostgresStore, SqliteStore

NOW = "2026-12-24T10:00:00Z"
IMAGE = "postgres:17-alpine"
RUNTIME = os.environ.get("AGENCUTION_TEST_RUNTIME")


def docker(*args, timeout=120):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


@pytest.fixture(scope="session")
def postgres_url():
    # Sample: Start one PostgreSQL 17 container on a memory disk. Remove it after the last test.
    if given := os.environ.get("AGENCUTION_TEST_POSTGRES_URL"):
        yield given
        return
    psycopg = pytest.importorskip("psycopg")
    required = os.environ.get("AGENCUTION_REQUIRE_POSTGRES") == "1"
    try:
        ready = docker("image", "inspect", IMAGE, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ready = False
    if not ready:
        (pytest.fail if required else pytest.skip)("PostgreSQL image is not available")
    name, password = "agencution-test-" + secrets.token_hex(4), secrets.token_hex(12)
    try:
        started = docker("run", "-d", "--name", name, "-e", "POSTGRES_PASSWORD=" + password,
                         "--tmpfs", "/var/lib/postgresql/data:rw,size=256m",
                         "-p", "127.0.0.1::5432", IMAGE)
        assert started.returncode == 0, started.stderr
        port = docker("port", name, "5432/tcp").stdout.strip().rsplit(":", 1)[-1]
        url = f"postgresql://postgres:{password}@127.0.0.1:{port}/"
        end = time.monotonic() + 60
        while True:
            try:
                psycopg.connect(url + "postgres", connect_timeout=3).close()
                break
            except psycopg.OperationalError:
                if time.monotonic() > end:
                    raise
                time.sleep(0.5)
        yield url
    finally:
        docker("rm", "-f", "-v", name)


class Db:
    def __init__(self, dialect, raw, url=None):
        self.dialect, self.raw, self.url = dialect, raw, url
        self.prefix = "agencution." if dialect == "postgres" else ""

    def run(self, sql, args=()):
        # Sample: Run "SELECT id FROM {}finding". Use agencution.finding in PostgreSQL. Write EMPTY for an empty JSON object.
        sql = sql.replace("{}", self.prefix).replace("EMPTY", "{}")
        if self.dialect == "postgres":
            sql = sql.replace("?", "%s")
        cursor = self.raw.execute(sql, args)
        return [tuple(row) for row in cursor.fetchall()] if cursor.description else []

    def add(self, *records):
        for record in records:
            table = table_of(record)
            row = [json.dumps(v) if k in JSON_COLUMNS else v for k, v in to_dict(record).items()]
            marks = ", ".join("?" for _ in row)
            names = ", ".join(columns(table))
            self.run(f"INSERT INTO {{}}{table} ({names}) VALUES ({marks})", row)


@pytest.fixture
def postgres_db(postgres_url):
    import psycopg

    name = "t_" + secrets.token_hex(6)
    admin = psycopg.connect(postgres_url + "postgres", autocommit=True)
    admin.execute(f"CREATE DATABASE {name}")
    raw = psycopg.connect(postgres_url + name)
    apply_postgres(raw)
    raw.autocommit = True
    try:
        yield Db("postgres", raw, postgres_url + name)
    finally:
        raw.close()
        admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        admin.close()


@pytest.fixture
def sqlite_db(tmp_path):
    raw = open_sqlite(tmp_path / "agencution.db")
    apply_sqlite(raw)
    yield Db("sqlite", raw, tmp_path / "agencution.db")
    raw.close()


@pytest.fixture(params=["sqlite", "postgres"])
def db(request):
    return request.getfixturevalue(request.param + "_db")


def finding(number=1, **changes):
    # Sample: Build DEFECT F-1 from box E-1: a retry posts order PAY-101 two times.
    base = Finding(
        tenant="oil", id=f"F-{number}", execution_id="E-1", submission_id="S-1", kind="DEFECT",
        title="Refund posts twice after a retry",
        statement="Order PAY-101 has two refund rows of 50 USD after one lost reply.",
        data={"order": "PAY-101", "rows": 2}, data_schema="delivery.defect/v1",
        tags=["refund", "retry"], confidence=0.9, digest="0" * 64, created_at=NOW)
    base = replace(base, **changes)
    return replace(base, digest=finding_digest(to_dict(base)))


def world(tenant="oil"):
    # Sample: Build box E-1 with submission S-1, log A-1, finding F-1 and its evidence at line 42.
    d = "a" * 64
    return [
        Execution(tenant=tenant, id="E-1", workflow_id="W-1", kind="delivery.triage",
                  goal="Reproduce PAY-101", spec_digest=d, input_digest=d, created_at=NOW),
        ExecutionEvent(tenant=tenant, execution_id="E-1", seq=1, event_type="REQUESTED",
                       state="REQUESTED", actor="controller", created_at=NOW),
        Submission(tenant=tenant, id="S-1", execution_id="E-1", manifest_digest=d,
                   finding_count=1, artifact_count=1, created_at=NOW),
        Artifact(tenant=tenant, id="A-1", execution_id="E-1", submission_id="S-1", digest=d,
                 path="logs/test.log", media_type="text/plain", size_bytes=120, created_at=NOW),
        finding(tenant=tenant),
        Evidence(tenant=tenant, id="V-1", finding_id="F-1", artifact_id="A-1",
                 locator={"line": 42}, created_at=NOW),
        FindingLink(tenant=tenant, id="L-1", finding_id="F-1", relation="ABOUT",
                    target_ref="jira:PAY-101", created_at=NOW),
        Continuation(tenant=tenant, id="C-1", workflow_id="W-1", execution_id="E-1",
                     plan_revision=1, input_digest=d, done=["triage"], remaining=["fix", "test"],
                     next_action="fix", open_questions=[], blockers=[], digest=d, created_at=NOW),
        OutboxItem(tenant=tenant, id="O-1", topic="index", record_type="finding",
                   record_id="F-1", created_at=NOW),
    ]


@pytest.fixture
def make(request, tmp_path):
    opened = []

    def build(kind):
        # Sample: Build an empty store of one kind for the test.
        if kind == "postgres":
            import psycopg

            url = request.getfixturevalue("postgres_url")
            name = "s_" + secrets.token_hex(6)
            with psycopg.connect(url + "postgres", autocommit=True) as admin:
                admin.execute(f"CREATE DATABASE {name}")
            store = PostgresStore(url + name, migrate=True)
        elif kind == "sqlite":
            store = SqliteStore(tmp_path / (secrets.token_hex(4) + ".db"))
        else:
            store = FilesystemStore(tmp_path / secrets.token_hex(4))
        opened.append(store)
        return store

    yield build
    for store in opened:
        store.close()


@pytest.fixture
def build(make, tmp_path):
    # Sample: Set AGENCUTION_TEST_RUNTIME to runsc. The boxes of the tests then run in gVisor.
    runtime = DockerRuntime("test-" + secrets.token_hex(4), container_runtime=RUNTIME)

    def new(store=None, **changes):
        # Sample: Build a controller that runs kind work without a person and accepts METRIC findings.
        policy = Policy(auto_run_kinds=frozenset({"work"}), auto_accept_kinds=frozenset({"METRIC"}),
                        **changes.pop("policy", {}))
        return Controller(store or make("sqlite"), FolderArtifacts(tmp_path / "artifacts"), runtime,
                          tmp_path / "staging", policy, **changes)

    yield new
    for name in runtime.names():
        runtime.destroy(name)


@pytest.fixture
def model():
    # Sample: Start a local model server. It keeps each request and answers with the next item of its script.
    state = SimpleNamespace(seen=[], keys=[], script=[], usage={
        "prompt_tokens": 1000, "prompt_cache_hit_tokens": 400, "completion_tokens": 100, "total_tokens": 1100})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.seen.append(body)
            state.keys.append(self.headers["Authorization"])
            step = state.script.pop(0) if state.script else "Hello"
            step = step(body) if callable(step) else step
            if step == "cut":
                return self.connection.close()
            code = step if isinstance(step, int) else 200
            message = {"role": "assistant", "content": step} if isinstance(step, str) else {
                "role": "assistant", "content": None, "tool_calls": [{"id": f"c{len(state.seen)}", "type": "function",
                "function": {"name": step[0], "arguments": json.dumps(step[1])}}]} if code == 200 else {}
            data = json.dumps({"choices": [{"message": message}], "usage": state.usage}).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{web.server_address[1]}"
    yield state
    web.shutdown()
    web.server_close()


@pytest.fixture
def gateway(model):
    opened = []

    def build(store, **limits):
        # Sample: Price 0.30, 0.006 and 1.20 USD for 1 million tokens. Permit 1 USD in 24 hours and 0.50 USD for one ticket.
        # Sample: The tests run in a container. Set AGENCUTION_TEST_ADDRESS to its address, so that boxes reach the gateway.
        route = ModelRoute(model.url, "flash", "sk-real-key", 0.30, 1.20, 0.006, {"thinking": {"type": "disabled"}})
        address = os.environ.get("AGENCUTION_TEST_ADDRESS")
        opened.append(Gateway(store, route, **{"day_usd": 1, "workflow_usd": 0.5, "bind": address, "address": address, **limits}))
        return opened[-1]

    yield build
    for item in opened:
        item.close()
