from __future__ import annotations

import base64
import binascii
import json
import shlex
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

from deepagents.backends import CompositeBackend
from deepagents.backends.protocol import ExecuteResponse, FileDownloadResponse, FileUploadResponse
from deepagents.backends.sandbox import BaseSandbox

from agencution.boxes import CommandRefusedError, CommandResult, Session, SessionEndedError

CHUNK = 600_000
NO_LIMIT = 86_400
MANIFEST = "/out/manifest.json"
CODES = {21: "is_directory", 22: "permission_denied", 23: "file_not_found"}


class AgencutionSandbox(BaseSandbox):
    def __init__(
        self, session: Session, *, seconds: float = 120, max_file_bytes: int = 50_000_000
    ) -> None:
        # Sample: Use session E-1. Each command has 120 s if the agent gives no other limit.
        self._session, self._seconds, self._most = session, seconds, max_file_bytes

    def __enter__(self) -> AgencutionSandbox:
        return self

    def __exit__(self, kind: object, *_: object) -> None:
        # Sample: The agent raises an error. Abort the box. Do not submit its files.
        if kind is None:
            self.close()
        else:
            self._session.abort()

    @property
    def id(self) -> str:
        return self._session.id

    def backend(self, folder: str = "/tmp/agent") -> CompositeBackend:  # noqa: S108
        # Sample: A tool result has 120000 characters. Deep Agents stores it in /tmp/agent/large_tool_results in the box.
        return CompositeBackend(default=self, routes={}, artifacts_root=folder)

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        # Sample: Run "sleep 60" with timeout 2. Return exit code 124 and a clear text. Run "echo ok". Return 0.
        limit = self._seconds if timeout is None else timeout or NO_LIMIT
        try:
            result = self._session.command(command, seconds=limit)
        except CommandRefusedError as error:
            return ExecuteResponse(output=f"Refused: {error}", exit_code=126)
        text = result.output.decode(errors="replace")
        if result.reason == "TIME_LIMIT":
            return ExecuteResponse(
                output=f"{text}\nThe command used its limit of {limit} seconds. All programs were stopped.",
                exit_code=124, truncated=result.truncated)
        self._alive(result)
        return ExecuteResponse(output=text, exit_code=result.exit_code, truncated=result.truncated)

    @staticmethod
    def _alive(result: CommandResult) -> None:
        # Sample: The box used all of its time. Raise SessionEndedError. The agent makes no more model calls.
        if result.reason in ("STOPPED", "BOX_STOPPED"):
            raise SessionEndedError(result.reason)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        # Sample: Upload /work/a.py and /work/../etc/x. The first one arrives. The second one gives invalid_path.
        return [FileUploadResponse(path=p, error=self._try(p, self._put, data)) for p, data in files]

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        # Sample: Download /work/a.py and /work/none. Get the bytes of the first one and file_not_found.
        found = []
        for path in paths:
            data = bytearray()
            error = self._try(path, self._get, data)
            found.append(FileDownloadResponse(
                path=path, content=None if error else bytes(data), error=error))
        return found

    def _try(self, path: str, work: Callable[[str, Any], str | None], data: Any) -> Any:
        name = PurePosixPath(path)
        if not name.is_absolute() or ".." in name.parts or "\0" in path or name == PurePosixPath("/"):
            return "invalid_path"
        try:
            return work(path, data)
        except CommandRefusedError as error:
            return f"Refused: {error}"

    def _send(self, text: str, label: str) -> CommandResult:
        result = self._session.command(text, seconds=self._seconds, label=label)
        self._alive(result)
        return result

    @staticmethod
    def _error(result: CommandResult) -> str:
        return CODES.get(result.exit_code or 0, "The box could not move the file")

    def _put(self, path: str, data: bytes) -> str | None:
        # Sample: Write 1500000 bytes in 3 parts to a side file. Then give it the name /work/a.bin.
        if len(data) > self._most:
            return f"The file has more than {self._most} bytes"
        goal, side = shlex.quote(path), shlex.quote(path + ".part")
        for start in range(0, len(data) or 1, CHUNK):
            part = base64.b64encode(data[start:start + CHUNK]).decode()
            first = f"[ ! -d {goal} ] || exit 21\nmkdir -p -- \"$(dirname -- {goal})\" || exit 22\ntrue > {side} || exit 22\n"
            last = f"mv -f -- {side} {goal} || exit 22\n"
            result = self._send(
                (first if start == 0 else "")
                + f"base64 -d >> {side} <<'AGENCUTION' || exit 22\n{part}\nAGENCUTION\n"
                + (last if start + CHUNK >= len(data) else ""),
                f"upload {path} bytes {start} to {min(start + CHUNK, len(data))} of {len(data)}")
            if result.exit_code != 0:
                return self._error(result)
        return None

    def _get(self, path: str, data: bytearray) -> str | None:
        # Sample: Read 1500000 bytes in 3 parts. A folder gives is_directory.
        name = shlex.quote(path)
        size = self._send(
            f"[ ! -d {name} ] || exit 21\n[ -f {name} ] || exit 23\n[ -r {name} ] || exit 22\nwc -c < {name}",
            f"size of {path}")
        if size.exit_code != 0:
            return self._error(size)
        total = int(size.output)
        if total > self._most:
            return f"The file has more than {self._most} bytes"
        while len(data) < total:
            number = len(data) // CHUNK
            part = self._send(
                f"dd if={name} bs={CHUNK} skip={number} count=1 2>/dev/null | base64 | tr -d '\\n'",
                f"download {path} part {number + 1}")
            try:
                got = base64.b64decode(part.output, validate=True)
            except binascii.Error:
                got = b""
            if part.exit_code != 0 or len(got) != min(CHUNK, total - len(data)):
                return "The file changed during the download"
            data += got
        return None

    def close(self, findings: list[dict[str, Any]] | None = None) -> str:
        # Sample: Close with one FACT from rules.txt. The controller checks it. Return DESTROYED.
        # Sample: Close without findings. Keep the manifest of the agent. If it has none, submit the files only.
        try:
            if findings is None and self._send(f"[ -e {MANIFEST} ]", "look for the manifest").exit_code == 0:
                return self._session.close()
            error = self._put(MANIFEST, json.dumps({"findings": findings or []}).encode())
        except SessionEndedError:
            return self._session.close()
        except CommandRefusedError as refused:
            error = str(refused)
        if error:
            self._session.abort()
            raise RuntimeError("The manifest cannot be written: " + error)
        return self._session.close()
