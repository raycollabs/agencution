import argparse
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "agencution-ci-local"
SUBNET = "10.213.47.0/24"

DOCKERFILE = r"""
FROM ubuntu:24.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates curl docker.io docker-buildx git gnupg iptables sudo && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.9.7 /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/python
RUN uv python install 3.11 3.13 && useradd -m -u 1001 -s /bin/bash -G docker runner \
    && echo "runner ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/runner
RUN printf '%s\n' '#!/bin/bash' 'set -e' \
    'if [ "$1 $2" != "restart docker" ]; then echo "systemctl: only restart docker works here" >&2; exit 1; fi' \
    'if [ -f /run/docker.pid ]; then P=$(cat /run/docker.pid); kill "$P"; while kill -0 "$P" 2>/dev/null; do sleep 0.2; done; fi' \
    'setsid dockerd > /var/log/dockerd.log 2>&1 < /dev/null &' \
    'for i in $(seq 120); do docker info > /dev/null 2>&1 && exit 0; sleep 0.5; done' \
    'tail -n 30 /var/log/dockerd.log >&2; exit 1' > /usr/local/bin/systemctl && chmod +x /usr/local/bin/systemctl
CMD ["sleep", "infinity"]
"""

BOOT = """set -e
mkdir -p /sys/fs/cgroup/init
xargs -rn1 < /sys/fs/cgroup/cgroup.procs > /sys/fs/cgroup/init/cgroup.procs 2>/dev/null || true
sed -e 's/ / +/g' -e 's/^/+/' < /sys/fs/cgroup/cgroup.controllers > /sys/fs/cgroup/cgroup.subtree_control
systemctl restart docker
"""


def call(*args, **options):
    return subprocess.run(args, check=True, text=True, capture_output=True, **options).stdout.strip()


def fill(text, matrix):
    # Sample: Give "pytest ${{ matrix.part }}" and part "tests/boxes". Get "pytest tests/boxes".
    text = re.sub(r"\$\{\{\s*matrix\.(\w+)\s*\}\}", lambda found: str(matrix[found[1]]), str(text))
    if "${{" in text:
        raise SystemExit(f"This expression has no local value: {text}")
    return text


def plan(workflow):
    # Sample: Job linux has 2 Python versions and 3 parts. Get 6 jobs, from linux-1 to linux-6.
    jobs = []
    for name, job in workflow["jobs"].items():
        axes = job.get("strategy", {}).get("matrix", {})
        for number, values in enumerate(itertools.product(*axes.values()), 1):
            matrix = dict(zip(axes, values, strict=True))
            steps, python, depth = [], None, 1
            for step in job["steps"]:
                action = step.get("uses", "").split("@")[0]
                given = step.get("with", {})
                if action == "actions/checkout":
                    depth = given.get("fetch-depth", 1)
                elif action == "actions/setup-python":
                    python = fill(given["python-version"], matrix)
                elif action or set(step) - {"name", "run"}:
                    raise SystemExit(f"Job {name} has a step that cannot run here: {step}")
                else:
                    steps.append(fill(step["run"], matrix))
            jobs.append({
                "name": f"{name}-{number}" if axes else name,
                "about": " ".join(str(value) for value in values),
                "windows": job["runs-on"].startswith("windows"),
                "env": {key: fill(value, matrix) for key, value in job.get("env", {}).items()},
                "seconds": job["timeout-minutes"] * 60,
                "python": python, "depth": depth, "steps": steps,
            })
    return jobs


