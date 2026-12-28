from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
import tarfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path, PurePosixPath

from agencution.boxes.spec import BoxSpec

LABEL = "io.agencution.box"
LOG_LIMIT = 1_000_000
MAX_DEPTH = 50
USER, HOLDER = "65534:65534", "65533:65533"
SCRIPT = 'f=$(mktemp) && cat > "$f" && exec sh "$f" < /dev/null'
RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL", *(name + str(n) for name in ("COM", "LPT") for n in range(1, 10)),
})


class RuntimeUnavailableError(RuntimeError):
    pass


class BoxGoneError(RuntimeError):
    pass


class OutputRefusedError(ValueError):
    pass


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None
    reason: str | None
    log: bytes


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    reason: str | None
    output: bytes
    truncated: bool = False


class DockerRuntime:
    def __init__(
        self, namespace: str, docker: str = "docker", *,
        proxy_image: str | None = None, private_hosts: tuple[str, ...] = (),
        container_runtime: str | None = None,
    ) -> None:
        # Sample: Use namespace test-1. Its cleanup touches no box of another namespace. Set runtime runsc for gVisor.
        self.namespace, self.docker = namespace, docker
        self.proxy_image, self.private_hosts = proxy_image, private_hosts
        self.container_runtime = container_runtime

    def name(self, tenant: str, execution_id: str) -> str:
        # Sample: Box E-1 of oil always gives the same name. Box E-1 of gas gives another one.
        text = "\0".join((self.namespace, tenant, execution_id))
        return "agencution-" + hashlib.sha256(text.encode()).hexdigest()[:20]

    def _call(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(
                [self.docker, *args], capture_output=True, timeout=timeout, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeUnavailableError(type(error).__name__) from None

    def start(
        self, tenant: str, execution_id: str, spec: BoxSpec, source: Path,
        env: dict[str, str] | None = None, host: str | None = None,
    ) -> str:
        # Sample: Box E-1 has a model limit. Give its token in env. Permit the gateway host also.
        # Sample: Start box E-1 with network none, user 65534, read-only root and a 64 MB /out.
        name = self.name(tenant, execution_id)
        if "," in str(source):
            raise ValueError("The input path cannot contain a comma")
        network, place, env = "none", "", {**spec.env, **(env or {})}
        if spec.allow_hosts or host:
            network, place = self._proxy(name, spec.allow_hosts, host)
            address = f"http://{name}-proxy:3128"
            env.update(dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"), address))
        args = [
            "run", "-d", "--pull", "never", "--init", "--name", name,
            "--label", f"{LABEL}={self.namespace}",
            "--network", network, "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", HOLDER if spec.session else USER,
            "--cpus", str(spec.cpus), "--memory", f"{spec.memory_mb}m",
            "--memory-swap", f"{spec.memory_mb}m", "--pids-limit", str(spec.pids),
            "--log-driver", "none",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m,mode=1777",  # noqa: S108
            "--tmpfs", f"/out:rw,nosuid,nodev,noexec,size={spec.output_mb}m,mode=1777",
            "--mount", f"type=bind,source={source},target=/in,readonly",
            "--workdir", "/work" if spec.work_mb else "/tmp", "--entrypoint", "sleep",  # noqa: S108
        ]
        if spec.work_mb:
            args += ["--tmpfs", f"/work:rw,nosuid,nodev,size={spec.work_mb}m,mode=1777"]
        if place:
            args += ["--add-host", f"{name}-proxy:{place}"]
        if self.container_runtime:
            args += ["--runtime", self.container_runtime]
        for key, value in sorted(env.items()):
            args += ["--env", f"{key}={value}"]
        done = self._call(*args, spec.image, "infinity", timeout=120)
        if done.returncode:
            text = done.stderr.decode(errors="replace").strip()[-300:]
            raise RuntimeUnavailableError("docker run failed: " + text)
        return name

    def _proxy(self, name: str, hosts: tuple[str, ...], gateway: str | None = None) -> tuple[str, str]:
        # Sample: Permit lake.example:443. Make an internal network with one proxy. Check that example.com is refused.
        # Sample: gVisor has no Docker name lookup. Return the network and the address 172.20.0.2 of the proxy.
        if self.proxy_image is None:
            raise ValueError("This runtime has no egress proxy image")
        network, proxy = name + "-net", name + "-proxy"
        label = f"{LABEL}={self.namespace}"
        code = files("agencution.boxes").joinpath("proxy.py").read_text(encoding="utf-8")
        private = ",".join([*(h for h in hosts if h in self.private_hosts), *([gateway] if gateway else [])])
        hosts = (*hosts, gateway) if gateway else hosts
        for args in (
            ("network", "create", "--internal", "--label", label,
             "--opt", "com.docker.network.bridge.gateway_mode_ipv4=isolated", network),
            ("run", "-d", "--pull", "never", "--init", "--name", proxy, "--label", label,
             "--network", "bridge", "--read-only", "--cap-drop", "ALL",
             "--security-opt", "no-new-privileges", "--user", "65534:65534", "--memory", "128m",
             "--pids-limit", "128", "--env", "ALLOW=" + ",".join(hosts), "--env", "PRIVATE=" + private,
             "--entrypoint", "python", self.proxy_image, "-I", "-c", code),
            ("network", "connect", network, proxy),
        ):
            done = self._call(*args)
            if done.returncode:
                text = done.stderr.decode(errors="replace").strip()[-300:]
                raise RuntimeUnavailableError("The egress proxy failed: " + text)
        place = self._call("inspect", "-f", '{{(index .NetworkSettings.Networks "' + network + '").IPAddress}}', proxy)
        address = place.stdout.decode().strip()
        if place.returncode or not address:
            raise RuntimeUnavailableError("The egress proxy has no address")
        return network, address

    def run(
        self, name: str, spec: BoxSpec, stop: threading.Event | None = None,
        extra: Callable[[], int] = lambda: 0,
    ) -> RunResult:
        # Sample: Run a command that sleeps 60 s with a limit of 2 s. Return reason DEADLINE.
        process = subprocess.Popen(
            [self.docker, "exec", name, *spec.command],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        log, over = bytearray(), threading.Event()

        def read() -> None:
            assert process.stdout  # noqa: S101
            while chunk := process.stdout.read1(65536):  # type: ignore[attr-defined]
                log.extend(chunk[: max(LOG_LIMIT - len(log), 0)])
                if len(log) >= LOG_LIMIT:
                    over.set()

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        end, reason = time.monotonic() + spec.seconds, None
        while process.poll() is None:
            if stop is not None and stop.is_set():
                reason = "CANCELLED"
            elif time.monotonic() > end + extra():
                reason = "DEADLINE"
            elif over.is_set():
                reason = "LOG_LIMIT"
            if reason:
                self._call("kill", name)
                process.kill()
                break
            time.sleep(0.05)
        process.wait(timeout=30)
        reader.join(timeout=5)
        if reason is None and process.returncode and not self.running(name):
            reason = "BOX_STOPPED"
        return RunResult(None if reason else process.returncode, reason, bytes(log))

    def command(
        self, name: str, text: str, seconds: float, over: Callable[[], bool] = lambda: False
    ) -> CommandResult:
        # Sample: Run "sleep 60" with a limit of 2 s. Return TIME_LIMIT. The box stays and runs "echo ok".
        # Sample: Run "yes" for 1 s. Return the first 1000000 bytes and truncated True.
        process = subprocess.Popen(
            [self.docker, "exec", "-i", "--user", USER, name, "sh", "-c", SCRIPT],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        output, cut = bytearray(), threading.Event()

        def send() -> None:
            assert process.stdin  # noqa: S101
            with suppress(OSError), process.stdin:
                process.stdin.write(b'rm -f "$0"; ' + text.encode(errors="replace"))

        def read() -> None:
            assert process.stdout  # noqa: S101
            while chunk := process.stdout.read1(65536):  # type: ignore[attr-defined]
                room = LOG_LIMIT - len(output)
                output.extend(chunk[:room])
                if len(chunk) > room:
                    cut.set()

        workers = [threading.Thread(target=work, daemon=True) for work in (send, read)]
        for worker in workers:
            worker.start()
        end, reason = time.monotonic() + seconds, None
        while process.poll() is None:
            if time.monotonic() > end:
                reason = "TIME_LIMIT"
            elif over():
                reason = "STOPPED"
            if reason:
                self._end_commands(name, process)
                break
            time.sleep(0.02)
        for worker in workers:
            worker.join(timeout=5)
        if (reason or process.returncode) and not self.running(name):
            reason = "BOX_STOPPED"
        return CommandResult(None if reason else process.returncode, reason, bytes(output), cut.is_set())

    def _end_commands(self, name: str, process: subprocess.Popen[bytes]) -> None:
        # Sample: A command made 5 programs. End all 5. The box program has another user and stays.
        # Sample: The programs do not end in 10 s. Stop the box.
        try:
            done = self._call(
                "exec", "--user", USER, name, "sh", "-c",
                "kill -9 -1; sleep 0.1; kill -9 -1; exit 0", timeout=20)
            if done.returncode == 0:
                process.wait(timeout=10)
                return
        except (RuntimeUnavailableError, subprocess.TimeoutExpired):
            pass
        self._call("kill", name)
        process.kill()
        process.wait(timeout=30)

    def running(self, name: str) -> bool:
        # Sample: The box runs. Return True. The box stopped or is gone. Return False.
        done = self._call("inspect", "--type", "container", "-f", "{{.State.Running}}", name)
        if done.returncode and b"no such" not in done.stderr.lower():
            raise RuntimeUnavailableError("docker inspect failed")
        return done.stdout.strip() == b"true"

    def collect(self, name: str, spec: BoxSpec, target: Path) -> None:
        # Sample: Copy /out/profile.json to the host folder. A link in /out raises OutputRefusedError.
        if not self.running(name):
            raise BoxGoneError(name)
        limit = spec.output_mb * 1024 * 1024
        process = subprocess.Popen(
            [self.docker, "exec", "--user", USER, name, "tar", "-C", "/out", "-cf", "-", "."],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        timer = threading.Timer(120, process.kill)
        timer.start()
        try:
            assert process.stdout  # noqa: S101
            data = process.stdout.read(limit * 2 + 1)
            if len(data) > limit * 2:
                raise OutputRefusedError("The output is too large")
            if process.wait(timeout=30):
                raise BoxGoneError(name)
        except subprocess.TimeoutExpired:
            raise BoxGoneError(name) from None
        finally:
            timer.cancel()
            process.kill()
            process.wait()
        unpack(data, target, limit)

    def destroy(self, name: str) -> None:
        # Sample: Destroy box E-1 two times. No error. Check that no container has its name.
        # Sample: Two controllers destroy E-1 at the same time. Each one waits until the box is gone.
        for item in (name, name + "-proxy"):
            done = self._call("rm", "-f", "-v", item)
            for _ in range(100):
                if b"already in progress" not in done.stderr.lower():
                    break
                time.sleep(0.1)
                done = self._call("rm", "-f", "-v", item)
            if done.returncode and b"no such container" not in done.stderr.lower():
                text = done.stderr.decode(errors="replace").strip()[-300:]
                raise RuntimeUnavailableError("docker rm failed: " + text)
        done = self._call("network", "rm", name + "-net")
        if done.returncode and b"not found" not in done.stderr.lower():
            raise RuntimeUnavailableError("docker network rm failed")

    def names(self) -> list[str]:
        # Sample: Box 1 has a proxy and a network. Box 2 has none. Return two names.
        test = ("--filter", f"label={LABEL}={self.namespace}", "--format")
        found = set()
        for args in (("ps", "-a", *test, "{{.Names}}"), ("network", "ls", *test, "{{.Name}}")):
            done = self._call(*args)
            if done.returncode:
                raise RuntimeUnavailableError("docker list failed")
            names = done.stdout.decode().split()
            found |= {n.removesuffix("-proxy").removesuffix("-net") for n in names}
        return sorted(found)


def unpack(data: bytes, target: Path, limit: int, max_files: int = 10_000) -> None:
    # Sample: The archive has a.txt two times. Raise OutputRefusedError, not a file error.
    try:
        _unpack(data, target, limit, max_files)
    except OutputRefusedError:
        raise
    except (OSError, tarfile.TarError, ValueError, RecursionError, OverflowError) as error:
        raise OutputRefusedError("The output cannot be stored: " + type(error).__name__) from None


def _unpack(data: bytes, target: Path, limit: int, max_files: int) -> None:
    # Sample: Unpack a/b.json. The names ../x, /x, C:x and NUL raise OutputRefusedError.
    # Sample: A sparse file or a file of -5 bytes hides its real size. Raise OutputRefusedError.
    target.mkdir(parents=True)
    total = count = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for member in archive:
            parts = PurePosixPath(member.name).parts
            if member.isdir():
                continue
            if member.size < 0 or member.issparse() or len(parts) > MAX_DEPTH:
                raise OutputRefusedError("The output has a sparse file or a path that is too deep")
            count, total = count + 1, total + member.size
            if (
                not member.isfile() or not parts or member.name.startswith("/")
                or any(p.split(".")[0].strip().upper() in RESERVED for p in parts)
                or any(p == ".." or set(p) & set('\\:*?"<>|') or p != p.rstrip(". ") for p in parts)
            ):
                raise OutputRefusedError("The output has an unsafe path or file type")
            if total > limit or count > max_files:
                raise OutputRefusedError("The output is too large")
            path = target.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            assert source  # noqa: S101
            with path.open("xb") as handle:
                shutil.copyfileobj(source, handle)
