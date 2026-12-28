# Session boxes

A normal box runs one command and ends. A session box stays open and runs many commands. Use it for an agent that works in steps.

```python
spec = BoxSpec(image="python:3.13.7-slim-bookworm", command=(), session=True, seconds=600, work_mb=200)
row = controller.request(tenant="oil", kind="work", goal="Find the lot size",
                         spec=spec, source=folder, actor=Actor("agent-7"))
with controller.open(row) as box:
    result = box.command("grep lot_size /in/rules.txt", seconds=20)
    print(result.exit_code, result.reason, result.output)
    box.command("python /in/report.py")
```

The box is approved first, as for a normal box. At the end of the block, the controller checks the files in `/out`, stores the findings and destroys the box. The box must write `/out/manifest.json` before the end. If the block raises an error, the box ends as `FAILED` and nothing is submitted.

## Results of a command

| `reason` | Meaning | The session |
|---|---|---|
| `None` | The command ended. Read `exit_code`. | Continues |
| `TIME_LIMIT` | The command used all of its time. All programs of the box user were stopped. | Continues |
| `STOPPED` | The box used all of its time. | Ends |
| `BOX_STOPPED` | The box is gone. | Ends |

`SessionEndedError` shows that the box ended, for example because a person stopped it. `CommandRefusedError` shows that the command is not permitted. The session then continues.

## Rules

- One thread owns the box. Commands from many callers run one after the other.
- Before each command, the controller checks that it still owns the box. An old controller cannot send a command.
- `seconds` of the box includes the time between commands. A person can add time in the dashboard.
- A command can have 1,000,000 bytes. The result keeps the first 1,000,000 bytes of the output and sets `truncated`.
- The policy value `max_commands` limits one session. The default is 1000.
- A command starts in `/work` if `work_mb` is set, and in `/tmp` if not. `/work` uses the memory limit of the box.
- Files stay between commands. Variables and the current folder do not.
- The image needs `sh`, `mktemp`, `cat`, `sleep` and `tar`.
- `label` replaces the command text and the output in the record. The adapter uses it for file parts.
- A worker does not take a session box. Only `controller.open` starts it.

## Record

Each command adds one `COMMAND` event with its result, its time and two digests. The command text is not in the event. The controller writes it to the file `session.jsonl` of the submission, with the end of the output. Known secret forms are replaced. A delete of the box also removes this file. The name `session.jsonl` is reserved.

A session that fails or that a person stops has no `session.jsonl`. The last event of a failed session keeps the last command and the end of its output.
