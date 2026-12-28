from __future__ import annotations

import base64
import hashlib
import json
import math
import queue
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from agencution.boxes.docker import CommandResult, OutputRefusedError, RunResult
from agencution.boxes.spec import BoxSpec
from agencution.boxes.submit import SECRETS, redact

if TYPE_CHECKING:
    from agencution.boxes.controller import Controller
    from agencution.records import Execution

TRANSCRIPT = "session.jsonl"
COMMAND_BYTES = 1_000_000
KEPT_TEXT = 10_000
KEPT_OUTPUT = 1_000
ENCODED = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")


def hide(text: str) -> str:
    # Sample: Read a base64 text of "password=hunter2hunter2". Return "[REDACTED]". Keep other base64 texts.
    def check(match: re.Match[str]) -> str:
        found = match[0].rstrip("=")
        raw = base64.b64decode(found[: len(found) // 4 * 4] + ("" if len(found) % 4 < 2 else
                               found[len(found) // 4 * 4:] + "=" * (-len(found) % 4)))
        return "[REDACTED]" if any(p.search(raw) for p in SECRETS) else match[0]

    return redact(ENCODED.sub(check, text))


class SessionEndedError(RuntimeError):
    pass


class CommandRefusedError(ValueError):
    pass


@dataclass(frozen=True)
class _Ask:
    text: str
    seconds: float
    reply: Future[CommandResult]
    label: str | None = None


class Session:
    def __init__(self, controller: Controller, row: Execution) -> None:
        # Sample: Open box E-1. One thread owns the box. Callers send it messages.
        self.id, self._controller, self._row = row.id, controller, row
        self._inbox: queue.Queue[_Ask | RunResult] = queue.Queue()
        self._lock, self._ready = threading.Lock(), threading.Event()
        self._state: str | None = None
        self._lines: list[str] = []
        self._last = ""
        self._thread = threading.Thread(target=self._own, daemon=True)
        self._thread.start()
        self._ready.wait()
        if self._state is not None:
            raise SessionEndedError(self._state)

    def __enter__(self) -> Session:
        return self

    def __exit__(self, kind: object, *_: object) -> None:
        # Sample: The caller raises an error in the block. Abort the box. Do not submit its files.
        if kind is None:
            self.close()
        else:
            self.abort()

    def command(self, text: str, seconds: float = 60, label: str | None = None) -> CommandResult:
        # Sample: Send "echo ok". Return exit code 0 and b"ok\n". Send it after close. Raise SessionEndedError.
        # Sample: Send a file part with the label "upload a.py". Store the label, not the text and the output.
        size = len(text.encode(errors="surrogatepass"))
        if not text.strip() or "\0" in text or size > COMMAND_BYTES:
            raise CommandRefusedError("A command must have 1 to 1000000 bytes and no zero byte")
        if not math.isfinite(seconds) or seconds <= 0:
            raise CommandRefusedError("The time limit is not valid")
        ask = _Ask(text, seconds, Future(), label)
        self._send(ask)
        return ask.reply.result()

    def close(self) -> str:
        # Sample: Close box E-1 two times. Submit its files one time. Return DESTROYED two times.
        return self._finish(RunResult(0, None, b""))

    def abort(self) -> str:
        # Sample: Abort box E-1. Return FAILED with the reason SESSION_ABORTED. Keep no finding.
        return self._finish(RunResult(None, "SESSION_ABORTED", b""))

    def _finish(self, end: RunResult) -> str:
        with suppress(SessionEndedError):
            self._send(end)
        self._thread.join()
        return self._state or "WAITING"

    def _send(self, item: _Ask | RunResult) -> None:
        with self._lock:
            if self._state is not None:
                raise SessionEndedError(self._state)
            self._inbox.put(item)

    def _own(self) -> None:
        # Sample: Box E-1 ends while two callers wait. Each caller gets SessionEndedError.
        state = "WAITING"
        try:
            state = self._controller.execute(self._row, self)
        finally:
            with self._lock:
                self._state = state
                while not self._inbox.empty():
                    item = self._inbox.get()
                    if isinstance(item, _Ask):
                        item.reply.set_exception(SessionEndedError(state))
            self._ready.set()

    def serve(
        self, name: str, spec: BoxSpec, stop: threading.Event, extra: Callable[[], int]
    ) -> RunResult:
        # Sample: Open E-1 with a limit of 5 s and send nothing. Return the reason DEADLINE after 5 s.
        end = time.monotonic() + spec.seconds
        self._ready.set()

        def reason() -> str | None:
            if stop.is_set():
                return "CANCELLED"
            return "DEADLINE" if time.monotonic() > end + extra() else None

        while not (why := reason()):
            try:
                item = self._inbox.get(timeout=0.05)
            except queue.Empty:
                continue
            if isinstance(item, RunResult):
                return RunResult(item.exit_code, item.reason, self._last.encode())
            try:
                result = self._command(name, item, lambda: reason() is not None)
            except CommandRefusedError as error:
                item.reply.set_exception(error)
                continue
            except BaseException:
                item.reply.set_exception(SessionEndedError("The controller cannot continue this box"))
                raise
            item.reply.set_result(result)
            if result.reason == "BOX_STOPPED":
                return RunResult(None, "BOX_STOPPED", self._last.encode())
        return RunResult(None, why, self._last.encode())

    def _command(self, name: str, ask: _Ask, over: Callable[[], bool]) -> CommandResult:
        # Sample: Run "ls". Store one COMMAND event with EXIT_0 and two digests. Keep its text for session.jsonl.
        owner, most = self._controller, self._controller.policy.max_commands
        if len(self._lines) >= most:
            raise CommandRefusedError(f"The policy permits {most} commands in one session")
        owner.keep_lease(self._row)
        begin = time.monotonic()
        result = owner.runtime.command(name, ask.text, ask.seconds, over)
        took = round(time.monotonic() - begin, 3)
        text = hide(ask.text)
        output = hide(result.output.decode(errors="replace"))
        code = result.reason or f"EXIT_{result.exit_code}"
        digests = [hashlib.sha256(t.encode(errors="replace")).hexdigest() for t in (text, output)]
        if ask.label is not None:
            text, output = hide(ask.label), ""
        line = {
            "number": len(self._lines) + 1, "command": text[:KEPT_TEXT], "result": code,
            "seconds": took, "output_end": output[-KEPT_OUTPUT:],
            "command_digest": digests[0], "output_digest": digests[1],
        }
        kept = json.dumps(line)
        if any(p.search(kept.encode()) for p in SECRETS):
            kept = json.dumps({**line, "command": "[REDACTED]", "output_end": "[REDACTED]"})
        self._lines.append(kept)
        self._last = f"$ {text[:200]}\n{output[-600:]}"
        owner.keep_lease(self._row, code, f"{took} s", *digests)
        return result

    def keep(self, folder: Path) -> None:
        # Sample: Write 3 commands to session.jsonl. The box also made session.jsonl. Raise OutputRefusedError.
        try:
            with (folder / TRANSCRIPT).open("x", encoding="utf-8", newline="\n") as handle:
                handle.writelines(line + "\n" for line in self._lines)
        except FileExistsError:
            raise OutputRefusedError("session.jsonl is a reserved name") from None
