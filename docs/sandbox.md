# Box safety and its limits

`agencution.tools` checks calls inside one process. It does not isolate Python code. Run code that you do not trust in a box.

## What a box enforces

- User 65534, a read-only root disk, no Linux capabilities and no new privileges.
- Limits for CPU, memory, processes, time, log size and output size.
- A read-only copy of the input at `/in`. Its digest is checked before the start.
- No network by default. With `allow_hosts`, one proxy permits only the listed `name:port` values.
- The proxy refuses private addresses, unless the operator lists the host in `private_hosts`.
- Damaged output puts the box on HOLD or ends it. It does not stop the other boxes.
- No Docker socket and no store password in the box.
- A secret check of all output. A match puts the box on HOLD.

## Limits

- Docker shares the host kernel. A kernel fault can break the isolation. Use a virtual machine for hostile code.
- The secret check finds common forms only. It does not find all private data.
- A test box runs the code that it tests. Hostile code in that box can write a false test result. A person must review the change before the merge.
- A listed host can receive data. List only hosts that you trust.
- The dashboard listens on this computer only. Use a TLS proxy for access from another computer.
- Each controller has its own limit of active boxes. The limit is not shared.
- Controllers on different hosts need the same staging folder to recover a box of another host.
