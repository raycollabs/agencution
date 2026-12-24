from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from agencution.contracts import (
    PrincipalScope,
    ToolCall,
    ToolEffectKind,
    ToolGrant,
    ToolSpec,
    ToolStatus,
    TurnAction,
    TurnDecision,
    TurnInput,
    TurnLimits,
    TurnState,
    canonical_digest,
)
from agencution.tools import GrantStoreAuthPolicy, ToolExecutor, ToolRegistry
from agencution.turns import decide


@dataclass
class FakeClock:
    step: int = 0

    def now_iso(self) -> str:
        val = f"2026-12-21T12:00:{self.step:02d}Z"
        self.step += 1
        return val


@dataclass
class InMemoryCatalog:
    items: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {"A": {"id": "A", "qty": 10}, "B": {"id": "B", "qty": 5}}
    )
    read_calls: int = 0
    write_calls: int = 0

    def read(self, args: Mapping[str, Any]) -> Mapping[str, Any]:
        self.read_calls += 1
        return dict(self.items[str(args["item"])])

    def write(self, args: Mapping[str, Any]) -> Mapping[str, Any]:
        self.write_calls += 1
        self.items[str(args["item"])]["qty"] = args["qty"]
        return {"updated": args["item"]}


def run_public_demo() -> dict[str, Any]:
    # Read synthetic item A; deny a write to B. Zero credentials, zero network.
    catalog = InMemoryCatalog()
    reg = ToolRegistry()
    reg.register(
        ToolSpec("read_item", "1.0", ToolEffectKind.PURE_READ, frozenset({"item"})),
        catalog.read,
    )
    reg.register(
        ToolSpec("write_item", "1.0", ToolEffectKind.LOCAL_MUTATION, frozenset({"item", "qty"})),
        catalog.write,
    )
    auth = GrantStoreAuthPolicy()
    scope = PrincipalScope("demo-user", "T-DEMO", frozenset({"read_item"}), frozenset({"A"}))
    read_call = ToolCall("c1", "op-read-a", "read_item", "A", {"item": "A"})
    write_call = ToolCall("c2", "op-write-b", "write_item", "B", {"item": "B", "qty": 99})
    auth.issue(
        ToolGrant(
            grant_id="G-READ-A",
            principal_id=scope.principal_id,
            tenant_ref=scope.tenant_ref,
            tool_name="read_item",
            target="A",
            args_digest=canonical_digest({"item": "A"}),
            operation_id="op-read-a",
        )
    )
    executor = ToolExecutor(reg, auth, FakeClock())
    batch = executor.execute_batch(scope, [read_call, write_call])
    return {
        "results": [r.status.value for r in batch.results],
        "reasons": [r.reason_code for r in batch.results],
        "item_a": catalog.items["A"],
        "item_b": catalog.items["B"],
        "read_calls": catalog.read_calls,
        "write_calls": catalog.write_calls,
        "denials": sum(1 for r in batch.results if r.status is ToolStatus.DENIED),
        "events": batch.events,
    }


def run_callback_host_adapter(turns: Sequence[Mapping[str, Any]]) -> list[TurnAction]:
    state = TurnState(run_ref="R-PARITY", remaining_turns=10, remaining_tool_calls=10)
    limits = TurnLimits(max_nudges=2, max_stall_turns=3)
    clock = FakeClock()
    out: list[TurnAction] = []
    for seq, turn in enumerate(turns, start=1):
        dec: TurnDecision = decide(
            TurnInput(
                run_ref="R-PARITY",
                turn_seq=seq,
                reply_text=str(turn.get("reply_text", "")),
                requested_tools=tuple(turn.get("tools", ())),
                observation_digest=turn.get("obs"),
                finish_requested=bool(turn.get("finish", False)),
                state=state,
                limits=limits,
                now_iso=clock.now_iso(),
            )
        )
        out.append(dec.action)
        state = dec.next_state
    return out


def run_scripted_loop_adapter(turns: Sequence[Mapping[str, Any]]) -> list[TurnAction]:
    # Independent loop driver consuming the same TurnInput/TurnDecision contract.
    cursor = 0
    state = TurnState(run_ref="R-PARITY", remaining_turns=10, remaining_tool_calls=10)
    limits = TurnLimits(max_nudges=2, max_stall_turns=3)
    clock = FakeClock()
    decisions: list[TurnAction] = []
    while cursor < len(turns):
        item = turns[cursor]
        cursor += 1
        inp = TurnInput(
            run_ref="R-PARITY",
            turn_seq=cursor,
            reply_text=str(item.get("reply_text", "")),
            requested_tools=tuple(item.get("tools", ())),
            observation_digest=item.get("obs"),
            finish_requested=bool(item.get("finish", False)),
            state=state,
            limits=limits,
            now_iso=clock.now_iso(),
        )
        dec = decide(inp)
        decisions.append(dec.action)
        state = dec.next_state
    return decisions
