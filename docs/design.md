# Turn and tool contract proposal

## Turn controller

Supply a normalized reply, progress evidence, remaining limits, cancellation state, time and a policy revision. The controller returns a decision and the next state. Replaying the same input must produce the same result.

Separate a request to finish from independent verification. A request to read the same unchanged item consumes budget. Repeated claims of progress do not reset the stall limit.

## Tool executor

The host provides the tool registry, caller scope and allowed targets. Validate the tool name, argument schema, target and limits. Check permission again before the handler runs. Process batches in order. Record a reason for each skipped call.

A durable handler owns external operation identity and receipts. If the outcome is unknown, wait for reconciliation. A timeout cannot establish that a remote operation failed. An unavailable handler blocks external writes.

If an external write raises an error, the outcome is unknown. The executor returns `WAIT_RECONCILIATION` and stops the batch. A handler that knows that nothing was sent must raise `AgencutionError` with another code. If the write is complete but its reply is too large or damaged, the status is `OK`, the reason names the problem, and there is no output.

The executor cannot stop a Python handler that runs too long. Set a time limit in the handler, or run the work in a box.

`max_turns` compares with `turn_seq`. `max_tool_calls` compares with `used_tool_calls` in the state. The remaining values in the state also apply.

## Public acceptance examples

| Case | Input | Observable result |
|---|---|---|
| Repeated empty replies | Three empty replies with two nudges allowed | Two nudges, then a stop |
| Allowed read | Read item A in a synthetic catalog | One handler call and the value of A |
| Denied write | Request a change to item B with read access only | No handler call and no change to B |
| Revocation | Revoke a grant between selection and dispatch | No write |
| Uncertain receipt | Lose the response after a remote action | Wait for reconciliation |
| Finish | Return a finish request with no verification | A proposal to finish with no approval |

Use a scripted model and a fixed clock. Run each fixture with a fresh registry. Compare structured outcomes and observable handler counts. Never include raw credentials in traces.
