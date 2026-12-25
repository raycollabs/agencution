from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Any

from agencution.boxes import BoxSpec, Controller
from agencution.delivery.connect import GitHubPulls, GitHubTickets
from agencution.delivery.flow import PROTECTED, DeliveryFlow, Stage
from agencution.delivery.git import GitRepository

KINDS = ("delivery.triage", "delivery.fix", "delivery.test")
LAST = frozenset({"MERGED", "MERGED_ON_GITHUB", "FAILED", "NOT_REPRODUCED", "FIX_LIMIT", "REFUSED", "DELETED"})
NAMES = frozenset({
    "github", "repository", "main", "label", "token_env", "image", "test_command", "test_file", "test_seconds",
    "box_seconds", "memory_mb", "triage_usd", "fix_usd", "max_fixes", "max_turns", "max_tokens", "poll_seconds",
    "protected",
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
    if path.is_dir():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(
        ["git", "clone", "--quiet", "--bare", f"https://github.com/{github}.git", str(path)],  # noqa: S607
        capture_output=True, timeout=600, check=False,
    )
    if done.returncode:
        raise ValueError("The Git copy failed: " + done.stderr.decode(errors="replace").strip()[-300:])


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
        protected=tuple(data.get("protected", PROTECTED)),
    )


class Deliveries:
    def __init__(self, flow: DeliveryFlow, names: Callable[[], list[str]], seconds: float = 30) -> None:
        # Sample: Read the open tickets each 30 s. Move each one as far as it can go.
        self.flow, self.names, self.seconds = flow, names, seconds
        self.stages: dict[str, Stage] = {}

    def once(self, stop: threading.Event | None = None) -> None:
        # Sample: GH-1 waits for a review and GH-2 is new. Keep GH-1. Start GH-2. A fault of GH-1 does not stop GH-2.
        for name in self.names():
            held = self.stages.get(name)
            if (stop and stop.is_set()) or (held and held.state in LAST):
                continue
            try:
                self.stages[name] = self.flow.advance(name)
            except Exception as error:
                self.stages[name] = Stage("WAITING", reason=f"{type(error).__name__}: {error}"[:300])

    def work(self, stop: threading.Event, tell: Callable[[str], None] = lambda text: None) -> None:
        # Sample: GitHub is not available for 5 minutes. Say it one time. Continue after that.
        said: dict[str, str] = {}
        self.flow.stop = stop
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
