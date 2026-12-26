from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
import threading
import tomllib
from dataclasses import asdict
from pathlib import Path
from typing import IO, Any

from agencution.boxes import (
    Actor,
    BoxSpec,
    Controller,
    DockerRuntime,
    FolderArtifacts,
    Policy,
    RuntimeUnavailableError,
)
from agencution.dashboard import Dashboard, User
from agencution.delivery import Deliveries, github_flow
from agencution.gateway import Gateway, ModelRoute
from agencution.stores import (
    SqlStore,
    StoreConflictError,
    StoreUnavailableError,
    copy_store,
    open_store,
)

IMAGE = "python:3.13.7-slim-bookworm"


def store_url(config: Path, data: dict[str, Any]) -> str:
    # Sample: Read sqlite:work/a.db in /home/me/agencution.toml. Return sqlite:/home/me/work/a.db.
    kind, _, place = str(data["store"]).partition(":")
    local = kind in ("sqlite", "filesystem")
    return f"{kind}:{config.resolve().parent / place}" if local else str(data["store"])


def users_path(config: Path, data: dict[str, Any]) -> Path:
    return config.resolve().parent / str(data.get("users_file", "work/users.json"))


def read_users(path: Path) -> list[dict[str, Any]]:
    # Sample: The file is absent. Return an empty list.
    return list(json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else []


def add_user(config: Path, name: str, roles: list[str]) -> str:
    # Sample: Add priya two times. Keep one user. Return a new token. Store its SHA-256 only.
    with config.open("rb") as handle:
        path = users_path(config, tomllib.load(handle))
    token = secrets.token_urlsafe(32)
    row = {"id": name, "token_sha256": hashlib.sha256(token.encode()).hexdigest(), "roles": roles}
    users = [u for u in read_users(path) if u["id"] != name]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([*users, row], indent=1), encoding="utf-8")
    path.chmod(0o600)
    return token


def secret(data: dict[str, Any], name: str) -> str:
    # Sample: Read key_env MODEL_KEY. Return its value. The variable is absent. Raise ValueError with its name only.
    place = str(data[name])
    if not (value := os.environ.get(place, "").strip()):
        raise ValueError(f"The environment variable {place} is absent")
    if not value.isascii() or not value.isprintable() or " " in value:
        raise ValueError(f"The environment variable {place} has a space, a line break or a special character")
    return value


def open_gateway(store: SqlStore, data: dict[str, Any]) -> Gateway:
    # Sample: Read name, url, prices and limits of [model]. The word day_usd is absent. Raise KeyError.
    known = {"url", "name", "key_env", "input_usd", "output_usd", "cached_usd", "day_usd", "ticket_usd",
             "options", "max_output", "max_calls", "bind", "address", "port"}
    if unknown := set(data) - known:
        raise ValueError("The [model] settings have an unknown name: " + ", ".join(sorted(unknown)))
    route = ModelRoute(
        url=str(data["url"]), name=str(data["name"]), key=secret(data, "key_env"),
        input_usd=float(data["input_usd"]), output_usd=float(data["output_usd"]),
        cached_usd=float(data["cached_usd"]) if "cached_usd" in data else None,
        options=dict(data.get("options", {})), max_output=int(data.get("max_output", 8192)),
    )
    return Gateway(
        store, route, day_usd=float(data["day_usd"]), workflow_usd=float(data["ticket_usd"]),
        max_calls=int(data.get("max_calls", 200)), bind=data.get("bind"), address=data.get("address"),
        port=int(data.get("port", 0)),
    )


