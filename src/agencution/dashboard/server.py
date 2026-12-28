from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from agencution.boxes import ActionDeniedError, Actor, Controller, RuntimeUnavailableError
from agencution.boxes.controller import ENDED
from agencution.delivery.setup import AGAIN
from agencution.records import DELETED, Review
from agencution.stores import StoreConflictError, StoreUnavailableError, utc_now

COOKIE = "agencution_session"
SESSION_SECONDS = 8 * 3600
STYLE = (
    "body{font:15px system-ui;margin:24px;max-width:1200px;color:#1b1f24;background:#fff}"
    "table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:6px 10px;"
    "border-bottom:1px solid #d8dee4;vertical-align:top;overflow-wrap:anywhere}"
    "input,button{font:inherit;padding:6px 10px;margin:4px 4px 4px 0}nav a{margin-right:16px}"
    ".state{font-weight:600}.error{color:#a40e26}pre{white-space:pre-wrap}"
)
POLICY = (
    "default-src 'none'; style-src 'sha256-{}'; form-action 'self'; frame-ancestors 'none'; "
    "base-uri 'none'"
)


@dataclass(frozen=True)
class User:
    id: str
    token_sha256: str
    tenants: frozenset[str]
    roles: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class Session:
    user: User
    csrf: str
    ends: float


def _style_hash() -> str:
    import base64

    return base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()


