from __future__ import annotations

import hashlib
import re
import urllib.error
import urllib.parse
import urllib.request

import pytest

from agencution.boxes import Actor, BoxSpec, RuntimeUnavailableError
from agencution.dashboard import Dashboard, User

CODE = """
import json
open("/out/salary-of-alex.txt", "w").write("x")
json.dump({"findings": [
 {"key": "a", "kind": "RISK", "title": "<script>alert(1)</script>", "statement": "Refund risk"},
 {"key": "b", "kind": "RISK", "title": "Salary list", "statement": "Private pay", "sensitivity": "RESTRICTED"}]},
 open("/out/manifest.json", "w"))
"""


class Client:
    def __init__(self, url, token):
        self.url, self.cookie, self.page = url, "", ""
        assert self.post("login", token=token) == 303

    def send(self, path, data=None, **headers):
        request = urllib.request.Request(self.url + path, data=data, headers={
            "Cookie": self.cookie, "Origin": self.url, **headers})
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(request, timeout=10) as reply:
                code, self.page, self.headers = reply.status, reply.read().decode(), reply.headers
        except urllib.error.HTTPError as error:
            code, self.page, self.headers = error.code, error.read().decode(), error.headers
        if value := self.headers.get("Set-Cookie"):
            self.cookie = value.split(";")[0]
        return code

    def get(self, path, **headers):
        return self.send(path, **headers)

    def post(self, action, *, origin=None, **form):
        extra = {"Origin": origin} if origin else {}
        return self.send("/" + action, urllib.parse.urlencode(form).encode(), **extra)

    def form(self, action):
        # Sample: Read the hidden fields of the form for approve.
        text = re.search(rf"action=/{action}>(.*?)</form>", self.page).group(1)
        return dict(re.findall(r"name=(\w+) value='([^']*)'", text))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


@pytest.fixture
def world(build, tmp_path):
    # Sample: Start the dashboard with viewer sam, operator priya and gas operator lee. Box E-1 of oil waits.
    c = build()
    (tmp_path / "in").mkdir()
    row = c.request(tenant="oil", kind="release", goal="Check risk", source=tmp_path / "in",
                    actor=Actor("agent-7"),
                    spec=BoxSpec(image="python:3.13.7-slim-bookworm", command=("python", "-c", CODE)))
    users = [User(n, hashlib.sha256(("token-" + n).encode()).hexdigest(), frozenset({t}), frozenset(r))
             for n, t, r in (("sam", "oil", ()), ("priya", "oil", ("operator",)), ("lee", "gas", ("operator",)),
                             ("ana", "oil", ("operator", "restricted")))]
    app = Dashboard(c, users)
    app.start()
    yield c, row, app, lambda name: Client(app.url, "token-" + name)
    app.close()


