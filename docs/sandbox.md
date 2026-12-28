# Box safety and its limits

`agencution.tools` checks calls inside one process. It does not isolate Python code. Run code that you do not trust in a box.

## What a box enforces

- User 65534, a read-only root disk, no Linux capabilities and no new privileges.
- Limits for CPU, memory, processes, time, log size and output size.
- A read-only copy of the input at `/in`. Its digest is checked before the start.
- No network by default. With `allow_hosts`, one proxy permits only the listed `name:port` values.
- The proxy refuses private addresses, unless the operator lists the host in `private_hosts`.
- Damaged output puts the box on HOLD or ends it. It does not stop the other boxes.
- The output of a HOLD box stays on its host. Another host leaves the box alone for the hold time (24 hours) and 10 more minutes. Then it marks the box `LOST` with the reason `HOLD_HOST_LOST`. SQLite and file stores permit one host only. There, a HOLD box without output becomes `LOST` at once.
- No Docker socket, no store password and no model key in the box.
- With `model_usd`, the box reaches one model through the gateway, up to its cost limit. See [delivery](delivery.md).
- A secret check of all output. A match puts the box on HOLD.

## Limits

- Docker shares the host kernel. A kernel fault can break the isolation. Use a virtual machine for hostile code.
- To use gVisor, install it and set `container_runtime = "runsc"` in `[runtime]`. If it is absent, the box does not start. One CI job runs the box, network, gateway and agent tests in gVisor.
- One namespace must have one store. The default namespace comes from the path of the staging folder. If you set `namespace`, use another value for each project.
- The secret check finds common forms only. It does not find all private data.
- A test box runs the code that it tests. Hostile code in that box can write a false test result. A person must review the change before the merge.
- A listed host can receive data. List only hosts that you trust. One server can also hold other sites.
- The dashboard listens on this computer only. Use a TLS proxy for access from another computer.
- The log end of a failed box is visible to users with the role `operator` or `restricted`.
- Each controller has its own limit of active boxes. The limit is not shared.
- Controllers on different hosts need the same staging folder to recover a box of another host.

## Rules for delivery

- A change cannot touch a protected path. The check compares the two file trees and ignores letter case.
- The default protected paths are `.github`, `CODEOWNERS`, `docs/CODEOWNERS`, and each `.gitattributes` and `.gitmodules` file. An entry `**/name` protects that file name in each folder.
- A change cannot have names that Windows or macOS can read as another name, such as `GITHUB~1`.
- Agencution uses the Git settings of its host. Do not let untrusted persons change them. Also use the branch rules of your Git server.
- `deleted.txt` in the change folder lists the files to delete. It is a reserved name.
- The flow keeps the ticket text of the first run. A later edit of the ticket has no effect on that run. The text is a file in the artifact folder, and `args_digest` of the first event refers to it. Keep that file.
- If a box does not start, or its controller stops, the flow returns `WAITING`. A later `advance` starts a new box after 30 seconds. The wait doubles each time. After 5 attempts, the flow returns `FAILED`. To continue, set a larger `max_starts`.
- If a person adds a commit to the pull request branch, the flow stops with `BRANCH_CHANGED`. It does not overwrite the commit.
- If the main branch and the change both change one file, the merged commit needs a second approval.
- A user without the role `restricted` sees no file names and no notes of a box that has a restricted finding.

## Cleanup

- `recover` destroys boxes that have no active record. It also removes staging folders of ended boxes and stopped copies after 24 hours.
- If one read cannot return all active records, `recover` destroys nothing without a record.
