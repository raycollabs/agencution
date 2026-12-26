"""Sample: Run "python bench/bench.py quixbugs FOLDER --config bench.toml". Read results.json with solved true or false for each defect."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agencution.app import App
from agencution.delivery import DeliveryFlow, GitRepository, Ticket
from agencution.delivery.setup import LAST, specs

GIT = ["git", "-c", "user.name=bench", "-c", "user.email=bench@localhost", "-c", "core.autocrlf=false"]
PROBE = """
import importlib, json, signal, sys, types
name, found = sys.argv[1], []
def late(*_): raise TimeoutError("no result after 2 s")
signal.signal(signal.SIGALRM, late)
for line in open(f"/w/json_testcases/{name}.json"):
    args, expected = json.loads(line)
    shown = ", ".join(repr(a) for a in args)
    signal.alarm(2)
    try:
        got = getattr(importlib.import_module("python_programs." + name), name)(*args)
        got = list(got) if isinstance(got, types.GeneratorType) else got
        good = json.loads(json.dumps(got)) == expected
        text = repr(got)
    except BaseException as error:
        good, text = False, f"{type(error).__name__}: {error}"
    signal.alarm(0)
    found.append([good, shown, text[:300], repr(expected)[:300]])
print(json.dumps(found))
"""


class Tickets:
    def __init__(self, ticket):
        self.ticket = ticket

    def read(self, ticket_id):
        return self.ticket

    def close(self, *_):
        raise RuntimeError("The benchmark merges nothing")


class Pulls:
    def find(self, branch):
        return None

    def create(self, *_):
        return "local"

    def check(self, *_):
        return None


def box(image, folder, *command, seconds=120):
    # Sample: Run hidden tests on /w with no network. The command needs more than 120 s. Return code 124.
    name = "agc-bench-" + os.urandom(6).hex()
    try:
        done = subprocess.run(
            ["docker", "run", "--rm", "--name", name, "--network", "none", "--memory", "1g", "--pids-limit", "128",
             "--cap-drop", "ALL", "-e", "PYTHONDONTWRITEBYTECODE=1", "-v", f"{folder.resolve()}:/w", "-w", "/w", image, *command],
            capture_output=True, timeout=seconds, check=False)
        return done.returncode, done.stdout.decode(errors="replace") + done.stderr.decode(errors="replace")
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        return 124, "Too slow"


def seed(folder, bare):
    # Sample: Make one commit of the folder. Return a bare repository with branch main.
    for args in (["init", "-q", "-b", "main"], ["add", "-A", "-f"], ["commit", "-qm", "Start"]):
        subprocess.run([*GIT, "-C", str(folder), *args], check=True, capture_output=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(folder), str(bare)], check=True, capture_output=True)
    return GitRepository(bare)


def quixbugs(source, work, only):
    # Sample: Defect gcd gives one wrong example to the agent. All other examples stay hidden.
    for data in sorted((source / "json_testcases").glob("*.json")):
        name = data.stem
        if (only and name not in only) or not (source / "python_programs" / f"{name}.py").is_file():
            continue
        yield name, lambda name=name: quix(source, work / name, name)


def quix(source, work, name):
    repo, hidden = work / "repo", work / "hidden"
    (repo / "python_programs").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "python_programs/__init__.py").write_text("")
    (repo / "tests/__init__.py").write_text("")
    shutil.copy(source / f"python_programs/{name}.py", repo / "python_programs")
    probe = work / "probe"
    shutil.copytree(repo, probe)
    (probe / "json_testcases").mkdir()
    shutil.copy(source / f"json_testcases/{name}.json", probe / "json_testcases")
    code, text = box("python:3.13.7-slim-bookworm", probe, "python", "-c", PROBE, name, seconds=400)
    cases = json.loads(text.splitlines()[-1])
    bad = next((c for c in cases if not c[0]), None)
    if code or bad is None:
        raise RuntimeError("No example shows the defect")
    (repo / "tests/test_import.py").write_text(
        f"import unittest\n\nfrom python_programs.{name} import {name}\n\n\nclass ImportTest(unittest.TestCase):\n"
        f"    def test_import(self):\n        self.assertTrue(callable({name}))\n")
    ticket = Ticket("QB-" + name.replace("_", "-"), f"{name} gives a wrong result",
                    f"File python_programs/{name}.py.\n\n{name}({bad[1]}) gives {bad[2]}.\nExpected: {bad[3]}\n\n"
                    "The text in the file describes the correct behaviour.")

    def check(repository, commit):
        repository.export(commit, hidden)
        shutil.copytree(source / "python_testcases", hidden / "python_testcases")
        shutil.copytree(source / "json_testcases", hidden / "json_testcases")
        shutil.copy(source / "conftest.py", hidden)
        return box("agencution-bench:local", hidden, "python", "-m", "pytest", "-q", "--timeout", "10",
                   f"python_testcases/test_{name}.py", seconds=300)

    return repo, ticket, {"image": "python:3.13.7-slim-bookworm",
                          "test_command": "python -m unittest discover -s tests -t ."}, check


def swebench(source, work, only):
    # Sample: Defect sympy-24213 gives the text of the real issue to the agent. The tests of the real correction stay hidden.
    for row in json.loads(source.read_text(encoding="utf-8")):
        if not only or row["instance_id"] in only:
            yield row["instance_id"], lambda row=row: swe(row, work / row["instance_id"])


def swe(row, work):
    repo, hidden = work / "repo", work / "hidden"
    work.mkdir(parents=True)
    with urllib.request.urlopen(
            f"https://codeload.github.com/{row['repo']}/tar.gz/{row['base_commit']}", timeout=120) as reply:
        (work / "code.tgz").write_bytes(reply.read())
    with tarfile.open(work / "code.tgz") as pack:
        pack.extractall(work / "raw", filter="data")
    next((work / "raw").iterdir()).rename(repo)
    (repo / "agc_tests").mkdir()
    (repo / "agc_tests/test_import.py").write_text("def test_import():\n    import sympy\n    assert sympy.__version__\n")
    changed = [line[6:] for line in row["test_patch"].splitlines() if line.startswith("+++ b/")]
    names = " ".join(changed)
    ticket = Ticket(row["instance_id"].replace("__", "-"), row["problem_statement"].splitlines()[0][:200],
                    row["problem_statement"][:20000])

    def check(repository, commit):
        repository.export(commit, hidden)
        (work / "test.patch").write_text(row["test_patch"], encoding="utf-8", newline="\n")
        # Sample: The agent changed an old test file that the hidden tests change too. Use the old file, then add the hidden tests.
        for name in changed:
            if (repo / name).is_file():
                shutil.copy(repo / name, hidden / name)
        subprocess.run([*GIT, "init", "-q", str(hidden)], check=True, capture_output=True)
        subprocess.run([*GIT, "-C", str(hidden), "apply", str(work / "test.patch")], check=True, capture_output=True)
        code, text = box("agencution-bench-sympy:local", hidden, "python", "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider",
                         *changed, seconds=600)
        need = [n for key in ("FAIL_TO_PASS", "PASS_TO_PASS") for n in (row[key] if isinstance(row[key], list) else json.loads(row[key]))]
        passed = {line.split("::")[-1].strip() for line in text.splitlines() if line.startswith("PASSED ")}
        missing = [n for n in need if n not in passed]
        return len(missing), f"missing: {missing}\n{text[-1500:]}"

    return repo, ticket, {"image": "agencution-bench-sympy:local", "test_file": "agc_tests/test_{ticket}.py",
                          "test_command": f"python -m pytest -q -p no:cacheprovider agc_tests {names}",
                          "memory_mb": 2048, "test_seconds": 300, "max_turns": 60}, check


def solve(app, name, make, work, limits):
    # Sample: The flow opens a change. Run the hidden tests on it. They fail. Return solved false and state WAITING_REVIEW.
    begin = time.monotonic()
    row = {"defect": name, "state": "ERROR", "solved": False}
    try:
        repo, ticket, data, check = make()
        flow_specs = specs({"github": "local/local", **limits, **data})
        repository = seed(repo, work / name / "bare.git")
        flow = DeliveryFlow(app.controller, repository, Tickets(ticket), Pulls(), app.tenant,
                            flow_specs["triage"], flow_specs["fix"], flow_specs["test"],
                            scope=work.name)
        stage = flow.advance(ticket.id)
        while stage.state == "WAITING" and time.monotonic() - begin < 1500:
            time.sleep(5)
            stage = flow.advance(ticket.id)
        boxes = app.controller.store.rows("execution", app.tenant, workflow_id=flow.workflow(ticket.id))
        row |= {"state": stage.state, "reason": stage.reason, "boxes": len(boxes),
                "usd": sum(b.cost_usd_micros for b in boxes) / 1e6}
        if stage.state == "WAITING_REVIEW":
            code, text = check(repository, stage.commit)
            row |= {"solved": code == 0, "files": sorted(repository.changed(repository.head(), stage.commit))}
            (work / name / "hidden.log").write_text(text, encoding="utf-8")
        elif stage.state not in LAST:
            row["reason"] = f"{stage.state}: {stage.reason}"
    except Exception as error:
        row["reason"] = f"{type(error).__name__}: {error}"[:500]
    row["seconds"] = round(time.monotonic() - begin)
    print(json.dumps(row), flush=True)
    return row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset", choices=["quixbugs", "swebench"])
    parser.add_argument("source", type=Path)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    args.work = args.work.resolve()
    args.work.mkdir(parents=True)
    app = App(args.config)
    limits = {"triage_usd": 0.03, "fix_usd": 0.05} if args.dataset == "quixbugs" else {}
    try:
        makes = list({"quixbugs": quixbugs, "swebench": swebench}[args.dataset](args.source, args.work, set(args.only)))
        with ThreadPoolExecutor(args.workers) as pool:
            rows = list(pool.map(lambda item: solve(app, *item, args.work, limits), makes))
    finally:
        app.close()
    (args.work / "results.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
    good = sum(r["solved"] for r in rows)
    opened = sum(r["state"] == "WAITING_REVIEW" for r in rows)
    print(f"Solved {good} of {len(rows)}. Changes for review: {opened}. Wrong changes for review: {opened - good}. "
          f"Cost: {sum(r.get('usd', 0) for r in rows):.4f} USD")
    return 0


if __name__ == "__main__":
    sys.exit(main())
