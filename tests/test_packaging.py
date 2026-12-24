from __future__ import annotations

import os
import subprocess
import sys
import venv
from pathlib import Path


class E0ContractTests:
    def test_wheel_offline(self, tmp_path: Path) -> None:
        # Sample: Install wheel offline in clean venv; run demo with no platform deps.
        root = Path(__file__).resolve().parent.parent
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        subprocess.run(  # noqa: S603
            [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(dist_dir)],
            cwd=str(root),
            check=True,
        )
        wheels = list(dist_dir.glob("agencution-*.whl"))
        assert len(wheels) == 1

        env_dir = tmp_path / "clean_venv"
        venv.EnvBuilder(with_pip=True).create(str(env_dir))
        py_exe = (
            env_dir / "Scripts" / "python.exe"
            if sys.platform == "win32"
            else env_dir / "bin" / "python"
        )
        subprocess.run(  # noqa: S603
            [str(py_exe), "-m", "pip", "install", "--no-index", "--no-deps", str(wheels[0])],
            check=True,
        )
        probe = (
            "import sys; "
            "assert 'tunrai' not in sys.modules and 'agencovery' not in sys.modules; "
            "from agencution.testing import run_public_demo; "
            "out = run_public_demo(); "
            "assert out['results'] == ['OK', 'DENIED'] and out['denials'] == 1; "
            "import tempfile, pathlib; "
            "from agencution.stores import open_store; "
            "p = pathlib.Path(tempfile.mkdtemp()); "
            "open_store('sqlite:' + str(p / 'a.db')).close(); "
            "open_store('filesystem:' + str(p / 'f')).close(); "
            "import agencution.app, agencution.delivery; "
            "from importlib.resources import files; "
            "assert files('agencution.boxes').joinpath('proxy.py').is_file(); "
            "print('WHEEL_OFFLINE_OK')"
        )
        clean_env = {"SYSTEMROOT": os.environ["SYSTEMROOT"]} if "SYSTEMROOT" in os.environ else {}
        res = subprocess.run(  # noqa: S603
            [str(py_exe), "-I", "-c", probe],
            capture_output=True,
            text=True,
            check=True,
            env=clean_env,
        )
        assert "WHEEL_OFFLINE_OK" in res.stdout
