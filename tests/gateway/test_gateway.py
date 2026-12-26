from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from agencution.boxes import Actor, BoxSpec, DockerRuntime
from agencution.gateway import ModelRoute
from agencution.gateway.server import RefusedError
from agencution.records import Execution
from agencution.stores import Insert, Update, utc_now

IMAGE = "python:3.13.7-slim-bookworm"
ASK = json.dumps({"messages": [{"role": "user", "content": "Hi"}], "max_tokens": 1000}).encode()
D = "a" * 64


def box(store, number=1, **changes):
    # Sample: Add running box E-1 of ticket GH-7.
    row = Execution(tenant="pay", id=f"E-{number}", workflow_id="delivery:GH-7", kind="delivery.fix", goal="Fix",
                    state="RUNNING", generation=1, spec_digest=D, input_digest=D, created_at=utc_now(), started_at=utc_now())
    row = replace(row, **changes)
    store.write(Insert(row), Insert(event(row)))
    return row


def event(row):
    from agencution.records import ExecutionEvent
    return ExecutionEvent(tenant=row.tenant, execution_id=row.id, seq=1, event_type="REQUESTED", actor="t", created_at=utc_now())


def cost(store, number=1):
    return store.one("execution", "pay", id=f"E-{number}").cost_usd_micros


def connect(door, token, size, path="/v1/chat/completions"):
    # Sample: Send the headers of one request. The body follows later.
    link = http.client.HTTPConnection(*door.server.server_address, timeout=20)
    link.putrequest("POST", path)
    link.putheader("Authorization", "Bearer " + token)
    link.putheader("Content-Length", str(size))
    link.endheaders()
    return link


class TestHostileBox:
    def test_refused_calls_change_nothing(self, make, gateway, model):
        # Sample: E-1 has no money for its call and sends it 5 times. The largest number of calls is 3. The store has no new cost at any time. E-2 continues.
        store = make("sqlite")
        door = gateway(store, day_usd=0.01, max_calls=3)
        poor, good = door.grant(box(store), 0.0001), door.grant(box(store, 2), 0.05)
        seen, real = [], store.write
        store.write = lambda *items: (seen.append(items), real(*items))[1]
        texts = []
        for _ in range(5):
            with pytest.raises(RefusedError) as error:
                door.call(poor.token, ASK)
            texts.append(str(error.value))
        assert seen == [] and "box cost" in texts[0] and "all its model calls" in texts[-1]
        assert door.call(good.token, ASK)

    def test_open_requests(self, make, gateway, model):
        # Sample: E-1 opens 8 requests without a body. Answer 429 to the next one. Close them. Answer 200.
        store = make("sqlite")
        door = gateway(store)
        access = door.grant(box(store), 0.10)
        links = [connect(door, access.token, 100) for _ in range(8)]
        end = time.monotonic() + 5
        while access.open < 8 and time.monotonic() < end:
            time.sleep(0.02)
        last = connect(door, access.token, 100)
        assert last.getresponse().status == 429
        for link in links:
            link.close()
        while access.open and time.monotonic() < end:
            time.sleep(0.02)
        link = connect(door, access.token, len(ASK))
        link.send(ASK)
        assert link.getresponse().status == 200

    def test_slow_body(self, make, gateway, model, monkeypatch):
        # Sample: Send 1 byte each 0.2 s. The limit is 1 s for the whole body. Answer 408.
        monkeypatch.setattr("agencution.gateway.server.BODY_SECONDS", 1.0)
        store = make("sqlite")
        door = gateway(store)
        link = connect(door, door.grant(box(store), 0.10).token, 1000)
        for _ in range(4):
            link.send(b"x")
            time.sleep(0.2)
        assert link.getresponse().status == 408

    def test_clear_errors(self, make, gateway, model, capfd):
        # Sample: Send a role that is a list, a size of 5000 digits, a foreign tool choice, and close early. Check clear codes and an empty log.
        store = make("sqlite")
        door = gateway(store)
        token = door.grant(box(store), 0.10).token
        for body, size, code in (
            ({"messages": [{"role": ["user"], "content": "x"}]}, None, 400),
            ({"messages": [{"role": "user", "content": "x"}], "tool_choice": {"type": "web_search"}}, None, 400),
            ({}, "9" * 5000, 413),
        ):
            data = json.dumps(body).encode()
            link = connect(door, token, size or len(data))
            link.send(data)
            assert link.getresponse().status == code
        connect(door, token, 100).close()
        time.sleep(0.3)
        assert capfd.readouterr().err == ""

    def test_damaged_reply(self, make, gateway, model):
        # Sample: The model server sends no HTTP. Answer 502 and keep the reserved cost.
        store = make("sqlite")
        door = gateway(store)
        access = door.grant(box(store), 0.10)
        with socket.create_server(("127.0.0.1", 0)) as server:
            def answer():
                link, _ = server.accept()
                link.recv(100_000)
                link.sendall(b"garbage\r\n\r\n")
                link.close()

            threading.Thread(target=answer, daemon=True).start()
            door.route = replace(door.route, url=f"http://127.0.0.1:{server.getsockname()[1]}")
            with pytest.raises(RefusedError) as error:
                door.call(access.token, ASK)
        assert error.value.code == 502 and cost(store) > 0 and access.active == 0

    def test_options_cannot_change_the_limit(self, model):
        # Sample: The options set max_tokens. Raise ValueError, because the cost limit does not know it.
        with pytest.raises(ValueError, match="max_tokens"):
            ModelRoute(model.url, "flash", "sk-x", 0.3, 1.2, None, {"max_tokens": 90000})


