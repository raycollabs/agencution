from __future__ import annotations

import contextlib
import json
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Any

from agencution.boxes import Actor, BoxSpec, Controller
from agencution.delivery.connect import GitHubPulls, GitHubTickets
from agencution.delivery.flow import PROTECTED, DeliveryFlow, Stage
from agencution.delivery.git import GitRepository
from agencution.stores import StoreConflictError

KINDS = ("delivery.triage", "delivery.fix", "delivery.test")
LAST = frozenset({"MERGED", "MERGED_ON_GITHUB", "FAILED", "NOT_REPRODUCED", "FIX_LIMIT", "REFUSED", "DELETED", "STOPPED", "REOPENED"})
AGAIN = frozenset({"FAILED", "NOT_REPRODUCED", "FIX_LIMIT", "REFUSED", "STOPPED", "REOPENED", "CLOSED"})
PULLED = frozenset({"WAITING_REVIEW", "MERGE_TEST_FAILED", "MERGE_CONFLICT", "BRANCH_CHANGED", "WAITING"})
NAMES = frozenset({
    "github", "repository", "main", "label", "token_env", "image", "test_command", "test_file", "test_seconds",
    "box_seconds", "memory_mb", "triage_usd", "fix_usd", "max_fixes", "max_turns", "max_tokens", "poll_seconds",
    "protected", "max_lines",
})


def specs(data: dict[str, Any]) -> dict[str, BoxSpec]:
    # Sample: Set fix_usd 0.10. The fix box gets a limit of 0.10 USD. The test box gets no model and no network.
    if unknown := set(data) - NAMES:
        raise ValueError("The [delivery] settings have an unknown name: " + ", ".join(sorted(unknown)))
    code = files("agencution.delivery").joinpath("coder.py").read_text(encoding="utf-8")
    settings = json.dumps({
        "test_command": str(data["test_command"]), "test_file": str(data.get("test_file", "tests/test_{ticket}.py")),
        "test_seconds": int(data.get("test_seconds", 300)), "max_turns": int(data.get("max_turns", 40)),
        "max_tokens": int(data.get("max_tokens", 4096)), "max_finishes": 4,
    }, sort_keys=True)
    limits = {"triage": float(data.get("triage_usd", 0.1)), "fix": float(data.get("fix_usd", 0.2)), "test": 0.0}
    if not limits["triage"] or not limits["fix"]:
        raise ValueError("The triage box and the fix box need a cost limit")
    return {role: BoxSpec(
        image=str(data["image"]), command=("python", "-c", code, role, settings),
        seconds=int(data.get("box_seconds", 900)), memory_mb=int(data.get("memory_mb", 1024)), pids=256,
        model_usd=usd,
    ) for role, usd in limits.items()}


def clone(path: Path, github: str) -> None:
    # Sample: The folder work/repo.git is absent. Make a bare copy of acme/pay with the Git login of this computer.
    # Sample: The folder has a copy of acme/pay and the setting is acme/other. Raise ValueError.
    # Sample: The computer stops during the copy. The next start removes the part and copies again.
    if path.is_dir():
        held = subprocess.run(
            ["git", "-C", str(path), "config", "--get", "remote.origin.url"],  # noqa: S607
            capture_output=True, text=True, timeout=60, check=False,
        ).stdout.strip()
        name = re.sub(r"\.git$", "", held.rstrip("/")).lower()
        if not re.search(rf"[/:]{re.escape(github.lower())}$", name):
            raise ValueError(f"The folder {path} is not a copy of {github}. Set another folder in repository")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="clone-", dir=path.parent, ignore_cleanup_errors=True) as part:
        try:
            done = subprocess.run(
                ["git", "clone", "--quiet", "--bare", f"https://github.com/{github}.git", part + "/r"],  # noqa: S607
                capture_output=True, timeout=600, check=False,
            )
        except subprocess.TimeoutExpired:
            raise ValueError("The Git copy needs more than 10 minutes") from None
        if done.returncode:
            raise ValueError("The Git copy failed: " + done.stderr.decode(errors="replace").strip()[-300:])
        Path(part, "r").rename(path)


