from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from agencution.contracts import (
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
        return "2026-12-22T12:00:00Z"


def _grant(scope: PrincipalScope, call: ToolCall, grant_id: str) -> ToolGrant:
    return ToolGrant(
        grant_id=grant_id,
        principal_id=scope.principal_id,
        tenant_ref=scope.tenant_ref,
        tool_name=call.tool_name,
        target=call.target,
        args_digest=canonical_digest(dict(call.arguments)),
        operation_id=call.operation_id,
        policy_version=scope.policy_version,
        active=True,
    )


class G8BatchTests:
    def test_r31_no_later_write_after_uncertainty(self) -> None:
        # Sample: Submit [reserve_R31, notify_R31]. Lose receipt on reserve_R31.
        # Sample: Check [WAIT_RECONCILIATION, SKIPPED] and notify_R31 count 0.
        notify_calls = {"n": 0}

        class R31Port:
            def execute(
                self,
                call: ToolCall,
                args_digest: str,
                handler: Callable[[Mapping[str, Any]], Mapping[str, Any]],
            ) -> tuple[ToolStatus, Mapping[str, Any] | None, str]:
                if call.tool_name == "reserve":
                    return ToolStatus.WAIT_RECONCILIATION, None, "UNKNOWN_OUTCOME"
                notify_calls["n"] += 1
                return ToolStatus.OK, {"notified": True}, "OK"

        reg = ToolRegistry()
        reg.register(
            ToolSpec("reserve", "1.0", ToolEffectKind.EXTERNAL_WRITE, frozenset({"id"})),
            lambda a: {"reserved": a["id"]},
        )
        reg.register(
            ToolSpec("notify", "1.0", ToolEffectKind.EXTERNAL_WRITE, frozenset({"id"})),
            lambda a: {"notified": a["id"]},
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-ACME", frozenset({"reserve", "notify"}), frozenset({"R31"}))
        c1 = ToolCall("c1", "op-r31", "reserve", "R31", {"id": "R31"})
        c2 = ToolCall("c2", "op-r31-notify", "notify", "R31", {"id": "R31"})
        auth.issue(_grant(scope, c1, "G1"))
        auth.issue(_grant(scope, c2, "G2"))

        ex = ToolExecutor(reg, auth, FixedClock(), effect_port=R31Port())
        batch = ex.execute_batch(scope, [c1, c2])
        assert [r.status for r in batch.results] == [
            ToolStatus.WAIT_RECONCILIATION,
            ToolStatus.SKIPPED,
        ]
        assert notify_calls["n"] == 0
        assert batch.stopped_reason == "UNKNOWN_OUTCOME"

    def test_lease_loss_stops_batch(self) -> None:
        # Sample: Run 3 reads; trigger lease_lost during call 1.
        # Sample: Check [OK, CANCELLED, SKIPPED] with LEASE_LOST and call count 1.
        ran = {"n": 0}
        lost = {"now": False}

        def read_fn(args: Mapping[str, Any]) -> Mapping[str, Any]:
            ran["n"] += 1
            lost["now"] = True
            return {"v": args["id"]}

        reg = ToolRegistry()
        reg.register(
            ToolSpec("read_item", "1.0", ToolEffectKind.PURE_READ, frozenset({"id"})),
            read_fn,
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-ACME", frozenset({"read_item"}), frozenset({"R31"}))
        calls = [ToolCall(f"c{i}", f"op-{i}", "read_item", "R31", {"id": "R31"}) for i in range(3)]
        for c in calls:
            auth.issue(_grant(scope, c, c.call_id))

        batch = ToolExecutor(reg, auth, FixedClock()).execute_batch(
            scope, calls, is_lease_lost=lambda: lost["now"]
        )
        assert ran["n"] == 1
        assert [(r.status, r.reason_code) for r in batch.results] == [
            (ToolStatus.OK, "OK"),
            (ToolStatus.CANCELLED, "LEASE_LOST"),
            (ToolStatus.SKIPPED, "LEASE_LOST"),
        ]

    def test_denied_and_error_per_call_isolation(self) -> None:
        # Sample: Call [denied_write, errored_read, allowed_read]. Check exact per-call status.
        reg = ToolRegistry()
        reg.register(
            ToolSpec("bad_read", "1.0", ToolEffectKind.PURE_READ, frozenset({"id"})),
            lambda a: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        reg.register(
            ToolSpec("good_read", "1.0", ToolEffectKind.PURE_READ, frozenset({"id"})),
            lambda a: {"id": a["id"]},
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope(
            "p1", "T-ACME", frozenset({"bad_read", "good_read"}), frozenset({"A"})
        )
        c1 = ToolCall("c1", "op-1", "write_secret", "A", {"id": "A"})
        c2 = ToolCall("c2", "op-2", "bad_read", "A", {"id": "A"})
        c3 = ToolCall("c3", "op-3", "good_read", "A", {"id": "A"})
        auth.issue(_grant(scope, c2, "G2"))
        auth.issue(_grant(scope, c3, "G3"))

        batch = ToolExecutor(reg, auth, FixedClock()).execute_batch(scope, [c1, c2, c3])
        assert [r.status for r in batch.results] == [
            ToolStatus.DENIED,
            ToolStatus.ERROR,
            ToolStatus.OK,
        ]
        assert batch.results[2].output == {"id": "A"}

    def test_single_call_behavior_preserved(self) -> None:
        # Sample: Execute 1 permitted read. Check 1 OK result and 1 emitted trace event.
        reg = ToolRegistry()
        reg.register(
            ToolSpec("read_item", "1.0", ToolEffectKind.PURE_READ, frozenset({"id"})),
            lambda a: {"id": a["id"]},
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-ACME", frozenset({"read_item"}), frozenset({"A"}))
        c1 = ToolCall("c1", "op-1", "read_item", "A", {"id": "A"})
        auth.issue(_grant(scope, c1, "G1"))
        batch = ToolExecutor(reg, auth, FixedClock()).execute_batch(scope, [c1])
        assert len(batch.results) == 1
        assert batch.results[0].status is ToolStatus.OK
        assert len(batch.events) == 1
        assert batch.stopped_reason is None
