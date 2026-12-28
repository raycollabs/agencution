# Agencution

Agencution runs agent work in disposable boxes. A box reads a fixed input, does one job, submits findings and files, and is then destroyed. The findings stay in a store that people and other modules can search.

Status: alpha. No package is released yet.

## What it does

| Part | Job |
|---|---|
| `agencution.turns`, `agencution.tools` | Count turns, stop loops, and check each tool call against a grant. |
| `agencution.boxes` | Run a command in a Docker container with no network by default. |
| `agencution.stores` | Keep records in files, SQLite or PostgreSQL. |
| `agencution.dashboard` | Show boxes. Let an operator approve, stop, add time, accept, refuse and delete with a reason. List failed boxes that have no retry. |
| `agencution.gateway` | Give a box access to one model. Hold the key outside the box and stop at a cost limit. |
| `agencution.delivery` | Move a ticket through fix, test, review, merge test and merge. Connect to Jira and GitHub. |

## Quick start

You need Python 3.11 or later, and Docker with Linux containers.

    docker pull python:3.13.7-slim-bookworm
    pip install -e .
    cd examples/quickstart
    agencution run career cvs --goal "Build a profile"
    agencution search Architect

The first command prints the state `DESTROYED` and the finding IDs. The box is gone, and its findings are in `work/agencution.db`.

Each search result shows its source file and line. To accept or refuse a finding, add a user and start the dashboard:

    agencution user priya
    agencution serve

The first command prints a sign-in token one time. Open the address that the second command prints, and sign in with the token. The dashboard reads the users at its start.

`agencution search` also works while the dashboard runs. With SQLite or files, stop the dashboard before `agencution run`.

To use PostgreSQL, set `store = "postgresql://USER@HOST/DATABASE"` in `agencution.toml`. Then create the tables one time:

    agencution setup

To give an agent three MCP tools, use `agencution serve --mcp`. No MCP tool can approve a box.

## What a box writes

A box writes files to `/out`. One of them is `manifest.json`:

    {"findings": [{"kind": "DEFECT", "title": "Refund posts twice",
      "statement": "Order PAY-101 has two refund rows.",
      "evidence": [{"file": "test.log", "locator": {"line": 42}}]}]}

The controller checks this file and adds the records in one transaction. The box has no database password.

## Documents

- [Automatic delivery with a model](docs/delivery.md)
- [Records and shared table access](docs/records.md)
- [Box safety and its limits](docs/sandbox.md)
- [Session boxes for many commands](docs/sessions.md)
- [Deep Agents in a box](docs/deepagents.md)
- [Turn and tool contracts](docs/design.md)
- [Tests](docs/testing/boxes.md)
- [Benchmark](docs/benchmark.md)
- [Security](SECURITY.md)

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