def github_flow(
    controller: Controller, tenant: str, data: dict[str, Any], repository: Path, token: str,
) -> DeliveryFlow:
    # Sample: Read github "acme/pay". Return a flow for its issues, its pull requests and its main branch.
    name = str(data["github"])
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", name):
        raise ValueError("The setting github needs the form owner/name")
    made = specs(data)
    clone(repository, name)
    return DeliveryFlow(
        controller, GitRepository(repository, str(data.get("main", "main")), "origin"),
        GitHubTickets(name, token, label=str(data.get("label", "agencution"))), GitHubPulls(name, token),
        tenant, made["triage"], made["fix"], made["test"], max_fixes=int(data.get("max_fixes", 3)),
        protected=tuple(data.get("protected", PROTECTED)), scope=name.lower(),
        max_lines=int(data.get("max_lines", 2000)),
    )


class Deliveries:
    def __init__(self, flow: DeliveryFlow, names: Callable[[], list[str]], seconds: float = 30) -> None:
        # Sample: Read the open tickets each 30 s. Move each one as far as it can go.
        self.flow, self.names, self.seconds = flow, names, seconds
        self.stages: dict[str, Stage] = {}
        self.gone: set[str] = set()

    def once(self, stop: threading.Event | None = None) -> None:
        # Sample: GH-1 waits for a review and GH-2 is new. Keep GH-1. Start GH-2. A fault of GH-1 does not stop GH-2.
        # Sample: Priya removes the label of GH-1. Its PR is open. Continue with its check.
        # Sample: GH-3 is merged and leaves the list. Priya opens it again. Read it again.
        listed = self.names()
        for name in self.gone & set(listed):
            self.stages.pop(name, None)
        self.gone = {n for n, s in dict(self.stages).items() if s.state in LAST and n not in listed}
        still = [n for n, s in dict(self.stages).items() if n not in listed and s.pull_request and s.state in PULLED]
        for name in [*listed, *still]:
            held = self.stages.get(name)
            if (stop and stop.is_set()) or (held and held.state in LAST):
                continue
            try:
                self.stages[name] = self.flow.advance(name)
            except Exception as error:
                self.stages[name] = Stage("WAITING", reason=f"{type(error).__name__}: {error}"[:300])

    def again(self, name: str, actor: Actor, note: str) -> None:
        # Sample: GH-7 has the state FIX_LIMIT. Priya gives a reason. The next look starts round 2.
        held = self.stages.get(name)
        if held is None or held.state not in AGAIN:
            raise StoreConflictError("This ticket does not permit a new round now")
        self.flow.again(name, actor, note)
        self.stages[name] = Stage("WAITING", reason="A new round starts")

    def _watch(self, stop: threading.Event) -> None:
        # Sample: The boxes of GH-9 need 10 minutes. Look at main each 30 s in that time.
        while not stop.wait(self.seconds):
            with contextlib.suppress(Exception):
                self.flow.watch()

    def work(self, stop: threading.Event, tell: Callable[[str], None] = lambda text: None) -> None:
        # Sample: GitHub is not available for 5 minutes. Say it one time. Continue after that.
        said: dict[str, str] = {}
        self.flow.stop = stop
        threading.Thread(target=self._watch, args=(stop,), daemon=True).start()
        while not stop.is_set():
            end, told = time.monotonic() + self.seconds, {}
            try:
                self.once(stop)
                told = {n: f"{n} {s.state} {s.pull_request or ''} {s.reason or ''}" for n, s in self.stages.items()}
            except Exception as error:
                told = {"": f"The ticket list is not available: {type(error).__name__}: {error}"[:300]}
            for name, text in told.items():
                if said.get(name) != text:
                    tell("Delivery: " + text.strip())
            said = {**said, **told} if "" in told else told
            stop.wait(max(end - time.monotonic(), 0.05))
