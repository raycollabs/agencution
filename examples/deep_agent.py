from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from deepagents import create_deep_agent

from agencution.adapters.deepagents import AgencutionSandbox
from agencution.boxes import Actor, BoxSpec, Controller, DockerRuntime, FolderArtifacts, Policy
from agencution.stores import open_store

PROMPT = (
    "The project is in /in and you cannot change it. Copy it to /work. Correct the defect there. "
    "Run the tests. Copy each changed file to /out."
)


def correct(controller: Controller, project: Path, task: str, model: Any) -> tuple[str, str]:
    # Sample: Give ledger.py and "The refund posts two times". Return E-1 and DESTROYED. /out/ledger.py is stored.
    spec = BoxSpec(image="python:3.13.7-slim-bookworm", command=(), session=True, seconds=900, work_mb=200)
    row = controller.request(tenant="demo", kind="work", goal=task, spec=spec, source=project,
                             actor=Actor("deep-agent"))
    box = AgencutionSandbox(controller.open(row))
    with box:
        agent = create_deep_agent(model=model, backend=box.backend(), system_prompt=PROMPT)
        agent.invoke({"messages": [{"role": "user", "content": task}]})
    return row.id, controller.get("demo", row.id).state


if __name__ == "__main__":
    # Sample: Run "python examples/deep_agent.py openai:MODEL project 'The refund posts two times'".
    work = Path("work").resolve()
    work.mkdir(exist_ok=True)
    policy = Policy(auto_run_kinds=frozenset({"work"}))
    store = open_store("sqlite:" + str(work / "demo.db"))
    print(correct(
        Controller(store, FolderArtifacts(work / "artifacts"), DockerRuntime("deep-agent-demo"),
                   work / "staging", policy),
        Path(sys.argv[2]), sys.argv[3], sys.argv[1]))