class TestDashboard:
    def test_roles_and_audit(self, world):
        # Sample: Sam sees no stop button and gets 403. Priya stops E-1. Check one event with her name and reason.
        c, row, app, client = world
        page = f"/box?tenant=oil&id={row.id}"
        priya, sam = client("priya"), client("sam")
        assert sam.get(page) == 200 and "action=/stop" not in sam.page
        priya.get(page)
        stolen = priya.form("stop")
        assert sam.post("stop", **stolen, note="x") == 403
        own = {**stolen, "csrf": next(s.csrf for s in app.sessions.values() if s.user.id == "sam")}
        assert sam.post("stop", **own, note="x") == 403
        assert priya.post("stop", **stolen, note="Wrong input") == 303
        event = c.store.rows("execution_event", "oil")[-1]
        assert (event.state, event.actor, event.note) == ("CANCELLED", "priya", "Wrong input")

    def test_command_count(self, world, tmp_path):
        # Sample: A session box ran 1 command. Its page shows "Commands: 1", EXIT_0 and the last state FAILED.
        c, _, _, client = world
        spec = BoxSpec(image="python:3.13.7-slim-bookworm", command=(), session=True)
        row = c.request(tenant="oil", kind="work", goal="Check rules", source=tmp_path / "in",
                        actor=Actor("agent-7"), spec=spec)
        box = c.open(row)
        box.command("true")
        box.abort()
        priya = client("priya")
        assert priya.get(f"/box?tenant=oil&id={row.id}") == 200
        assert all(text in priya.page for text in ("Commands: 1", "EXIT_0", "SESSION_ABORTED"))

    def test_approve_run_and_review(self, world):
        # Sample: Priya approves E-1. It runs. She accepts one finding. The restricted text stays hidden.
        c, row, _, client = world
        priya, page = client("priya"), f"/box?tenant=oil&id={row.id}"
        priya.get(page)
        assert priya.post("approve", **{**priya.form("approve"), "digest": "0" * 64}, note="Yes") == 409
        priya.get(page)
        assert priya.post("approve", **priya.form("approve"), note="Reviewed") == 303
        assert c.run_all() == {row.id: "DESTROYED"}
        priya.get(page)
        assert "<script>alert" not in priya.page and "&lt;script&gt;" in priya.page
        assert "Salary" not in priya.page and "Restricted finding" in priya.page
        assert priya.post("accept", **priya.form("accept"), note="Agreed") == 303
        review = c.store.rows("review", "oil")[0]
        assert (review.reviewer, review.decision, review.reason) == ("priya", "ACCEPTED", "Agreed")
        assert priya.get("/search?tenant=oil&q=refund") == 200 and "Refund risk" in priya.page
        assert priya.get("/search?tenant=oil&q=salary") == 200 and "Private pay" not in priya.page

    def test_other_tenant_hidden(self, world):
        # Sample: Lee of gas opens the oil box by its address. Check 404.
        _, row, _, client = world
        assert client("lee").get(f"/box?tenant=oil&id={row.id}") == 404

    def test_web_attacks(self, world):
        # Sample: Send another origin, no csrf value, another host, a bad token and no cookie. Check refusals.
        _, row, app, client = world
        priya = client("priya")
        priya.get(f"/box?tenant=oil&id={row.id}")
        form = priya.form("stop")
        assert priya.post("stop", origin="http://evil.example", **form, note="x") == 403
        assert priya.post("stop", **{**form, "csrf": ""}, note="x") == 403
        assert priya.get("/", Host="evil.example") == 403
        priya.cookie = ""
        assert priya.get("/") == 401 and priya.post("login", token="bad") == 403
        with pytest.raises(ValueError):
            Dashboard(app.controller, [], host="0.0.0.0")

    def test_restricted_finding(self, world):
        # Sample: Priya has no role restricted. She sees no file name or note, and cannot accept the finding. Ana can.
        c, row, _, client = world
        c.approve("oil", row.id, c.request_digest(row), Actor("priya", frozenset({"operator"}), person=True), "Pay note")
        c.run_all()
        page = f"/box?tenant=oil&id={row.id}"
        secret = c.store.one("finding", "oil", sensitivity="RESTRICTED")
        priya, ana = client("priya"), client("ana")
        priya.get(page)
        digest = c.store.one("artifact", "oil", path="salary-of-alex.txt").digest
        assert "salary-of-alex" not in priya.page and "Pay note" not in priya.page and digest not in priya.page
        form = {**priya.form("accept"), "id": secret.id, "digest": secret.digest}
        assert priya.post("accept", **form, note="x") == 403 and c.store.rows("review", "oil") == []
        ana.get(page)
        assert "salary-of-alex" in ana.page and "Pay note" in ana.page
        form = {**ana.form("accept"), "id": secret.id, "digest": secret.digest}
        assert ana.post("accept", **form, note="Agreed") == 303

    def test_sign_out(self, world):
        # Sample: Priya signs out. Send her old cookie again. Check 401.
        _, _, app, client = world
        priya = client("priya")
        priya.get("/")
        old, form = priya.cookie, priya.form("logout")
        assert priya.post("logout", csrf="bad") == 403 and priya.get("/") == 200
        assert priya.post("logout", **form) == 303 and app.sessions == {}
        priya.cookie = old
        assert priya.get("/") == 401

    def test_damaged_cookie_and_docker_failure(self, world, monkeypatch):
        # Sample: Send the cookie a/b=1. Check 401. Docker stops. Priya stops the box. Check 503 and CANCELLED.
        c, row, _, client = world
        priya = client("priya")
        assert priya.get("/", Cookie="a/b=1") == 401
        priya.get(f"/box?tenant=oil&id={row.id}")
        with monkeypatch.context() as patch:
            patch.setattr(c.runtime, "destroy", lambda name: (_ for _ in ()).throw(RuntimeUnavailableError("x")))
            assert priya.post("stop", **priya.form("stop"), note="Wrong") == 503
        assert c.get("oil", row.id).state == "CANCELLED" and list(c.staging.iterdir()) == []

    def test_log_of_failed_box(self, world, tmp_path):
        # Sample: A failed box printed a salary. Viewer sam cannot read it. Operator priya can.
        c, _, _, client = world
        row = c.request(tenant="oil", kind="work", goal="Fail", source=tmp_path / "in", actor=Actor("a"), spec=BoxSpec(
            image="python:3.13.7-slim-bookworm", command=("python", "-c", "print('Pay of Alex'); raise SystemExit(3)")))
        assert c.run(row) == "FAILED"
        sam, priya = client("sam"), client("priya")
        for person, seen in ((sam, False), (priya, True)):
            assert person.get(f"/box?tenant=oil&id={row.id}") == 200
            assert ("Pay of Alex" in person.page) is seen and "EXIT_3" in person.page

    def test_delete(self, world):
        # Sample: The box waits. No user sees Delete. It ends with a restricted finding. Only ana sees Delete. Ana deletes it with a reason. Check no text and no second Delete.
        c, row, _, client = world
        page = "/box?tenant=oil&id=" + row.id
        ana, priya = client("ana"), client("priya")
        ana.get(page)
        assert "action=/delete" not in ana.page
        c.approve("oil", row.id, c.request_digest(row), Actor("priya", frozenset({"operator"}), person=True), "Yes")
        c.run(c.get("oil", row.id))
        priya.get(page)
        assert "action=/delete" not in priya.page
        ana.get(page)
        form = ana.form("delete")
        priya.get("/")
        csrf = re.search(r"name=csrf value='([^']+)'", priya.page).group(1)
        assert priya.post("delete", **{**form, "csrf": csrf, "note": "Old"}) == 403
        assert ana.post("delete", **form, note=" ") == 409
        assert ana.post("delete", **form, note="Alex asked") == 303
        ana.get(page)
        assert "Salary" not in ana.page and "salary" not in ana.page and "Alex asked" in ana.page
        assert "action=/delete" not in ana.page and "action=/accept" not in ana.page
