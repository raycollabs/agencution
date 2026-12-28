# Deep Agents adapter

[Deep Agents](https://docs.langchain.com/oss/python/deepagents/sandboxes) is an agent library from LangChain. With this adapter, a Deep Agent works in an Agencution [session box](sessions.md). It keeps its normal file tools and its `execute` tool.

```bash
pip install "agencution[deepagents]"
```

```python
with AgencutionSandbox(controller.open(row)) as box:
    agent = create_deep_agent(model=model, backend=box.backend())
    agent.invoke({"messages": [{"role": "user", "content": "Correct the refund defect"}]})
```

`examples/deep_agent.py` is a full example. The core of Agencution does not need LangChain. CI tests versions 0.7.38 and 0.7.58.

## Where each part runs

- The agent and its model key stay on your computer. Only commands and files enter the box.
- The box has no network, no key and a read-only copy of the project in `/in`. The agent works in `/work` and puts results in `/out`.
- At the end of the block, the controller checks `/out`, stores the files and findings, and destroys the box. If the agent raises an error, nothing is submitted.
- `box.backend()` puts large tool results in `/tmp/agent` in the box. If you give `box` itself to the agent, these results stay in the model context and each later call costs more.

## Findings

- `box.close(findings)` stores the findings that your code gives. The form is the same as in `manifest.json`.
- Without findings, the adapter keeps the `/out/manifest.json` of the agent.
- If the agent wrote no manifest, only the files are stored.

## Results

| Event | What the agent gets |
|---|---|
| A command is too slow | Exit code 124 and a clear text. The box continues. |
| Too many commands | Exit code 126. |
| The box ended | `SessionEndedError`. The agent run stops, so it makes no more model calls. |
| A path has `..` or is not absolute | `invalid_path` |

## Limits

- The Agencution gateway does not count the model cost of the agent by default, because the model calls do not come from the box. Set a limit at your model supplier. `bench/deep.py` shows how to send the calls through the gateway, so that the cost limits of Agencution apply.
- If LangSmith tracing is on, LangChain sends the prompts and results to LangSmith. Agencution does not control this.
- The path check finds mistakes. It is not the isolation. A command can change each file that the box user can change.
- One file can have 50 MB. Large files move in parts, and each part counts as one command.
- The image needs `python3`, `sh`, `base64` and `dd`. The file tools of Deep Agents use Python.
- `session.jsonl` hides known secret forms, also in base64 text. It cannot find a secret that has another encoding.
