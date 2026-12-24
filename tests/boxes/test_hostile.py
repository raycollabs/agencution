from __future__ import annotations

import io
import sys
import tarfile

import pytest

from agencution.boxes import Actor, BoxSpec, OutputRefusedError
from agencution.boxes.docker import unpack

IMAGE = "python:3.13.7-slim-bookworm"
GOOD = "open('/out/manifest.json','w').write('{}')"
FINDING = '{"findings":[{"kind":"RISK","title":"%s","statement":"s","data":%s}]}'
BAD = {
    "nested": '{"findings":' + "[" * 200_000 + "]" * 200_000 + "}",
    "number": FINDING % ("t", '{"n":' + "9" * 5000 + "}"),
    "surrogate": FINDING % ("\\ud800", "{}"),
    "zero": FINDING % ("t", '{"n":"\\u0000"}'),
    "revision": '{"continuation":{"plan_revision":' + "9" * 30 + "}}",
}


def tar(*names):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
    return data.getvalue()


class TestHostileOutput:
    @pytest.mark.parametrize("store", ["sqlite", "postgres"])
    def test_bad_manifest_blocks_no_other_box(self, build, make, tmp_path, store):
        # Sample: Five boxes write damaged manifests and one box writes a good one. Check HOLD for each bad box and DESTROYED for the good one.
        c = build(make(store), lease_seconds=5)
        rows = {}
        for name, text in {**BAD, "good": "{}"}.items():
            source = tmp_path / name
            source.mkdir()
            (source / "m").write_text(text)
            code = "import shutil; shutil.copyfile('/in/m', '/out/manifest.json')"
            rows[name] = c.request(tenant="oil", kind="work", goal=name, source=source, actor=Actor("a"),
                                   spec=BoxSpec(image=IMAGE, command=("python", "-c", code)))
        c.run_all(3)
        states = {name: c.get("oil", row.id).state for name, row in rows.items()}
        assert states.pop("good") == "DESTROYED"
        assert states.pop("zero") in ("HOLD", "DESTROYED")
        assert set(states.values()) == {"HOLD"}, states

    @pytest.mark.parametrize("data", [
        tar("a.txt", "a.txt"), tar("x" * 300), b"not a tar" * 200, tar("a", "a/b")],
        ids=["same", "long", "damaged", "folder"])
    def test_bad_archive(self, tmp_path, data):
        # Sample: The archive has a.txt two times, a long name, damaged bytes, or a file that is also a folder. Refuse each one.
        with pytest.raises(OutputRefusedError):
            unpack(data, tmp_path / "out", 1000)


class TestInputMode:
    @pytest.mark.skipif(sys.platform == "win32", reason="Windows has no POSIX file mode")
    def test_private_input(self, build, tmp_path):
        # Sample: The CV has mode 0600 and its folder 0700. The box reads it. Other host users cannot open the staging folder.
        c = build()
        source = tmp_path / "in"
        source.mkdir(mode=0o700)
        (source / "cv.txt").write_text("Alex")
        (source / "cv.txt").chmod(0o600)
        code = "assert open('/in/cv.txt').read() == 'Alex'; " + GOOD
        row = c.request(tenant="me", kind="work", goal="Read", source=source, actor=Actor("a"),
                        spec=BoxSpec(image=IMAGE, command=("python", "-c", code)))
        assert c.staging.stat().st_mode & 0o077 == 0
        assert c.run(row) == "DESTROYED"