class App:
    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        # Sample: Read agencution.toml with store sqlite:work/a.db and template report. Open one controller.
        with path.open("rb") as handle:
            data = tomllib.load(handle)
        self.root = path.resolve().parent
        self.tenant = str(data["tenant"])
        self.inputs = (self.root / data.get("inputs", "inputs")).resolve()
        self.specs = {
            name: BoxSpec(**{**item, "command": tuple(item["command"]),
                             "allow_hosts": tuple(item.get("allow_hosts", ()))})
            for name, item in data.get("templates", {}).items()
        }
        rules = data.get("policy", {})
        runtime = data.get("runtime", {})
        staging = (self.root / data.get("staging", "work/staging")).resolve()
        project = "agencution-" + hashlib.sha256(str(staging).encode()).hexdigest()[:12]
        store = open_store(store_url(path, data), readonly=readonly)
        self.deliveries: Deliveries | None = None
        try:
            gateway = open_gateway(store, data["model"]) if "model" in data and not readonly else None
        except BaseException:
            store.close()
            raise
        self.controller = Controller(
            store,
            FolderArtifacts(self.root / data.get("artifacts", "work/artifacts")),
            DockerRuntime(
                runtime.get("namespace", project),
                proxy_image=runtime.get("proxy_image", IMAGE if gateway else None),
                private_hosts=tuple(runtime.get("private_hosts", ())),
                container_runtime=runtime.get("container_runtime"),
            ),
            staging,
            Policy(
                auto_run_kinds=frozenset(rules.get("auto_run", ())),
                auto_accept_kinds=frozenset(rules.get("auto_accept", ())),
                max_seconds=rules.get("max_seconds", 3600),
            ),
            gateway=gateway,
        )
        self.delivery: dict[str, Any] | None = data.get("delivery")
        self.max_active = int(data.get("max_active", 2))
        self.users = [
            User(u["id"], u["token_sha256"], frozenset(u.get("tenants", [self.tenant])),
                 frozenset(u.get("roles", ())))
            for u in [*data.get("users", ()), *read_users(users_path(path, data))]
        ]

    def close(self) -> None:
        # Sample: Close the gateway first, then the store.
        if self.controller.gateway:
            self.controller.gateway.close()
        self.controller.store.close()

    def deliver(self, stop: threading.Event) -> threading.Thread | None:
        # Sample: The configuration has [delivery]. Start one thread for its tickets. Without it, return None.
        if self.delivery is None:
            return None
        data = self.delivery
        if self.controller.gateway is None:
            raise ValueError("[delivery] needs the [model] settings")
        if "METRIC" in self.controller.policy.auto_accept_kinds:
            raise ValueError("With [delivery], auto_accept cannot have METRIC. A person must accept each merge")
        flow = github_flow(
            self.controller, self.tenant, data, (self.root / data.get("repository", "work/repo.git")).resolve(),
            secret({"token_env": "GITHUB_TOKEN", **data}, "token_env"),
        )
        self.deliveries = Deliveries(flow, flow.tickets.names, float(data.get("poll_seconds", 30)))  # type: ignore[attr-defined]
        thread = threading.Thread(
            target=self.deliveries.work, args=(stop, lambda text: print(text, file=sys.stderr, flush=True)))
        thread.start()
        return thread

    def request(self, template: str, source: str, goal: str, key: str | None, actor: str) -> dict[str, Any]:
        # Sample: Request template report with input march. The input ../x raises ValueError.
        folder = (self.inputs / source).resolve()
        if folder == self.inputs or not folder.is_relative_to(self.inputs) or not folder.is_dir():
            raise ValueError("The input folder is not permitted")
        if template not in self.specs:
            raise ValueError("The template is unknown")
        if key and key.startswith("delivery:"):
            raise ValueError("A key that starts with delivery: is reserved")
        row = self.controller.request(
            tenant=self.tenant, kind=template, goal=goal, spec=self.specs[template],
            source=folder, actor=Actor(actor), request_key=key,
        )
        return self.status(row.id)

    def status(self, execution_id: str) -> dict[str, Any]:
        # Sample: Read E-1. Return its state, reason and finding IDs.
        row = self.controller.get(self.tenant, execution_id)
        found = self.controller.store.rows("finding", self.tenant, execution_id=row.id)
        return {"id": row.id, "state": row.state, "reason": row.reason_code,
                "findings": [f.id for f in found]}

    def search(self, text: str, limit: int = 10) -> list[dict[str, Any]]:
        # Sample: Search "refund". Return findings with score and sources.
        store, found = self.controller.store, []
        for hit in store.search(self.tenant, text, limit=limit):
            sources = []
            for item in store.rows("evidence", self.tenant, finding_id=hit.finding.id):
                held = store.one("artifact", self.tenant, id=item.artifact_id) if item.artifact_id else None
                sources.append({**asdict(item), "file": held.path if held else None})
            found.append({"score": hit.score, "finding": asdict(hit.finding), "evidence": sources})
        return found

    def work(self, stop: threading.Event) -> None:
        # Sample: Recover old boxes. Then run approved boxes until the stop signal.
        while not stop.is_set():
            try:
                self.controller.recover()
                self.controller.run_all(self.max_active, stop, recover_seconds=30)
            except Exception as error:
                print("Worker error: " + type(error).__name__, file=sys.stderr)
            stop.wait(1)


TEXT = {"type": "string", "minLength": 1, "maxLength": 1000}
TOOLS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "request_box": ("Request a box from an approved template.",
                    {"template": TEXT, "input": TEXT, "goal": TEXT, "request_key": TEXT},
                    ["template", "input", "goal", "request_key"]),
    "box_status": ("Read the state and finding IDs of a box.", {"id": TEXT}, ["id"]),
    "search_findings": ("Search findings with their sources.", {"text": TEXT}, ["text"]),
}


