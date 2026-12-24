from __future__ import annotations

import json

import pytest

from agencution.boxes import BoxSpec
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
GOOD = ["https://example.com/a:b@c", "The bearer of this letter", "postgres://db/pay", "eyJ is a prefix", "Asia"]


def read(tmp_path, text):
    # Sample: Read manifest.json of box E-1 with the given text.
    (tmp_path / "manifest.json").write_text(text)
    return build(Execution(tenant="oil", id="E-1", workflow_id="W-1", kind="k", goal="g",
                           spec_digest="a", input_digest="b", created_at="x"), tmp_path)


class TestValues:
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
