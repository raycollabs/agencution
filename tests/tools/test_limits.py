from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from agencution.contracts import (
    ErrorCode,
    PrincipalScope,
    ToolCall,
    ToolEffectKind,
    ToolGrant,
    ToolSpec,
    ToolStatus,
    canonical_digest,
)
from agencution.tools import GrantStoreAuthPolicy, ToolExecutor, ToolRegistry


class FixedClock:
    def now_iso(self) -> str:
        return "2026-12-22T16:30:00Z"


def _grant(scope: PrincipalScope, call: ToolCall, gid: str) -> ToolGrant:
    return ToolGrant(
        grant_id=gid,
        principal_id=scope.principal_id,
        tenant_ref=scope.tenant_ref,
        tool_name=call.tool_name,
        target=call.target,
        args_digest=canonical_digest(dict(call.arguments)),
        operation_id=call.operation_id,
        policy_version=scope.policy_version,
        active=True,
    )


class G12LimitsTests:
    def test_turn_and_run_budgets(self) -> None:
        # Sample: Set max_batch_calls=2, max_run_calls=3. Run two batches of 2 calls.
        # Sample: Check 3 executed and 1 skipped with BUDGET_EXHAUSTED.
        reg = ToolRegistry()
        reg.register(
            ToolSpec("read_inv", "1.0", ToolEffectKind.PURE_READ, frozenset({"sku"})),
            lambda a: {"sku": a["sku"]},
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-ACME", frozenset({"read_inv"}), frozenset({"INV-9"}))
        calls = [
            ToolCall(f"c{i}", f"op-{i}", "read_inv", "INV-9", {"sku": "INV-9"})
            for i in range(4)
        ]
        for c in calls:
            auth.issue(_grant(scope, c, c.call_id))

        ex = ToolExecutor(reg, auth, FixedClock(), max_batch_calls=2, max_run_calls=3)
        b1 = ex.execute_batch(scope, calls[:2])
        b2 = ex.execute_batch(scope, calls[2:])
        assert [r.status for r in b1.results] == [ToolStatus.OK, ToolStatus.OK]
        assert [(r.status, r.reason_code) for r in b2.results] == [
            (ToolStatus.OK, "OK"),
            (ToolStatus.SKIPPED, ErrorCode.BUDGET_EXHAUSTED.value),
        ]
        assert ex.run_calls == 3

    def test_deadline_and_cancellation(self) -> None:
        # Sample: Start monotonic clock at 10.0, deadline 12.0. Move to 12.5 on call 2.
        # Sample: Check [OK, CANCELLED] with DEADLINE_EXCEEDED.
        now = {"t": 10.0}
        reg = ToolRegistry()

        def read_fn(args: Mapping[str, Any]) -> Mapping[str, Any]:
            now["t"] = 12.5
            return {"id": args["id"]}

        reg.register(
            ToolSpec("read_trade", "1.0", ToolEffectKind.PURE_READ, frozenset({"id"})),
            read_fn,
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-ACME", frozenset({"read_trade"}), frozenset({"TR-1"}))
        c1 = ToolCall("c1", "op-1", "read_trade", "TR-1", {"id": "TR-1"})
        c2 = ToolCall("c2", "op-2", "read_trade", "TR-1", {"id": "TR-1"})
        auth.issue(_grant(scope, c1, "G1"))
        auth.issue(_grant(scope, c2, "G2"))

        ex = ToolExecutor(reg, auth, FixedClock(), monotonic=lambda: now["t"])
        batch = ex.execute_batch(scope, [c1, c2], deadline_monotonic=12.0)
        assert [(r.status, r.reason_code) for r in batch.results] == [
            (ToolStatus.OK, "OK"),
            (ToolStatus.CANCELLED, ErrorCode.DEADLINE_EXCEEDED.value),
        ]

    def test_duplicate_operation_id_blocked(self) -> None:
        # Sample: Submit two calls sharing op-R31. Check first runs and second is DENIED.
        ran = {"n": 0}
        reg = ToolRegistry()
        reg.register(
            ToolSpec("read_r31", "1.0", ToolEffectKind.PURE_READ, frozenset({"id"})),
            lambda a: (ran.__setitem__("n", ran["n"] + 1) or {"id": a["id"]}),
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-ACME", frozenset({"read_r31"}), frozenset({"R31"}))
        c1 = ToolCall("c1", "op-R31", "read_r31", "R31", {"id": "R31"})
        c2 = ToolCall("c2", "op-R31", "read_r31", "R31", {"id": "R31"})
        auth.issue(_grant(scope, c1, "G1"))

        ex = ToolExecutor(reg, auth, FixedClock())
        batch = ex.execute_batch(scope, [c1, c2])
        assert ran["n"] == 1
        assert [(r.status, r.reason_code) for r in batch.results] == [
            (ToolStatus.OK, "OK"),
            (ToolStatus.DENIED, "DUPLICATE_OPERATION"),
        ]

    def test_strict_mode_stops_on_first_denial_or_error(self) -> None:
        # Sample: Run strict mode on [denied_write, write_order]. Check [DENIED, SKIPPED], 0 writes.
        writes = {"n": 0}
        reg = ToolRegistry()
        reg.register(
            ToolSpec("write_order", "1.0", ToolEffectKind.LOCAL_MUTATION, frozenset({"id"})),
            lambda a: (writes.__setitem__("n", writes["n"] + 1) or {"ok": True}),
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-ACME", frozenset({"write_order"}), frozenset({"R31"}))
        c1 = ToolCall("c1", "op-bad", "missing_tool", "R31", {"id": "R31"})
        c2 = ToolCall("c2", "op-w", "write_order", "R31", {"id": "R31"})
        auth.issue(_grant(scope, c2, "G2"))

        ex = ToolExecutor(reg, auth, FixedClock(), strict_mode=True)
        batch = ex.execute_batch(scope, [c1, c2])
        assert [r.status for r in batch.results] == [ToolStatus.DENIED, ToolStatus.SKIPPED]
        assert writes["n"] == 0

    def test_single_call_api_and_scenarios(self) -> None:
        # Sample: Run single-call helper across R31 with lost receipt. Check WAIT_RECONCILIATION.
        class R31WaitPort:
            def execute(
                self,
                call: ToolCall,
                args_digest: str,
                handler: Callable[[Mapping[str, Any]], Mapping[str, Any]],
            ) -> tuple[ToolStatus, Mapping[str, Any] | None, str]:
                return ToolStatus.WAIT_RECONCILIATION, None, "UNKNOWN_OUTCOME"

        reg = ToolRegistry()
        reg.register(
            ToolSpec("reserve", "1.0", ToolEffectKind.EXTERNAL_WRITE, frozenset({"id"})),
            lambda a: {"id": a["id"]},
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-ACME", frozenset({"reserve"}), frozenset({"R31"}))
        call = ToolCall("c1", "op-r31", "reserve", "R31", {"id": "R31"})
        auth.issue(_grant(scope, call, "G1"))
        res = ToolExecutor(reg, auth, FixedClock(), effect_port=R31WaitPort()).execute_one(
            scope, call
        )
        assert res.status is ToolStatus.WAIT_RECONCILIATION