def handle(app: App, message: dict[str, Any]) -> dict[str, Any] | None:
    # Sample: Call tool approve. Return an error, because no tool can approve.
    if "id" not in message:
        return None
    method, params = message.get("method"), message.get("params") or {}
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    if not isinstance(params, dict):
        return {**reply, "error": {"code": -32602, "message": "Invalid params"}}
    if method == "initialize":
        return {**reply, "result": {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}}, "serverInfo": {"name": "agencution", "version": "0.2.0"}}}
    if method == "ping":
        return {**reply, "result": {}}
    if method == "tools/list":
        return {**reply, "result": {"tools": [
            {"name": name, "description": text, "inputSchema": {
                "type": "object", "properties": fields, "required": need, "additionalProperties": False}}
            for name, (text, fields, need) in TOOLS.items()]}}
    if method != "tools/call":
        return {**reply, "error": {"code": -32601, "message": "Unknown method"}}
    name, args = params.get("name"), params.get("arguments") or {}
    try:
        if name not in TOOLS or set(args) != set(TOOLS[name][2]) or not all(
            isinstance(v, str) and 0 < len(v) <= 1000 for v in args.values()
        ):
            raise ValueError("Unknown tool or wrong arguments")
        result: Any
        if name == "request_box":
            result = app.request(args["template"], args["input"], args["goal"], args["request_key"], "mcp-agent")
        elif name == "box_status":
            result = app.status(args["id"])
        else:
            result = app.search(args["text"])
        body = {"content": [{"type": "text", "text": json.dumps(result)}], "isError": False}
    except Exception as error:
        text = str(error) if isinstance(error, ValueError) else type(error).__name__
        body = {"content": [{"type": "text", "text": text}], "isError": True}
    return {**reply, "result": body}


def serve_mcp(app: App, source: IO[str], target: IO[str]) -> None:
    # Sample: Read one JSON line for each message. A damaged line gives error -32700.
    for line in source:
        try:
            message = json.loads(line)
            reply = handle(app, message) if isinstance(message, dict) else None
        except (json.JSONDecodeError, RecursionError):
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}}
        if reply is not None:
            target.write(json.dumps(reply) + "\n")
            target.flush()


def main(argv: list[str] | None = None) -> int:
    # Sample: Run a template that is absent. Print one line with the reason. Return 2.
    try:
        return command(argv)
    except StoreUnavailableError as error:
        text = str(error)
        if text in ("UndefinedTable", "InvalidSchemaName"):
            text = 'The database has no tables. Run "agencution setup" one time with an owner login'
        else:
            text = "The store is not available: " + text
    except StoreConflictError as error:
        text = str(error)
        if text == "Another controller uses this store":
            text += '. Stop "agencution serve" first, or use PostgreSQL'
    except RuntimeUnavailableError as error:
        text = "Docker is not available: " + str(error)
    except KeyError as error:
        text = f"A value is absent in the configuration: {error.args[0]}"
    except (ValueError, TypeError, OSError) as error:
        text = str(error)
    print("agencution: " + text, file=sys.stderr)
    return 2


def command(argv: list[str] | None = None) -> int:
    # Sample: Run "agencution run report march --goal Check". Print state DESTROYED and the finding IDs.
    parser = argparse.ArgumentParser(prog="agencution")
    parser.add_argument("--config", type=Path, default=Path("agencution.toml"))
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("template")
    run.add_argument("input")
    run.add_argument("--goal", required=True)
    run.add_argument("--key")
    find = commands.add_parser("search")
    find.add_argument("text")
    user = commands.add_parser("user", help="Add a dashboard user and print the token one time")
    user.add_argument("name")
    user.add_argument("--role", action="append", choices=["operator", "restricted", "viewer"])
    commands.add_parser("setup", help="Create the tables of the store. PostgreSQL needs this one time")
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8470)
    serve.add_argument("--mcp", action="store_true")
    copy = commands.add_parser("copy")
    copy.add_argument("source")
    copy.add_argument("target")
    args = parser.parse_args(argv)
    if args.command == "copy":
        left, right = open_store(args.source), open_store(args.target, migrate=True)
        try:
            print(json.dumps(copy_store(left, right)))
        finally:
            left.close()
            right.close()
        return 0
    if args.command == "user":
        print(add_user(args.config, args.name, args.role or ["operator"]))
        return 0
    if args.command == "setup":
        with args.config.open("rb") as handle:
            open_store(store_url(args.config, tomllib.load(handle)), migrate=True).close()
        print("The store is ready")
        return 0
    app = App(args.config, readonly=args.command == "search")
    try:
        if args.command == "search":
            print(json.dumps(app.search(args.text), indent=1))
            return 0
        if args.command == "run":
            app.controller.recover()
            held = app.request(args.template, args.input, args.goal, args.key, "cli")
            app.controller.run(app.controller.get(app.tenant, held["id"]))
            result = app.status(held["id"])
            print(json.dumps(result, indent=1))
            return 0 if result["state"] in ("DESTROYED", "REQUESTED") else 1
        stop = threading.Event()
        delivery = app.deliver(stop)
        worker = threading.Thread(target=app.work, args=(stop,))
        try:
            board = Dashboard(app.controller, app.users, port=args.port)
        except BaseException:
            stop.set()
            if delivery:
                delivery.join()
            raise
        if app.deliveries:
            board.stages, board.flows = {app.tenant: app.deliveries.stages}, {app.tenant: app.deliveries}
        worker.start()
        board.start()
        print("Dashboard: " + board.url, file=sys.stderr, flush=True)
        try:
            if args.mcp:
                serve_mcp(app, sys.stdin, sys.stdout)
            else:
                threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            worker.join()
            if delivery:
                delivery.join()
            board.close()
        return 0
    finally:
        app.close()


if __name__ == "__main__":
    sys.exit(main())
