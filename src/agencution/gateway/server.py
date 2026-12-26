from __future__ import annotations

import hashlib
import http.client
import json
import math
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from agencution.records import Execution, ExecutionEvent
from agencution.stores import (
    Insert,
    SqlStore,
    StoreConflictError,
    StoreUnavailableError,
    Update,
    utc_now,
)

BODY_LIMIT = 2_000_000
REPLY_LIMIT = 20_000_000
TEMPLATE_TOKENS = 2_000
BODY_SECONDS = 30.0
MAX_OPEN = 8
FIXED = frozenset({"model", "messages", "tools", "tool_choice", "max_tokens", "max_completion_tokens", "n", "stream"})
FIELDS = frozenset({
    "messages", "tools", "tool_choice", "temperature", "top_p", "max_tokens", "stop", "response_format",
    "model", "stream", "n",
})
ROLES = frozenset({"system", "user", "assistant", "tool"})


class RefusedError(Exception):
    def __init__(self, code: int, text: str) -> None:
        super().__init__(text)
        self.code = code


@dataclass(frozen=True)
class ModelRoute:
    url: str
    name: str
    key: str = field(repr=False)
    input_usd: float
    output_usd: float
    cached_usd: float | None = None
    options: dict[str, Any] = field(default_factory=dict)
    max_output: int = 8192
    seconds: float = 300

    def __post_init__(self) -> None:
        # Sample: Permit https://api.example and http://127.0.0.1:9000. Refuse http://api.example, no key and price NaN.
        parts = urllib.parse.urlsplit(self.url)
        local = parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost")
        if parts.scheme != "https" and not local:
            raise ValueError("The model server needs https")
        if not self.key.strip() or not self.key.isascii() or not self.key.isprintable():
            raise ValueError("The model key is absent or not valid")
        if bad := FIXED & set(self.options):
            raise ValueError("The model options cannot set: " + ", ".join(sorted(bad)))
        prices = (self.input_usd, self.output_usd, self.cached_usd if self.cached_usd is not None else 0)
        if not all(math.isfinite(p) and p >= 0 for p in prices) or not (self.input_usd and self.output_usd):
            raise ValueError("The model needs a price for input and output")

    def micros(self, fresh: int, cached: int, output: int) -> int:
        # Sample: Price 0.30 for input and 1.20 for output. Pass 1000, 0 and 100 tokens. Return 420 millionths of 1 USD.
        old = self.input_usd if self.cached_usd is None else self.cached_usd
        return math.ceil(round(fresh * self.input_usd + cached * old + output * self.output_usd, 6))


@dataclass
class Access:
    token: str = field(repr=False)
    row: Execution
    limit: int
    lock: threading.Lock = field(default_factory=threading.Lock)
    closed: bool = False
    calls: int = 0
    active: int = 0
    open: int = 0
    env: dict[str, str] = field(default_factory=dict, repr=False)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, *_: Any) -> None:
        # Sample: A box closes its connection 1000 times. Write nothing to the log of the controller.
        return


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any) -> None:
        # Sample: The model server sends 302 to another host. Raise an error. Send no key there.
        return None


def _micros(usd: float) -> int:
    if not math.isfinite(usd) or usd <= 0:
        raise ValueError("A cost limit must be larger than 0")
    return int(usd * 1_000_000)


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("A token count is not valid")
    return value


def bridge(docker: str = "docker") -> tuple[str, str]:
    # Sample: Docker Desktop runs. Return 127.0.0.1 and host.docker.internal. Linux returns 172.17.0.1 two times.
    def ask(*args: str) -> str:
        with suppress(OSError, subprocess.TimeoutExpired):
            done = subprocess.run([docker, *args], capture_output=True, text=True, timeout=60, check=False)
            return done.stdout.strip()
        return ""

    if sys.platform == "linux" and "Docker Desktop" not in ask("info", "--format", "{{.OperatingSystem}}"):
        address = ask("network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}")
        return address or "172.17.0.1", address or "172.17.0.1"
    return "127.0.0.1", "host.docker.internal"


