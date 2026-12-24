from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from agencution.contracts import (
    AgencutionError,
    AuthorizationPort,
    BatchResult,
    ClockPort,
    DurableEffectPort,
    ErrorCode,
    PrincipalScope,
    ToolCall,
    ToolEffectKind,
    ToolGrant,
    ToolResult,
    ToolStatus,
    TraceEvent,
    canonical_digest,
    canonical_json,
)
from agencution.tools.registry import ToolRegistry


class GrantStoreAuthPolicy:
    # Default in-memory AuthorizationPort validating scope, target, policy version, and grant.
    def __init__(self) -> None:
        self._grants: dict[str, ToolGrant] = {}

    def issue(self, grant: ToolGrant) -> None:
        self._grants[grant.operation_id] = grant

    def revoke(self, operation_id: str) -> None:
        existing = self._grants.get(operation_id)
        if existing is not None:
            self._grants[operation_id] = ToolGrant(
                grant_id=existing.grant_id,
                principal_id=existing.principal_id,
                tenant_ref=existing.tenant_ref,
                tool_name=existing.tool_name,
                target=existing.target,
                args_digest=existing.args_digest,
                operation_id=existing.operation_id,
                policy_version=existing.policy_version,
                active=False,
            )

    def check(
        self, scope: PrincipalScope, call: ToolCall, args_digest: str
    ) -> ToolGrant | None:
        return self._grants.get(call.operation_id)


def _safe_error_label(exc: BaseException) -> str:
    # Never include raw exception messages that may contain secret arguments.
    if isinstance(exc, AgencutionError):
        return exc.code.value
    return type(exc).__name__


def _refused_output(output: Any, limit: int) -> str | None:
    # Sample: The reply has 70,000 bytes and the limit is 65,536. Return RESPONSE_TOO_LARGE.
    try:
        raw = canonical_json(dict(output))
    except AgencutionError as error:
        return error.code.value
    except (TypeError, ValueError):
        return ErrorCode.INVALID_ARGUMENT.value
    return ErrorCode.RESPONSE_TOO_LARGE.value if len(raw) > limit else None


class ToolExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        auth: AuthorizationPort,
        clock: ClockPort,
        *,
        effect_port: DurableEffectPort | None = None,
        max_batch_calls: int = 10,
        max_run_calls: int | None = None,
        strict_mode: bool = False,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        self._auth = auth
        self._clock = clock
        self._effect_port = effect_port
        self._max_batch_calls = max_batch_calls
        self._max_run_calls = max_run_calls
        self._strict_mode = strict_mode
        self._monotonic = monotonic
        self._run_calls = 0
        self._seen_ops: set[str] = set()
        self._unknown_ops: set[str] = set()
        self._event_seq = 0

    @property
    def run_calls(self) -> int:
        return self._run_calls

    @property
    def unknown_operations(self) -> frozenset[str]:
        return frozenset(self._unknown_ops)

    def mark_resolved(self, operation_id: str) -> None:
        self._unknown_ops.discard(operation_id)

    def execute_one(
        self,
        scope: PrincipalScope,
        call: ToolCall,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        is_lease_lost: Callable[[], bool] | None = None,
        deadline_monotonic: float | None = None,
    ) -> ToolResult:
        # Sample: Run 1 call. Return its single ToolResult without changing batch API.
        return self.execute_batch(
            scope,
            [call],
            is_cancelled=is_cancelled,
            is_lease_lost=is_lease_lost,
            deadline_monotonic=deadline_monotonic,
        ).results[0]

    def _emit(
        self,
        events: list[TraceEvent],
        *,
        event_type: str,
        call: ToolCall,
        status: ToolStatus,
        reason_code: str,
        args_digest: str,
        output_digest: str | None = None,
    ) -> None:
        self._event_seq += 1
        events.append(
            TraceEvent(
                seq=self._event_seq,
                event_type=event_type,
                call_id=call.call_id,
                operation_id=call.operation_id,
                tool_name=call.tool_name,
                status=status,
                reason_code=reason_code,
                args_digest=args_digest,
                output_digest=output_digest,
                at_iso=self._clock.now_iso(),
            )
        )

    def execute_batch(
        self,
        scope: PrincipalScope,
        calls: Sequence[ToolCall],
        *,
        is_cancelled: Callable[[], bool] | None = None,
        is_lease_lost: Callable[[], bool] | None = None,
        deadline_monotonic: float | None = None,
        halt_on_error: bool = False,
        strict_mode: bool | None = None,
    ) -> BatchResult:
        strict = self._strict_mode if strict_mode is None else strict_mode
        results: list[ToolResult] = []
        events: list[TraceEvent] = []
        stopped_reason: str | None = None

        for idx, call in enumerate(calls):
            try:
                args_digest = canonical_digest(dict(call.arguments))
            except AgencutionError as err:
                args_digest = canonical_digest({"invalid": err.code.value})
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.DENIED,
                    err.code.value,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DENIED",
                    call=call,
                    status=ToolStatus.DENIED,
                    reason_code=err.code.value,
                    args_digest=args_digest,
                )
                continue

            if stopped_reason is not None:
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.SKIPPED,
                    stopped_reason,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_SKIPPED",
                    call=call,
                    status=ToolStatus.SKIPPED,
                    reason_code=stopped_reason,
                    args_digest=args_digest,
                )
                continue

            if is_lease_lost is not None and is_lease_lost():
                stopped_reason = "LEASE_LOST"
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.CANCELLED,
                    stopped_reason,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_LEASE_LOST",
                    call=call,
                    status=ToolStatus.CANCELLED,
                    reason_code=stopped_reason,
                    args_digest=args_digest,
                )
                continue

            if is_cancelled is not None and is_cancelled():
                stopped_reason = ErrorCode.CANCELLED.value
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.CANCELLED,
                    stopped_reason,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_CANCELLED",
                    call=call,
                    status=ToolStatus.CANCELLED,
                    reason_code=stopped_reason,
                    args_digest=args_digest,
                )
                continue

            if deadline_monotonic is not None and self._monotonic() >= deadline_monotonic:
                stopped_reason = ErrorCode.DEADLINE_EXCEEDED.value
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.CANCELLED,
                    stopped_reason,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DEADLINE_EXCEEDED",
                    call=call,
                    status=ToolStatus.CANCELLED,
                    reason_code=stopped_reason,
                    args_digest=args_digest,
                )
                continue

            if idx >= self._max_batch_calls or (
                self._max_run_calls is not None and self._run_calls >= self._max_run_calls
            ):
                stopped_reason = ErrorCode.BUDGET_EXHAUSTED.value
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.SKIPPED,
                    stopped_reason,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_SKIPPED",
                    call=call,
                    status=ToolStatus.SKIPPED,
                    reason_code=stopped_reason,
                    args_digest=args_digest,
                )
                continue

            if call.operation_id in self._unknown_ops:
                stopped_reason = ErrorCode.UNKNOWN_OUTCOME.value
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.WAIT_RECONCILIATION,
                    stopped_reason,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_WAIT_RECONCILIATION",
                    call=call,
                    status=ToolStatus.WAIT_RECONCILIATION,
                    reason_code=ErrorCode.UNKNOWN_OUTCOME.value,
                    args_digest=args_digest,
                )
                continue

            if call.operation_id in self._seen_ops:
                code = "DUPLICATE_OPERATION"
                if strict:
                    stopped_reason = code
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.DENIED,
                    code,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DENIED",
                    call=call,
                    status=ToolStatus.DENIED,
                    reason_code=code,
                    args_digest=args_digest,
                )
                continue

            entry = self._registry.get(call.tool_name)
            if entry is None:
                code = ErrorCode.UNLISTED_TOOL.value
                if strict:
                    stopped_reason = code
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.DENIED,
                    code,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DENIED",
                    call=call,
                    status=ToolStatus.DENIED,
                    reason_code=code,
                    args_digest=args_digest,
                )
                continue

            spec = entry.spec
            arg_keys = set(call.arguments.keys())
            extra = arg_keys - spec.allowed_fields
            missing = spec.required_fields - arg_keys
            if extra:
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.DENIED,
                    ErrorCode.EXTRA_FIELD.value,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DENIED",
                    call=call,
                    status=ToolStatus.DENIED,
                    reason_code=ErrorCode.EXTRA_FIELD.value,
                    args_digest=args_digest,
                )
                continue
            if missing:
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.DENIED,
                    ErrorCode.INVALID_ARGUMENT.value,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DENIED",
                    call=call,
                    status=ToolStatus.DENIED,
                    reason_code=ErrorCode.INVALID_ARGUMENT.value,
                    args_digest=args_digest,
                )
                continue

            # Recheck scope and grant immediately before dispatch.
            if (
                call.policy_version != scope.policy_version
                or call.tool_name not in scope.allowed_tools
                or call.target not in scope.allowed_targets
            ):
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.DENIED,
                    ErrorCode.PERMISSION_DENIED.value,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DENIED",
                    call=call,
                    status=ToolStatus.DENIED,
                    reason_code=ErrorCode.PERMISSION_DENIED.value,
                    args_digest=args_digest,
                )
                continue

            grant = self._auth.check(scope, call, args_digest)
            if grant is None:
                code = ErrorCode.PERMISSION_DENIED.value
                res = ToolResult(
                    call.call_id, call.operation_id, call.tool_name, ToolStatus.DENIED, code
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DENIED",
                    call=call,
                    status=ToolStatus.DENIED,
                    reason_code=code,
                    args_digest=args_digest,
                )
                continue
            if not grant.active:
                code = ErrorCode.GRANT_REVOKED.value
                res = ToolResult(
                    call.call_id, call.operation_id, call.tool_name, ToolStatus.DENIED, code
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DENIED",
                    call=call,
                    status=ToolStatus.DENIED,
                    reason_code=code,
                    args_digest=args_digest,
                )
                continue
            if (
                grant.principal_id != scope.principal_id
                or grant.tenant_ref != scope.tenant_ref
                or grant.tool_name != call.tool_name
                or grant.target != call.target
                or grant.policy_version != call.policy_version
                or grant.args_digest != args_digest
            ):
                code = ErrorCode.ARGUMENT_MISMATCH.value
                res = ToolResult(
                    call.call_id, call.operation_id, call.tool_name, ToolStatus.DENIED, code
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DENIED",
                    call=call,
                    status=ToolStatus.DENIED,
                    reason_code=code,
                    args_digest=args_digest,
                )
                continue

            if spec.effect_kind == ToolEffectKind.EXTERNAL_WRITE and self._effect_port is None:
                code = ErrorCode.UNPROTECTED_WRITE.value
                res = ToolResult(
                    call.call_id, call.operation_id, call.tool_name, ToolStatus.DENIED, code
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_DENIED",
                    call=call,
                    status=ToolStatus.DENIED,
                    reason_code=code,
                    args_digest=args_digest,
                )
                continue

            # Dispatch governed external writes through the durable effect adapter.
            self._seen_ops.add(call.operation_id)
            self._run_calls += 1
            try:
                if (
                    spec.effect_kind == ToolEffectKind.EXTERNAL_WRITE
                    and self._effect_port is not None
                ):
                    st, out, reason = self._effect_port.execute(call, args_digest, entry.handler)
                    if st == ToolStatus.WAIT_RECONCILIATION:
                        self._unknown_ops.add(call.operation_id)
                        code = reason or ErrorCode.UNKNOWN_OUTCOME.value
                        stopped_reason = code
                        res = ToolResult(
                            call.call_id,
                            call.operation_id,
                            call.tool_name,
                            ToolStatus.WAIT_RECONCILIATION,
                            code,
                        )
                        results.append(res)
                        self._emit(
                            events,
                            event_type="TOOL_WAIT_RECONCILIATION",
                            call=call,
                            status=ToolStatus.WAIT_RECONCILIATION,
                            reason_code=code,
                            args_digest=args_digest,
                        )
                        continue
                    if st != ToolStatus.OK:
                        code = reason or st.value
                        if st == ToolStatus.CANCELLED or (
                            (halt_on_error or strict)
                            and st in (ToolStatus.ERROR, ToolStatus.DENIED)
                        ):
                            stopped_reason = code
                        res = ToolResult(
                            call.call_id,
                            call.operation_id,
                            call.tool_name,
                            st,
                            code,
                            error_detail=code if st == ToolStatus.ERROR else "",
                        )
                        results.append(res)
                        self._emit(
                            events,
                            event_type=f"TOOL_{st.value}",
                            call=call,
                            status=st,
                            reason_code=code,
                            args_digest=args_digest,
                        )
                        continue
                    output_obj: Mapping[str, Any] = out or {}
                else:
                    output_obj = entry.handler(dict(call.arguments))
                refused = _refused_output(output_obj, spec.max_response_bytes)
                if refused is not None:
                    # Sample: A payment was sent and its reply is too large. Return OK with no output.
                    done = spec.effect_kind != ToolEffectKind.PURE_READ
                    status = ToolStatus.OK if done else ToolStatus.ERROR
                    res = ToolResult(
                        call.call_id,
                        call.operation_id,
                        call.tool_name,
                        status,
                        refused,
                    )
                    results.append(res)
                    self._emit(
                        events,
                        event_type=f"TOOL_{status.value}",
                        call=call,
                        status=status,
                        reason_code=refused,
                        args_digest=args_digest,
                    )
                    continue
                out_digest = canonical_digest(dict(output_obj))
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.OK,
                    "OK",
                    output=dict(output_obj),
                    output_digest=out_digest,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_OK",
                    call=call,
                    status=ToolStatus.OK,
                    reason_code="OK",
                    args_digest=args_digest,
                    output_digest=out_digest,
                )
            except AgencutionError as exc:
                if exc.code == ErrorCode.UNKNOWN_OUTCOME:
                    self._unknown_ops.add(call.operation_id)
                    stopped_reason = exc.code.value
                    status = ToolStatus.WAIT_RECONCILIATION
                else:
                    status = ToolStatus.ERROR
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    status,
                    exc.code.value,
                    error_detail=exc.code.value,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type=f"TOOL_{status.value}",
                    call=call,
                    status=status,
                    reason_code=exc.code.value,
                    args_digest=args_digest,
                )
            except Exception as exc:
                if spec.effect_kind == ToolEffectKind.EXTERNAL_WRITE:
                    # Sample: A payment gives TimeoutError. Return WAIT_RECONCILIATION and stop the batch.
                    self._unknown_ops.add(call.operation_id)
                    stopped_reason = ErrorCode.UNKNOWN_OUTCOME.value
                    res = ToolResult(
                        call.call_id,
                        call.operation_id,
                        call.tool_name,
                        ToolStatus.WAIT_RECONCILIATION,
                        stopped_reason,
                        error_detail=_safe_error_label(exc),
                    )
                    results.append(res)
                    self._emit(
                        events,
                        event_type="TOOL_WAIT_RECONCILIATION",
                        call=call,
                        status=ToolStatus.WAIT_RECONCILIATION,
                        reason_code=stopped_reason,
                        args_digest=args_digest,
                    )
                    continue
                label = _safe_error_label(exc)
                if strict or halt_on_error:
                    stopped_reason = ErrorCode.TOOL_ERROR.value
                res = ToolResult(
                    call.call_id,
                    call.operation_id,
                    call.tool_name,
                    ToolStatus.ERROR,
                    ErrorCode.TOOL_ERROR.value,
                    error_detail=label,
                )
                results.append(res)
                self._emit(
                    events,
                    event_type="TOOL_ERROR",
                    call=call,
                    status=ToolStatus.ERROR,
                    reason_code=label,
                    args_digest=args_digest,
                )

        return BatchResult(
            results=tuple(results), events=tuple(events), stopped_reason=stopped_reason
        )