class TestGateway:
    @pytest.mark.parametrize("kind", ["sqlite", "filesystem", "postgres"])
    def test_call_and_cost(self, make, gateway, model, kind):
        # Sample: 600 new, 400 cached and 100 output tokens cost 302.4 millionths. Store 303 and one event. The box never gets the key.
        store = make(kind)
        door = gateway(store)
        access = door.grant(box(store), 0.10)
        assert json.loads(door.call(access.token, ASK))["choices"][0]["message"]["content"] == "Hello"
        assert cost(store) == 303 and store.cost("pay", workflow_id="delivery:GH-7") == store.cost(None) == 303
        assert store.cost("pay", workflow_id="other") == store.cost(None, since="2999-01-01T00:00:00Z") == 0
        assert model.keys == ["Bearer sk-real-key"] and "sk-real-key" not in repr((door.route, access, access.env))
        sent = model.seen[0]
        assert (sent["model"], sent["stream"], sent["thinking"]) == ("flash", False, {"type": "disabled"})
        last = store.rows("execution_event", "pay", execution_id="E-1")[-1]
        assert (last.event_type, last.reason_code) == ("MODEL_CALL", "flash") and "input 1000, cached 400" in last.note

    @pytest.mark.parametrize(("limit", "text"), [("box", "box"), ("workflow_usd", "ticket"), ("day_usd", "24-hour")])
    def test_limits(self, make, gateway, model, limit, text):
        # Sample: The limit is 0.001 USD. One call can cost 0.0018 USD. Refuse it, send nothing and keep cost 0.
        store = make("sqlite")
        door = gateway(store, **({} if limit == "box" else {limit: 0.001}))
        access = door.grant(box(store), 0.001 if limit == "box" else 0.10)
        with pytest.raises(RefusedError, match=text) as error:
            door.call(access.token, ASK)
        assert error.value.code == 402 and model.seen == [] and cost(store) == 0

    def test_lost_reply(self, make, gateway, model):
        # Sample: The reply is cut, or it has no token counts. Keep the reserved cost. Code 400, 429 or 503 costs nothing.
        store = make("sqlite")
        door = gateway(store)
        access = door.grant(box(store), 0.10)
        model.script = [400, 429, 503]
        for code in (400, 429, 503):
            with pytest.raises(RefusedError) as error:
                door.call(access.token, ASK)
            assert error.value.code == code and cost(store) == 0
        model.script = ["cut"]
        with pytest.raises(RefusedError):
            door.call(access.token, ASK)
        first = cost(store)
        assert first > 1200
        model.usage = {"prompt_tokens": -5, "completion_tokens": 0}
        with pytest.raises(RefusedError):
            door.call(access.token, ASK)
        assert cost(store) == 2 * first

    @pytest.mark.parametrize("change", [
        {"tools": [{"type": "deepseek_web_search"}]}, {"stream": True}, {"n": 2}, {"web": 1}, {"messages": []},
        {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://x.example/a"}}]}]},
        {"messages": ["x"]}, {"max_tokens": 10**9}, {"max_tokens": True}])
    def test_refused_requests(self, make, gateway, model, change):
        # Sample: Send a web search tool or an image address. Answer 400. The model server gets nothing.
        store = make("sqlite")
        door = gateway(store)
        access = door.grant(box(store), 0.10)
        with pytest.raises(RefusedError) as error:
            door.call(access.token, json.dumps({**json.loads(ASK), **change}).encode())
        assert error.value.code == 400 and model.seen == [] and cost(store) == 0

    def test_ended_box(self, make, gateway, model):
        # Sample: E-1 ends during a call. Its token has no effect. The reserved cost stays. A cancelled box gets no reply.
        store = make("sqlite")
        door = gateway(store)
        access = door.grant(box(store), 0.10)
        model.script = [lambda body: door.end(access) or "Late"]
        door.call(access.token, ASK)
        assert cost(store) > 1200 and len(store.rows("execution_event", "pay", execution_id="E-1")) == 1
        with pytest.raises(RefusedError, match="token"):
            door.call(access.token, ASK)
        other = door.grant(box(store, 2), 0.10)
        store.write(Update("execution", ("pay", "E-2"), {"state": "CANCELLED"}))
        url = f"http://{door.server.server_address[0]}:{door.server.server_address[1]}/v1/chat/completions"
        for token in (other.token, "wrong", ""):
            request = urllib.request.Request(url, data=ASK, headers={"Authorization": "Bearer " + token})
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(request, timeout=10)
            assert error.value.code == 401
        assert len(model.seen) == 1

    @pytest.mark.parametrize("kind", ["sqlite", "postgres"])
    def test_at_once(self, make, gateway, model, kind):
        # Sample: Two gateways get 40 calls at the same time. Never store more than the limit of the ticket. A call can cost 0.0018 USD.
        store = make(kind)
        doors = [gateway(store, workflow_usd=0.01, max_active=40) for _ in range(2)]
        held = [doors[n % 2].grant(box(store, n), 0.10) for n in range(4)]
        most, lock = [0], threading.Lock()

        def answer(body):
            with lock:
                most[0] = max(most[0], store.cost("pay"))
            return "Hello"

        model.script = [answer] * 40

        def ask(number):
            try:
                doors[number % 2].call(held[number % 4].token, ASK)
                return True
            except RefusedError as error:
                assert error.code == 402
                return False

        with ThreadPoolExecutor(20) as pool:
            done = list(pool.map(ask, range(40)))
        assert 0 < sum(done) == len(model.seen) and store.cost("pay") == 303 * sum(done)
        assert 303 * sum(done) <= 10_000

    @pytest.mark.parametrize("change", [
        {"url": "http://api.example"}, {"url": "file:///etc"}, {"key": " "}, {"key": "a\nb"}, {"input_usd": 0}, {"output_usd": float("nan")}])
    def test_wrong_settings(self, change):
        # Sample: Set http://api.example, an empty key or no price. Raise ValueError.
        with pytest.raises(ValueError):
            ModelRoute(**{"url": "https://api.example", "name": "m", "key": "k", "input_usd": 1, "output_usd": 1, **change})


CODE = """
import json, os, socket, urllib.request, urllib.error
def ask(url, token):
    body = json.dumps({"messages": [{"role": "user", "content": "Hi"}], "max_tokens": 50}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url + "/chat/completions", data=body,
            headers={"Authorization": "Bearer " + token}), timeout=20) as r: return json.load(r)["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as e: return e.code
    except OSError as e: return type(e).__name__
base, token = os.environ["OPENAI_BASE_URL"], os.environ["OPENAI_API_KEY"]
data = {"good": ask(base, token), "wrong": ask(base, "x"), "outside": ask("http://example.com", token)}
open("/out/token.txt", "w").write(token[::-1])
json.dump({"findings": [{"kind": "RISK", "title": "t", "statement": "s", "data": data}]}, open("/out/manifest.json", "w"))
"""


class TestGatewayBox:
    def test_box_uses_model(self, build, gateway, tmp_path):
        # Sample: Box E-1 asks the gateway and gets "Hello". It cannot reach example.com. After its end the token has no effect.
        c = build()
        c.runtime = DockerRuntime(c.runtime.namespace, container_runtime=c.runtime.container_runtime, proxy_image=IMAGE)
        (tmp_path / "in").mkdir()
        spec = BoxSpec(image=IMAGE, command=("python", "-c", CODE), model_usd=0.05)
        args = {"tenant": "pay", "kind": "work", "goal": "Ask", "source": tmp_path / "in", "actor": Actor("a"), "spec": spec}
        with pytest.raises(ValueError, match="model"):
            c.request(**args)
        c.gateway = gateway(c.store)
        row = c.request(**args)
        assert c.run_all() == {row.id: "DESTROYED"}, c.store.rows("execution_event", "pay")[-1]
        assert c.store.rows("finding", "pay")[0].data == {"good": "Hello", "wrong": 401, "outside": 403}
        held = c.get("pay", row.id)
        assert (held.model_version, held.cost_usd_micros) == ("flash", 303) and c.gateway.held == {}
        digest = c.store.one("artifact", "pay", path="token.txt").digest
        with pytest.raises(RefusedError, match="token"):
            c.gateway.call(c.artifacts.get("pay", digest).decode()[::-1], ASK)
        assert c.runtime.names() == []

    def test_old_digest(self):
        # Sample: A box of an older version has no model limit. Its digest does not change. A limit gives another digest.
        old = BoxSpec(image=IMAGE, command=("true",))
        assert old.digest == "3606b5201d2b6640e8aee6aa8df7bf56fb66b7d64780b575387db4775d205f06"
        assert replace(old, model_usd=0.1).digest != old.digest