class Gateway:
    def __init__(
        self, store: SqlStore, route: ModelRoute, *, day_usd: float, workflow_usd: float,
        max_calls: int = 200, max_active: int = 4, bind: str | None = None, address: str | None = None,
        port: int = 0,
    ) -> None:
        # Sample: Permit 1 USD in 24 hours and 0.50 USD for one ticket. Each box has its own smaller limit.
        self.store, self.route = store, route
        self.day, self.workflow = _micros(day_usd), _micros(workflow_usd)
        self.max_calls, self.max_active = max_calls, max_active
        if bind is None or address is None:
            found = bridge()
            bind, address = bind or found[0], address or found[1]
        self.held: dict[str, Access] = {}
        self.lock = threading.Lock()
        self._open = urllib.request.build_opener(_NoRedirect).open
        self.server = _Server((bind, port), self._handler())
        self.host = f"{address}:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def grant(self, row: Execution, usd: float) -> Access:
        # Sample: Box E-1 starts with 0.10 USD. Return a new token. The model key is not in the result.
        access = Access(secrets.token_urlsafe(32), row, _micros(usd))
        base = f"http://{self.host}/v1"
        access.env = {"OPENAI_BASE_URL": base, "OPENAI_API_KEY": access.token, "OPENAI_MODEL": self.route.name}
        with self.lock:
            self.held[access.token] = access
        return access

    def end(self, access: Access) -> None:
        # Sample: Box E-1 ends during a call. Refuse its token. Keep the reserved cost of that call.
        with self.lock:
            self.held.pop(access.token, None)
        with access.lock:
            access.closed = True

    def _cost(self, access: Access, change: int, *more: Insert) -> None:
        # Sample: Add 420 to the cost of E-1. A person cancelled E-1. Raise StoreConflictError.
        row = access.row
        held = self.store.rows("execution", row.tenant, id=row.id)[0]
        self.store.write(Update(
            "execution", (row.tenant, row.id), {"cost_usd_micros": held.cost_usd_micros + change},
            {"state": "RUNNING", "generation": row.generation, "cost_usd_micros": held.cost_usd_micros},
        ), *more)

    def _reserve(self, access: Access, amount: int) -> None:
        # Sample: E-1 used 0.09 of 0.10 USD. The next call can cost 0.02 USD. Refuse it with code 402.
        # Sample: Two controllers write their amounts, then read the sum. The sum shows both amounts.
        with access.lock:
            if access.closed:
                raise RefusedError(401, "The box ended")
            if access.calls >= self.max_calls:
                raise RefusedError(402, "The box used all its model calls")
            if access.active >= self.max_active:
                raise RefusedError(429, "The box has too many calls at the same time")
            access.calls += 1
            # Sample: E-1 has no money left and asks again. Refuse it before a write, so that other boxes see no change.
            if name := self._over(access, amount):
                raise RefusedError(402, f"The {name} cost limit is reached")
            self._cost(access, amount)
            if name := self._over(access, 0):
                self._cost(access, -amount)
                raise RefusedError(402, f"The {name} cost limit is reached")
            access.active += 1

    def _over(self, access: Access, amount: int) -> str | None:
        # Sample: The ticket used 0.49 of 0.50 USD and the call can cost 0.02 USD. Return ticket.
        row, since = access.row, (datetime.now(UTC) - timedelta(days=1)).isoformat()
        limits = (
            ("box", self.store.rows("execution", row.tenant, id=row.id)[0].cost_usd_micros, access.limit),
            ("ticket", self.store.cost(row.tenant, workflow_id=row.workflow_id), self.workflow),
            ("24-hour", self.store.cost(None, since=since), self.day),
        )
        return next((name for name, used, limit in limits if used + amount > limit), None)

    def _settle(self, access: Access, change: int, note: str, sent: bytes, reply: bytes) -> None:
        # Sample: The reserved cost was 5000 and the real cost is 420. Store 420 and one MODEL_CALL event.
        row = access.row
        with access.lock:
            access.active -= 1
            if access.closed:
                return
            for left in (2, 1, 0):
                last = self.store.rows(
                    "execution_event", row.tenant, execution_id=row.id, newest=True, limit=1)
                event = Insert(ExecutionEvent(
                    tenant=row.tenant, execution_id=row.id, seq=last[0].seq + 1, event_type="MODEL_CALL",
                    actor="gateway", reason_code=self.route.name[:100], note=note,
                    args_digest=hashlib.sha256(sent).hexdigest(),
                    output_digest=hashlib.sha256(reply).hexdigest() if reply else None, created_at=utc_now(),
                ))
                try:
                    return self._cost(access, change, event)
                except StoreConflictError:
                    # Sample: Priya adds 60 s at the same moment. Read the last event again. Store the cost.
                    if not left:
                        raise

    def _body(self, raw: bytes) -> tuple[bytes, int]:
        # Sample: Read 2 messages and max_tokens 500. Return the request with the fixed model name and its largest cost.
        # Sample: Read an image address or a web search tool. Raise RefusedError, because both can send data out.
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise RefusedError(400, "The request is not valid JSON") from None
        if not isinstance(body, dict) or set(body) - FIELDS:
            raise RefusedError(400, "The request has an unknown field")
        if body.get("stream") or body.get("n", 1) != 1:
            raise RefusedError(400, "The gateway supports one reply without a stream")
        messages, tools = body.get("messages"), body.get("tools", [])
        if not isinstance(messages, list) or not messages or not isinstance(tools, list):
            raise RefusedError(400, "The request has no messages")
        for item in messages:
            content = item.get("content") if isinstance(item, dict) else 0
            parts = content if isinstance(content, list) else []
            if not isinstance(content, str | list | None) or not isinstance(item.get("role"), str) or item.get("role") not in ROLES or not all(
                isinstance(p, dict) and set(p) == {"type", "text"} and p["type"] == "text" for p in parts
            ):
                raise RefusedError(400, "A message can have text only")
        if not all(isinstance(t, dict) and t.get("type") == "function" for t in tools):
            raise RefusedError(400, "A tool must be a function of the box")
        choice = body.get("tool_choice", "auto")
        if choice not in ("auto", "none", "required") and not (
            isinstance(choice, dict) and choice.get("type") == "function"
        ):
            raise RefusedError(400, "The tool choice must be a function of the box")
        limit = body.get("max_tokens", min(4096, self.route.max_output))
        if type(limit) is not int or not 1 <= limit <= self.route.max_output:
            raise RefusedError(400, f"max_tokens must be 1 to {self.route.max_output}")
        sent = {k: v for k, v in body.items() if k not in ("model", "stream", "n")}
        data = json.dumps(
            {**sent, "max_tokens": limit, **self.route.options, "model": self.route.name, "stream": False},
            ensure_ascii=False,
        ).encode("utf-8", "replace")
        return data, self.route.micros(len(data) + TEMPLATE_TOKENS, 0, limit)

    def _send(self, data: bytes) -> bytes:
        # Sample: The server sends 25 MB or needs more than 300 s. Raise OSError.
        request = urllib.request.Request(  # noqa: S310
            self.route.url.rstrip("/") + "/chat/completions", data=data, method="POST",
            headers={"Authorization": "Bearer " + self.route.key, "Content-Type": "application/json",
                     "Accept": "application/json", "User-Agent": "agencution"},
        )
        end, held = time.monotonic() + self.route.seconds, bytearray()
        with self._open(request, timeout=self.route.seconds) as reply:
            while part := reply.read1(65536):
                held += part
                if len(held) > REPLY_LIMIT or time.monotonic() > end:
                    raise OSError("The reply is too large or too slow")
        return bytes(held)

    def _used(self, reply: bytes) -> tuple[int, str]:
        # Sample: Read 1200 input tokens, 800 of them cached, and 300 output tokens. Return the cost and one text line.
        usage = json.loads(reply)["usage"]
        whole, output = _count(usage["prompt_tokens"]), _count(usage["completion_tokens"])
        output = max(output, _count(usage.get("total_tokens", 0)) - whole)
        details = usage.get("prompt_tokens_details") or {}
        cached = min(whole, _count(usage.get("prompt_cache_hit_tokens", details.get("cached_tokens") or 0)))
        cost = self.route.micros(whole - cached, cached, output)
        return cost, f"input {whole}, cached {cached}, output {output}, USD {cost / 1_000_000:.6f}"

    def call(self, token: str, raw: bytes) -> bytes:
        # Sample: E-1 asks for one reply. Reserve the cost, send the request, store the real cost, return the reply.
        # Sample: The reply is lost. Keep the reserved cost, because the model server can count that call.
        with self.lock:
            access = self.held.get(token)
        if access is None:
            raise RefusedError(401, "The token is not valid")
        data, amount = self._body(raw)
        self._reserve(access, amount)
        change, note, reply = 0, "No usable reply. The reserved cost stays", b""
        try:
            try:
                reply = self._send(data)
                cost, note = self._used(reply)
                change = cost - amount
            except urllib.error.HTTPError as error:
                error.close()
                if 400 <= error.code < 500 or error.code == 503:
                    change = -amount
                note = f"The model server answered {error.code}"
                raise RefusedError(error.code if error.code in (400, 429, 503) else 502, note) from None
            except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                raise RefusedError(502, "The model server gave no usable reply") from None
        finally:
            self._settle(access, change, note, data, reply)
        return reply

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        app = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "Agencution"
            sys_version = ""
            timeout = 30

            def log_message(self, *_: Any) -> None:
                return

            def reply(self, code: int, data: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def body(self, size: int) -> bytes:
                # Sample: Send 1 byte each 10 s. Stop after 30 s for the whole request.
                end, data = time.monotonic() + BODY_SECONDS, bytearray()
                while len(data) < size:
                    left = end - time.monotonic()
                    if left <= 0:
                        raise RefusedError(408, "The request is too slow")
                    self.connection.settimeout(left)
                    try:
                        part = self.rfile.read1(size - len(data))
                    except TimeoutError:
                        raise RefusedError(408, "The request is too slow") from None
                    if not part:
                        raise RefusedError(400, "The request ended too early")
                    data += part
                self.connection.settimeout(self.timeout)
                return bytes(data)

            def do_POST(self) -> None:
                # Sample: Send no token. Answer 401 before the body is read.
                # Sample: Box E-1 has 8 open requests. Answer 429 to the next one before its body is read.
                access = None
                try:
                    token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    with app.lock:
                        found = app.held.get(token)
                        if found and found.open < MAX_OPEN:
                            found.open += 1
                            access = found
                    if found is None:
                        raise RefusedError(401, "The token is not valid")
                    if access is None:
                        raise RefusedError(429, "The box has too many open requests")
                    if self.path != "/v1/chat/completions":
                        raise RefusedError(404, "The path is not known")
                    size = self.headers.get("Content-Length", "")
                    if not (size.isascii() and size.isdigit() and len(size) < 10) or not 0 < int(size) <= BODY_LIMIT:
                        raise RefusedError(413, "The request size is not permitted")
                    data = app.call(token, self.body(int(size)))
                    self.reply(200, data)
                except RefusedError as error:
                    self.reply(error.code, json.dumps({"error": {"message": str(error)}}).encode())
                except StoreConflictError:
                    self.reply(401, b'{"error": {"message": "The box ended"}}')
                except StoreUnavailableError:
                    self.reply(503, b'{"error": {"message": "The store is not available"}}')
                finally:
                    if access is not None:
                        with app.lock:
                            access.open -= 1

        return Handler
