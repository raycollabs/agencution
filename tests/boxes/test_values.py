from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import pytest

from agencution.boxes import BoxSpec, proxy
from agencution.boxes.controller import move
from agencution.boxes.submit import SECRETS, ManifestError, build
from agencution.records import Execution

KEYS = {
    "aws": "ASIA" + "A" * 16, "google": "AIza" + "b" * 35, "slack": "xox" + "b-1234567890-" + "c" * 24,
    "jwt": "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxIn0." + "d" * 43,
    "bearer": "Authorization: Bearer " + "e" * 40, "url": "postgres://app:" + "hunter2hunter2@db/pay",
    "anthropic": "sk-" + "ant-api03-" + "f" * 40, "stripe": "sk_" + "live_" + "g" * 24,
    "webhook": "wh" + "sec_" + "k" * 32,
    "github": "github" + "_pat_" + "h" * 40, "gitlab": "glpat" + "-" + "j" * 20,
}
GOOD = ["https://example.com/a:b@c", "The bearer of this letter", "postgres://db/pay", "eyJ is a prefix", "Asia",
        "password=form.get('password')", "api_key = settings.keys[0]", "secret: os.environ['APP_SECRET']"]


def read(tmp_path, text):
    # Sample: Read manifest.json of box E-1 with the given text.
    (tmp_path / "manifest.json").write_text(text)
    return build(Execution(tenant="oil", id="E-1", workflow_id="W-1", kind="k", goal="g",
                           spec_digest="a", input_digest="b", created_at="x"), tmp_path)


class TestProxy:
    def test_host_does_not_answer(self, monkeypatch):
        # Sample: A permitted host refuses the connection. Check 502. A host that is not listed gives 403.
        with socket.create_server(("127.0.0.1", 0)) as closed:
            target = f"127.0.0.1:{closed.getsockname()[1]}"
        for name in ("ALLOW", "PRIVATE"):
            monkeypatch.setattr(proxy, name, {target})
        server = proxy.Server(("127.0.0.1", 0), proxy.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        found = []
        for place in (target, "example.com:443"):
            with socket.create_connection(server.server_address, timeout=20) as line:
                line.sendall(f"CONNECT {place} HTTP/1.1\r\n\r\n".encode())
                found.append(line.recv(100).split()[1])
        server.shutdown()
        server.server_close()
        assert found == [b"502", b"403"]


class TestValues:
    def test_folder_is_held(self, tmp_path, monkeypatch):
        # Sample: Windows refuses the move 3 times. Check the new folder. Windows refuses it each time. Check PermissionError and the old folder.
        real, left = Path.rename, [3]

        def rename(self, target):
            if left[0]:
                left[0] -= 1
                raise PermissionError("Access is denied")
            return real(self, target)

        monkeypatch.setattr(Path, "rename", rename)
        (tmp_path / "part").mkdir()
        move(tmp_path / "part", tmp_path / "out")
        assert (tmp_path / "out").is_dir() and not (tmp_path / "part").exists()
        left[0] = 1000
        with pytest.raises(PermissionError):
            move(tmp_path / "out", tmp_path / "part")
        assert (tmp_path / "out").is_dir()

    @pytest.mark.parametrize("change", [
        {"cpus": float("nan")}, {"cpus": float("inf")}, {"allow_hosts": ("a.example:0",)},
        {"allow_hosts": ("a.example:65536",)}])
    def test_bad_spec(self, change):
        # Sample: Set cpus to infinity or port 65536. Check ValueError.
        with pytest.raises(ValueError):
            BoxSpec(image="a", command=("x",), **change)
        assert BoxSpec(image="a", command=("x",), allow_hosts=("a.example:65535",)).allow_hosts

    @pytest.mark.parametrize("name", KEYS)
    def test_secret_is_found(self, tmp_path, name):
        # Sample: The output has a Slack token. Check ManifestError.
        (tmp_path / "log.txt").write_text("line\n" + KEYS[name] + "\n")
        with pytest.raises(ManifestError, match="secret"):
            read(tmp_path, "{}")

    def test_normal_text_passes(self):
        # Sample: Read a URL with no password. Check no match.
        assert [t for t in GOOD if any(p.search(t.encode()) for p in SECRETS)] == []

    @pytest.mark.parametrize("field", [
        '"confidence": NaN', '"confidence": 1e999', '"data": {"n": Infinity}',
        '"links": [{"relation": {"a": 1}, "ref": "r"}]', '"links": [{"ref": "r"}]'])
    def test_bad_manifest_value(self, tmp_path, field):
        # Sample: Set confidence to NaN or a link with no relation. Check ManifestError.
        base = {"kind": "RISK", "title": "t", "statement": "s"}
        with pytest.raises(ManifestError):
            read(tmp_path, '{"findings": [' + json.dumps(base)[:-1] + ", " + field + "}]}")