class Dashboard:
    def __init__(
        self, controller: Controller, users: list[User], *, host: str = "127.0.0.1", port: int = 0
    ) -> None:
        # Sample: Start on 127.0.0.1 with viewer sam and operator priya. Read the port.
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("Use a TLS proxy for access from another computer")
        self.controller, self.store, self.users = controller, controller.store, users
        self.sessions: dict[str, Session] = {}
        self.stages: dict[str, dict[str, Any]] = {}
        self.flows: dict[str, Any] = {}
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer((host, port), self._handler())
        self.server.daemon_threads = True
        self.address = f"{host}:{self.server.server_address[1]}"
        self.url = "http://" + self.address

    def start(self) -> None:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def login(self, token: str) -> str | None:
        # Sample: Send the token of priya. Return a session key. Send another token. Return None.
        digest = hashlib.sha256(token.encode()).hexdigest()
        found = None
        for user in self.users:
            if hmac.compare_digest(digest, user.token_sha256):
                found = user
        if found is None:
            return None
        key, now = secrets.token_urlsafe(32), time.monotonic()
        with self.lock:
            self.sessions = {k: s for k, s in self.sessions.items() if s.ends > now}
            self.sessions[key] = Session(found, secrets.token_urlsafe(32), now + SESSION_SECONDS)
        return key

    def session(self, key: str) -> Session | None:
        with self.lock:
            held = self.sessions.get(key)
        return held if held and held.ends > time.monotonic() else None

    def logout(self, key: str) -> None:
        # Sample: Priya signs out. Her session key has no effect after that.
        with self.lock:
            self.sessions.pop(key, None)

    def boxes(self, session: Session, tenant: str, dead: bool = False) -> str:
        # Sample: List the boxes of oil with state, cost and times. With dead, list failed boxes that have no retry.
        found = (self.controller.dead_letters(tenant) if dead
                 else self.store.rows("execution", tenant, newest=True, limit=200))
        rows = "".join(
            f"<tr><td><a href='/box?{escape(urlencode({'tenant': tenant, 'id': row.id}))}'>"
            f"{escape(row.id)}</a><td class=state>{escape(row.state)}<td>{escape(row.kind)}"
            f"<td>{escape(row.goal)}<td>{escape(row.reason_code or '')}<td>{row.attempt}"
            f"<td>{row.cost_usd_micros / 1_000_000:.4f}<td>{escape(row.created_at[:19])}"
            for row in found
        )
        return (
            f"<h1>{'Failed boxes' if dead else 'Boxes'} of {escape(tenant)}</h1><table><tr><th>Box<th>State<th>Kind<th>Goal"
            f"<th>Reason<th>Attempt<th>Cost USD<th>Created UTC</tr>{rows}</table>"
        )

    def deliveries(self, session: Session, tenant: str) -> str:
        # Sample: GH-7 waits for a review and used 0.03 USD. Show its state, its pull request, the cost and its test box.
        # Sample: GH-9 has the state FIX_LIMIT. Show the button Again to an operator only.
        rows, work = [], self.flows.get(tenant)
        for name, stage in sorted(dict(self.stages.get(tenant, {})).items()):
            boxes = self.store.rows("execution", tenant, workflow_id=work.flow.workflow(name) if work else "delivery:" + name, newest=True)
            last = next((b for b in boxes if b.kind == "delivery.test"), boxes[0] if boxes else None)
            url = stage.pull_request or ""
            pull = f"<a href='{escape(url)}' rel=noreferrer>Pull request</a>" if url.startswith("https://") else escape(url)
            link = f"<a href='/box?{escape(urlencode({'tenant': tenant, 'id': last.id}))}'>{escape(last.kind)}</a>" if last else ""
            cost = sum(b.cost_usd_micros for b in boxes) / 1_000_000
            more = self._form(session, tenant, name, "again") if (
                work and stage.state in AGAIN and "operator" in session.user.roles) else ""
            rows.append(f"<tr><td>{escape(name)}<td class=state>{escape(stage.state)}<td>{pull}<td>{link}"
                        f"<td>{len(boxes)}<td>{cost:.4f}<td>{escape(stage.reason or '')}{more}")
        return (
            f"<h1>Deliveries of {escape(tenant)}</h1><p>Merge the pull request when its check is green. You can also open the last box and accept its finding. Agencution then merges.</p>"
            "<table><tr><th>Ticket<th>State<th>Change<th>Last box<th>Boxes<th>Cost USD<th>Reason</tr>"
            + "".join(rows) + "</table>"
        )

    def _form(self, session: Session, tenant: str, item: str, action: str, digest: str = "") -> str:
        fields = {"csrf": session.csrf, "tenant": tenant, "id": item, "digest": digest}
        hidden = "".join(
            f"<input type=hidden name={k} value='{escape(v)}'>" for k, v in fields.items()
        )
        return (
            f"<form method=post action=/{action}>{hidden}<input name=note required maxlength=1000 "
            f"aria-label='Reason to {action}' placeholder=Reason><button>{action.title()}</button></form>"
        )

    def box(self, session: Session, tenant: str, item: str) -> str:
        # Sample: Open E-1. Show its events, files, receipt and findings. Show actions to an operator only.
        row = self.controller.get(tenant, item)
        digest = self.controller.request_digest(row)
        page = [
            f"<h1>Box {escape(row.id)}</h1><p class=state>{escape(row.state)}</p>"
            f"<p>{escape(row.goal)}</p><p>Request digest: {digest}</p>"
            f"<p>Model: {escape(row.model_version or 'None')}. Cost: {row.cost_usd_micros / 1_000_000:.6f} USD</p>"
        ]
        sent = len(self.store.rows(
            "execution_event", tenant, execution_id=item, event_type="COMMAND", limit=100_000))
        if sent:
            page.append(f"<p>Commands: {sent}</p>")
        operator = "operator" in session.user.roles
        if operator and row.state == "REQUESTED":
            page.append(self._form(session, tenant, item, "approve", digest))
        if operator and row.state not in (*ENDED, "SUBMITTED"):
            page.append(self._form(session, tenant, item, "stop"))
        if operator and row.state == "RUNNING":
            page.append(self._form(session, tenant, item, "extend", "60").replace(
                ">Extend<", ">Add 60 s<"))
        restricted = "restricted" in session.user.roles
        closed = not restricted and self.store.one(
            "finding", tenant, execution_id=item, sensitivity="RESTRICTED") is not None
        gone = row.goal == DELETED
        if operator and row.state in ENDED and not gone and not closed:
            page.append("<p>Delete removes the texts and files of this box. You cannot undo it.</p>")
            page.append(self._form(session, tenant, item, "delete"))
        if self.store.one("outbox", tenant, topic="files.delete", record_id=item, done_at=None):
            page.append("<p class=error>Some files of this box wait for deletion</p>")
        page.append("<h2>Findings</h2><table>")
        held = self.store.rows("artifact", tenant, execution_id=item, limit=10_000)
        files = {a.id: a.path for a in held}
        for f in self.store.rows("finding", tenant, execution_id=item):
            hide = f.sensitivity == "RESTRICTED" and not restricted
            text = "Restricted finding" if hide else (
                f"<b>{escape(f.title)}</b><br>{escape(f.statement)}" + "".join(
                    f"<br>Source: {escape(str(v.reference or files.get(v.artifact_id)))} "
                    f"{escape(json.dumps(v.locator) if v.locator else '')}"
                    for v in self.store.rows("evidence", tenant, finding_id=f.id)
                )
            )
            page.append(f"<tr><td>{escape(f.kind)}<td class=state>{escape(f.status)}<td>{text}<td>")
            if operator and f.status == "PROPOSED" and not hide and not gone:
                page.append(self._form(session, tenant, f.id, "accept", f.digest))
                page.append(self._form(session, tenant, f.id, "refuse", f.digest))
        page.append("</table><h2>Files</h2><table>")
        page += [
            "<tr><td>Restricted file<td><td>" if closed
            else f"<tr><td>{escape(a.path)}<td>{a.size_bytes}<td>{a.digest}"
            for a in held
        ]
        page.append("</table><h2>Receipts</h2><table>")
        page += [
            f"<tr><td>{escape(s.id)}<td>{s.manifest_digest}"
            for s in self.store.rows("submission", tenant, execution_id=item)
        ]

        def hidden(state: str | None) -> bool:
            # Sample: A box failed. Viewer sam cannot read its log end. Operator priya can.
            return closed or (state == "FAILED" and not (operator or restricted))

        page.append("</table><h2>Events</h2><table>")
        page += [
            f"<tr><td>{e.seq}<td>{escape(e.created_at[:19])}<td>{escape(e.state or '')}"
            f"<td>{escape(e.actor)}<td>{escape(e.reason_code or '')}<td><pre>"
            f"{'Hidden note' if e.note and hidden(e.state) else escape(e.note or '')}</pre>"
            for e in reversed(self.store.rows("execution_event", tenant, execution_id=item, newest=True))
        ]
        return "".join([*page, "</table>"])

    def find(self, session: Session, tenant: str, text: str) -> str:
        # Sample: Search "refund". Show the findings that this user can read.
        allowed = ("PUBLIC", "INTERNAL", "RESTRICTED")[: 3 if "restricted" in session.user.roles else 2]
        hits = self.store.search(tenant, text, sensitivities=allowed) if text.strip() else []
        rows = "".join(
            f"<tr><td>{escape(h.finding.status)}<td><a href='/box?"
            f"{escape(urlencode({'tenant': tenant, 'id': h.finding.execution_id}))}'>"
            f"{escape(h.finding.title)}</a><td>{escape(h.finding.statement)}" for h in hits
        )
        return (
            f"<h1>Findings of {escape(tenant)}</h1><form action=/search><input type=hidden name=tenant "
            f"value='{escape(tenant)}'><input name=q aria-label=Search value='{escape(text)}'>"
            f"<button>Search</button></form><table>{rows}</table>"
        )

    def act(self, session: Session, action: str, form: dict[str, str]) -> str:
        # Sample: Priya accepts F-1 with its digest and a reason. Return the box ID. Store who and why.
        user, tenant, item = session.user, form.get("tenant", ""), form.get("id", "")
        note = form.get("note", "").strip()
        if tenant not in user.tenants or "operator" not in user.roles:
            raise ActionDeniedError("Your role does not permit this action")
        actor = Actor(user.id, user.roles, person=True)
        if action == "approve":
            self.controller.approve(tenant, item, form.get("digest", ""), actor, note)
            return item
        if action == "stop":
            self.controller.stop(tenant, item, actor, note)
            return item
        if action == "extend":
            self.controller.extend(tenant, item, 60, actor, note)
            return item
        if action == "delete":
            self.controller.delete(tenant, item, actor, note)
            return item
        if action == "again":
            if tenant not in self.flows:
                raise KeyError(item)
            self.flows[tenant].again(item, actor, note)
            return item
        held = self.store.one("finding", tenant, id=item)
        if held is None:
            raise KeyError(item)
        if held.sensitivity == "RESTRICTED" and "restricted" not in user.roles:
            raise ActionDeniedError("Your role does not permit this action")
        if not note or held.title == DELETED or held.status != "PROPOSED" or held.digest != form.get("digest"):
            raise StoreConflictError("The finding changed or has no reason")
        self.store.review(Review(
            tenant=tenant, id="R-" + secrets.token_hex(10), finding_id=item,
            finding_digest=held.digest, decision="ACCEPTED" if action == "accept" else "REFUSED",
            reviewer=user.id, reason=note[:1000], created_at=utc_now(),
        ))
        return str(held.execution_id)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        app, policy = self, POLICY.format(_style_hash())

        class Handler(BaseHTTPRequestHandler):
            server_version = "Agencution"
            sys_version = ""
            timeout = 15

            def log_message(self, *_: Any) -> None:
                return

            def reply(self, code: int, body: str = "", **headers: str) -> None:
                page = (
                    "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport "
                    f"content='width=device-width'><title>Agencution</title><style>{STYLE}</style>{body}"
                ).encode()
                self.send_response(code)
                for name, value in {
                    "Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(page)),
                    "Content-Security-Policy": policy, "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
                    **{k.replace("_", "-"): v for k, v in headers.items()},
                }.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(page)

            def held(self) -> Session | None:
                return app.session(self.key())

            def key(self) -> str:
                try:
                    cookie = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
                except CookieError:
                    return ""
                return cookie.value if cookie else ""

            def answer(self, work: Any) -> None:
                if self.headers.get("Host") != app.address:
                    return self.reply(403, "<p class=error>The host is not permitted")
                try:
                    work()
                except (KeyError, ActionDeniedError) as error:
                    denied = isinstance(error, ActionDeniedError)
                    text = str(error) if denied else "Not found"
                    self.reply(403 if denied else 404, f"<p class=error>{escape(text)}")
                except (StoreConflictError, ValueError) as error:
                    self.reply(409, f"<p class=error>{escape(str(error))}")
                except StoreUnavailableError:
                    self.reply(503, "<p class=error>The store is not available")
                except RuntimeUnavailableError:
                    self.reply(503, "<p class=error>Docker is not available. Read the state of the box")

            def do_GET(self) -> None:
                self.answer(self.show)

            def do_POST(self) -> None:
                self.answer(self.change)

            def show(self) -> None:
                session = self.held()
                if session is None:
                    return self.reply(
                        401, "<h1>Agencution</h1><form method=post action=/login><input type=password "
                        "name=token aria-label=Token autocomplete=off><button>Sign in</button></form>"
                    )
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                tenants = sorted(session.user.tenants)
                tenant = query.get("tenant", tenants[0] if tenants else "")
                if tenant not in session.user.tenants:
                    raise KeyError(tenant)
                if url.path == "/":
                    body = app.boxes(session, tenant)
                elif url.path == "/failed":
                    body = app.boxes(session, tenant, dead=True)
                elif url.path == "/deliveries":
                    body = app.deliveries(session, tenant)
                elif url.path == "/box":
                    body = app.box(session, tenant, query.get("id", ""))
                elif url.path == "/search":
                    body = app.find(session, tenant, query.get("q", ""))
                else:
                    raise KeyError(url.path)
                links = "".join(
                    f"<a href='/?tenant={quote(t)}'>{escape(t)}</a>"
                    f"<a href='/failed?tenant={quote(t)}'>{escape(t)} failed</a>"
                    f"<a href='/search?tenant={quote(t)}'>{escape(t)} findings</a>"
                    f"<a href='/deliveries?tenant={quote(t)}'>{escape(t)} deliveries</a>" for t in tenants
                )
                leave = (
                    f"<form method=post action=/logout><input type=hidden name=csrf value='{session.csrf}'>"
                    "<button>Sign out</button></form>"
                )
                self.reply(200, f"<nav>{links}{escape(session.user.id)}{leave}</nav>{body}")

            def change(self) -> None:
                if self.headers.get("Origin") != app.url:
                    raise ActionDeniedError("The origin is not permitted")
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 < size <= 20_000:
                    raise ValueError("The form size is not permitted")
                text = self.rfile.read(size).decode("utf-8", "replace")
                form = {k: v[0] for k, v in parse_qs(text).items()}
                action = urlsplit(self.path).path[1:]
                if action == "login":
                    key = app.login(form.get("token", ""))
                    if key is None:
                        time.sleep(0.5)
                        raise ActionDeniedError("The token is not valid")
                    cookie = f"{COOKIE}={key}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_SECONDS}"
                    return self.reply(303, Location="/", Set_Cookie=cookie)
                session = self.held()
                if session is None or not hmac.compare_digest(
                    form.get("csrf", "").encode(), session.csrf.encode()
                ):
                    raise ActionDeniedError("Sign in first")
                if action == "logout":
                    app.logout(self.key())
                    cookie = f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
                    return self.reply(303, Location="/", Set_Cookie=cookie)
                if action not in ("approve", "stop", "extend", "accept", "refuse", "delete", "again"):
                    raise KeyError(action)
                box = app.act(session, action, form)
                if action == "again":
                    return self.reply(303, Location="/deliveries?" + urlencode({"tenant": form["tenant"]}))
                self.reply(303, Location="/box?" + urlencode({"tenant": form["tenant"], "id": box}))

        return Handler