def run_steps(job, log, start):
    # Sample: Step 3 ends with code 1. Do not start step 4. Return "failed: <step 3>".
    end = time.monotonic() + job["seconds"]
    for step in job["steps"]:
        log.write(f"\n##### {step}\n")
        log.flush()
        try:
            code = start(step, log, max(1, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            return f"time limit: {step.splitlines()[0]}"
        if code:
            return f"failed: {step.splitlines()[0]}"
    return ""


def run_linux(job, bundle, log, scope):
    box = f"{scope}-{job['name']}"
    call("docker", "run", "-d", "--init", "--privileged", "--name", box, "--network", scope, "--memory", "5g",
         "-v", f"{box}:/var/lib/docker", IMAGE)
    try:
        call("docker", "exec", box, "bash", "-c", BOOT)
        call("docker", "cp", str(bundle), f"{box}:/source.bundle")
        depth = f"--depth {job['depth']}" if job["depth"] else ""
        call("docker", "exec", "-u", "runner", "-w", "/home/runner", box, "bash", "-ec",
             f"git clone -q --bare /source.bundle source.git; git clone -q {depth} file:///home/runner/source.git work;"
             f"uv venv -q --seed -p {job['python']} venv")
        values = {"CI": "true", "HOME": "/home/runner", "VIRTUAL_ENV": "/home/runner/venv", **job["env"],
                  "PATH": "/home/runner/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
        options = [part for key, value in values.items() for part in ("-e", f"{key}={value}")]

        def start(step, log, seconds):
            command = ["docker", "exec", "-u", "runner", "-w", "/home/runner/work", *options, box, "bash", "-ec", step]
            return subprocess.run(command, stdout=log, stderr=log, timeout=seconds).returncode

        return run_steps(job, log, start)
    finally:
        subprocess.run(["docker", "rm", "-f", box], capture_output=True)
        subprocess.run(["docker", "volume", "rm", box], capture_output=True)


def run_windows(job, bundle, log, folder):
    if os.name != "nt":
        return "not run: this job needs Windows"
    home = folder / job["name"]
    home.mkdir()
    keep = ("SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "PROGRAMFILES", "PROGRAMDATA", "WINDIR", "NUMBER_OF_PROCESSORS")
    values = {key: os.environ[key] for key in keep if key in os.environ}
    values |= {"CI": "true", "TEMP": str(home), "TMP": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home),
               "APPDATA": str(home), "PIP_CACHE_DIR": str(home / "pip"), "VIRTUAL_ENV": str(home / "venv"), **job["env"],
               "PATH": os.pathsep.join([str(home / "venv" / "Scripts"), os.environ["PATH"]])}
    call("git", "clone", "-q", str(bundle), str(home / "work"))
    call("uv", "venv", "-q", "--seed", "-p", job["python"], str(home / "venv"))

    def start(step, log, seconds):
        command = ["powershell", "-NoProfile", "-Command", f"$ErrorActionPreference='Stop'; {step}; exit $LASTEXITCODE"]
        return subprocess.run(command, stdout=log, stderr=log, timeout=seconds, cwd=home / "work", env=values).returncode

    return run_steps(job, log, start)


def main():
    parser = argparse.ArgumentParser(description="Run the jobs of .github/workflows/ci.yml on this computer.")
    parser.add_argument("jobs", nargs="*", help="job names, for example check linux-2 (default: all)")
    parser.add_argument("--ref", default="HEAD", help="the commit to test")
    parser.add_argument("--repo", type=Path, default=ROOT, help="the repository to test")
    parser.add_argument("--work", type=Path, default=Path(tempfile.gettempdir()), help="folder for logs and clones")
    parser.add_argument("--at-once", type=int, default=2, help="jobs that run at the same time")
    parser.add_argument("--list", action="store_true", help="show the jobs and stop")
    options = parser.parse_args()

    commit = call("git", "rev-parse", f"{options.ref}^{{commit}}", cwd=options.repo)
    jobs = plan(yaml.safe_load(call("git", "show", f"{commit}:.github/workflows/ci.yml", cwd=options.repo)))
    if unknown := set(options.jobs) - {job["name"] for job in jobs}:
        raise SystemExit(f"Unknown jobs: {', '.join(sorted(unknown))}")
    jobs = [job for job in jobs if not options.jobs or job["name"] in options.jobs]
    if options.list:
        for job in jobs:
            print(f"{job['name']:10} python {job['python']}  {job['about']}")
        return 0

    scope = f"agc-ci-{uuid.uuid4().hex[:6]}"
    folder = options.work.resolve() / scope
    folder.mkdir(parents=True)
    bundle = folder / "source.bundle"
    call("git", "clone", "-q", "--bare", "--no-local", str(options.repo.resolve()), str(folder / "source.git"))
    call("git", "update-ref", "--no-deref", "HEAD", commit, cwd=folder / "source.git")
    call("git", "bundle", "create", str(bundle), "HEAD", cwd=folder / "source.git")
    linux = any(not job["windows"] for job in jobs)
    if linux:
        subprocess.run(["docker", "build", "-q", "-t", IMAGE, "-"], input=DOCKERFILE, text=True, check=True)
        call("docker", "network", "create", "--subnet", SUBNET, scope)
    print(f"commit {commit[:7]}, logs in {folder}", flush=True)

    def run(job):
        began = time.monotonic()
        path = folder / f"{job['name']}.log"
        with path.open("w", encoding="utf-8") as log:
            try:
                fault = run_windows(job, bundle, log, folder) if job["windows"] else run_linux(job, bundle, log, scope)
            except subprocess.CalledProcessError as error:
                log.write(f"\n{error}\n{error.stderr}\n")
                fault = f"the job did not start: {(error.stderr or '').strip()[-200:]}"
        counts = re.findall(r"^=*\s*(\d+ (?:passed|failed|skipped).*?)\s*=*$", path.read_text("utf-8", "replace"), re.M)
        result = "FAIL" if fault else "pass"
        print(f"{result}  {job['name']:10} {time.monotonic() - began:5.0f}s  {fault or (counts or [''])[-1]}", flush=True)
        return not fault

    try:
        with ThreadPoolExecutor(options.at_once) as pool:
            passed = list(pool.map(run, jobs))
    finally:
        if linux:
            subprocess.run(["docker", "network", "rm", scope], capture_output=True)
        shutil.rmtree(folder / "source.git", ignore_errors=True)
    print(f"{sum(passed)} of {len(passed)} jobs passed on commit {commit[:7]}")
    return 0 if all(passed) else 1


if __name__ == "__main__":
    sys.exit(main())
