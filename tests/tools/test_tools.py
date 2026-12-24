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
        return "2026-12-21T12:00:00Z"


def _grant_for(scope: PrincipalScope, call: ToolCall, grant_id: str = "G-1") -> ToolGrant:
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


class E2ContractTests:
    def test_deny_unlisted(self) -> None:
        # Sample: Register read only. Request delete. Check DENIED and no handler call.
        calls = {"n": 0}
        reg = ToolRegistry()
        reg.register(
            ToolSpec("read_item", "1.0", ToolEffectKind.PURE_READ, frozenset({"item"})),
            lambda a: (calls.__setitem__("n", calls["n"] + 1) or {"v": a["item"]}),
        )
        auth = GrantStoreAuthPolicy()
        ex = ToolExecutor(reg, auth, FixedClock())
        scope = PrincipalScope(
            "p1", "T-1", frozenset({"read_item", "delete_item"}), frozenset({"A"})
        )
        bad = ToolCall("c1", "op1", "delete_item", "A", {"item": "A"})
        auth.issue(_grant_for(scope, bad))
        batch = ex.execute_batch(scope, [bad])
        assert batch.results[0].status is ToolStatus.DENIED
        assert batch.results[0].reason_code == ErrorCode.UNLISTED_TOOL.value
        assert calls["n"] == 0

    def test_grant_change(self) -> None:
        # Sample: Authorize write W1. Revoke the grant before dispatch. Check zero writes.
        writes = {"n": 0}
        reg = ToolRegistry()
        reg.register(
            ToolSpec("write_item", "1.0", ToolEffectKind.LOCAL_MUTATION, frozenset({"item"})),
            lambda a: (writes.__setitem__("n", writes["n"] + 1) or {"ok": True}),
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-1", frozenset({"write_item"}), frozenset({"W1"}))
        call = ToolCall("c1", "op-w1", "write_item", "W1", {"item": "W1"})
        auth.issue(_grant_for(scope, call))
        auth.revoke("op-w1")
        ex = ToolExecutor(reg, auth, FixedClock())
        batch = ex.execute_batch(scope, [call])
        assert batch.results[0].status is ToolStatus.DENIED
        assert batch.results[0].reason_code == ErrorCode.GRANT_REVOKED.value
        assert writes["n"] == 0

    def test_immutable_arguments(self) -> None:
        # Sample: Approve item A. Change the target to B. Check refusal.
        reg = ToolRegistry()
        reg.register(
            ToolSpec("write_item", "1.0", ToolEffectKind.LOCAL_MUTATION, frozenset({"item"})),
            lambda a: {"ok": True},
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-1", frozenset({"write_item"}), frozenset({"A", "B"}))
        approved = ToolCall("c1", "op-a", "write_item", "A", {"item": "A"})
        auth.issue(_grant_for(scope, approved))
        tampered = ToolCall("c2", "op-a", "write_item", "B", {"item": "B"})
        ex = ToolExecutor(reg, auth, FixedClock())
        batch = ex.execute_batch(scope, [tampered])
        assert batch.results[0].status is ToolStatus.DENIED
        assert batch.results[0].reason_code == ErrorCode.ARGUMENT_MISMATCH.value

    def test_cancel_batch(self) -> None:
        # Sample: Cancel after call 1 of 3. Check only one call and two skipped entries.
        ran = {"n": 0}
        cancel = {"now": False}
        reg = ToolRegistry()

        def read_fn(args: Mapping[str, Any]) -> Mapping[str, Any]:
            ran["n"] += 1
            cancel["now"] = True
            return {"v": args["item"]}

        reg.register(
            ToolSpec("read_item", "1.0", ToolEffectKind.PURE_READ, frozenset({"item"})),
            read_fn,
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-1", frozenset({"read_item"}), frozenset({"A"}))
        calls = [ToolCall(f"c{i}", f"op{i}", "read_item", "A", {"item": "A"}) for i in range(1, 4)]
        for c in calls:
            auth.issue(_grant_for(scope, c, c.call_id))
        ex = ToolExecutor(reg, auth, FixedClock())
        batch = ex.execute_batch(scope, calls, is_cancelled=lambda: cancel["now"])
        assert ran["n"] == 1
        assert [r.status for r in batch.results] == [
            ToolStatus.OK,
            ToolStatus.CANCELLED,
            ToolStatus.SKIPPED,
        ]

    def test_unknown_effect(self) -> None:
        # Sample: Lose the receipt for write W1. Request W1 again. Check a reconciliation wait.
        class LostReceiptEffectPort:
            def execute(
                self,
                call: ToolCall,
                args_digest: str,
                handler: Callable[[Mapping[str, Any]], Mapping[str, Any]],
            ) -> tuple[ToolStatus, Mapping[str, Any] | None, str]:
                return ToolStatus.WAIT_RECONCILIATION, None, ErrorCode.UNKNOWN_OUTCOME.value

        reg = ToolRegistry()
        reg.register(
            ToolSpec("submit_order", "1.0", ToolEffectKind.EXTERNAL_WRITE, frozenset({"id"})),
            lambda a: {"ok": True},
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-1", frozenset({"submit_order"}), frozenset({"W1"}))
        call = ToolCall("c1", "op-w1", "submit_order", "W1", {"id": "W1"})
        auth.issue(_grant_for(scope, call))
        ex = ToolExecutor(reg, auth, FixedClock(), effect_port=LostReceiptEffectPort())
        first = ex.execute_batch(scope, [call])
        second = ex.execute_batch(scope, [call])
        assert first.results[0].status is ToolStatus.WAIT_RECONCILIATION
        assert second.results[0].status is ToolStatus.WAIT_RECONCILIATION
        assert "op-w1" in ex.unknown_operations

    def test_no_unprotected_write(self) -> None:
        # Sample: Offer a remote mutation with no effect handler. Check zero sends.
        sent = {"n": 0}
        reg = ToolRegistry()
        reg.register(
            ToolSpec("submit_order", "1.0", ToolEffectKind.EXTERNAL_WRITE, frozenset({"id"})),
            lambda a: (sent.__setitem__("n", sent["n"] + 1) or {"ok": True}),
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-1", frozenset({"submit_order"}), frozenset({"W1"}))
        call = ToolCall("c1", "op-w1", "submit_order", "W1", {"id": "W1"})
        auth.issue(_grant_for(scope, call))
        ex = ToolExecutor(reg, auth, FixedClock(), effect_port=None)
        batch = ex.execute_batch(scope, [call])
        assert batch.results[0].status is ToolStatus.DENIED
        assert batch.results[0].reason_code == ErrorCode.UNPROTECTED_WRITE.value
        assert sent["n"] == 0

    def test_effect_port_status_propagation_and_stop_on_uncertainty(self) -> None:
        # Sample: DurableEffectPort returns DENIED/ERROR/CANCELLED/WAIT; preserve exact status
        # and skip remaining batch calls after WAIT_RECONCILIATION or CANCELLED.
        class ScriptedEffectPort:
            def __init__(self, responses: dict[str, tuple[ToolStatus, str]]) -> None:
                self._responses = responses
                self.calls: list[str] = []

            def execute(
                self,
                call: ToolCall,
                args_digest: str,
                handler: Callable[[Mapping[str, Any]], Mapping[str, Any]],
            ) -> tuple[ToolStatus, Mapping[str, Any] | None, str]:
                self.calls.append(call.operation_id)
                st, code = self._responses[call.operation_id]
                return st, None, code

        reg = ToolRegistry()
        reg.register(
            ToolSpec("submit_order", "1.0", ToolEffectKind.EXTERNAL_WRITE, frozenset({"id"})),
            lambda a: {"ok": True},
        )
        auth = GrantStoreAuthPolicy()
        scope = PrincipalScope("p1", "T-1", frozenset({"submit_order"}), frozenset({"W1"}))
        calls = [
            ToolCall(f"c{i}", f"op-{i}", "submit_order", "W1", {"id": "W1"}) for i in range(1, 5)
        ]
        for c in calls:
            auth.issue(_grant_for(scope, c, c.call_id))

        port = ScriptedEffectPort(
            {
                "op-1": (ToolStatus.DENIED, "POLICY_REFUSED"),
                "op-2": (ToolStatus.ERROR, "DOWNSTREAM_500"),
                "op-3": (ToolStatus.WAIT_RECONCILIATION, "UNKNOWN_OUTCOME"),
                "op-4": (ToolStatus.OK, "OK"),
            }
        )
        ex = ToolExecutor(reg, auth, FixedClock(), effect_port=port)
        batch = ex.execute_batch(scope, calls)
        assert [(r.status, r.reason_code) for r in batch.results] == [
            (ToolStatus.DENIED, "POLICY_REFUSED"),
            (ToolStatus.ERROR, "DOWNSTREAM_500"),
            (ToolStatus.WAIT_RECONCILIATION, "UNKNOWN_OUTCOME"),
            (ToolStatus.SKIPPED, "UNKNOWN_OUTCOME"),
        ]
        assert port.calls == ["op-1", "op-2", "op-3"]
        assert batch.stopped_reason == "UNKNOWN_OUTCOME"

        # CANCELLED from effect port also stops the rest of the batch.
        port_cancel = ScriptedEffectPort(
            {
                "op-1": (ToolStatus.CANCELLED, "CANCELLED"),
                "op-2": (ToolStatus.OK, "OK"),
            }
        )
        ex2 = ToolExecutor(reg, auth, FixedClock(), effect_port=port_cancel)
        batch2 = ex2.execute_batch(scope, calls[:2])
        assert [(r.status, r.reason_code) for r in batch2.results] == [
            (ToolStatus.CANCELLED, "CANCELLED"),
            (ToolStatus.SKIPPED, "CANCELLED"),
        ]
        assert port_cancel.calls == ["op-1"]
