from __future__ import annotations

import secrets
import subprocess

import pytest

from agencution.boxes import Actor, BoxSpec, DockerRuntime

IMAGE = "python:3.13.7-slim-bookworm"


def docker(*args):
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def server():
    # Sample: Start one web server container that stands for an internal lake service.
    name = "agencution-lake-" + secrets.token_hex(4)
    docker("run", "-d", "--pull", "never", "--name", name, IMAGE, "python", "-m", "http.server", "8000", "-d", "/etc")
    try:
        yield docker("inspect", "-f", "{{.NetworkSettings.Networks.bridge.IPAddress}}", name)
    finally:
        docker("rm", "-f", name)


class TestEgress:
    @pytest.mark.parametrize("private", [True, False])
    def test_only_listed_host(self, build, tmp_path, server, private):
        # Sample: Permit the lake service. Read it. Try another host, a direct socket and DNS. Check refusals.
        code = f"""
import json, socket, urllib.request, urllib.error
def get(url):
    try: return urllib.request.urlopen(url, timeout=8).status
    except urllib.error.HTTPError as e: return e.code
    except OSError as e: return type(e).__name__
def fails(action):
    try: action(); return False
    except OSError: return True
data = {{"lake": get("http://{server}:8000/hostname"), "other": get("http://example.com/"),
  "port": get("http://{server}:8001/"), "tls": get("https://example.com/"),
  "direct": fails(lambda: socket.create_connection(("{server}", 8000), 3)),
  "internet": fails(lambda: socket.create_connection(("1.1.1.1", 443), 3)),
  "dns": fails(lambda: socket.gethostbyname("example.com"))}}
json.dump({{"findings": [{{"kind": "RISK", "title": "t", "statement": "s", "data": data}}]}}, open("/out/manifest.json", "w"))
"""
        c = build()
        host = f"{server}:8000"
        c.runtime = DockerRuntime(c.runtime.namespace, container_runtime=c.runtime.container_runtime, proxy_image=IMAGE, private_hosts=(host,) if private else ())
        (tmp_path / "in").mkdir()
        row = c.request(tenant="oil", kind="work", goal="Read", source=tmp_path / "in", actor=Actor("a"),
                        spec=BoxSpec(image=IMAGE, command=("python", "-c", code), allow_hosts=(host,)))
        assert c.run_all() == {row.id: "DESTROYED"}, c.store.rows("execution_event", "oil")[-1]
        data = c.store.rows("finding", "oil")[0].data
        assert data.pop("lake") == (200 if private else 403)
        assert data.pop("tls") != 200
        assert data == {"other": 403, "port": 403, "direct": True, "internet": True, "dns": True}
        assert c.runtime.names() == []
