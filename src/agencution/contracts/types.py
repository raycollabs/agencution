from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

SCHEMA_VERSION = "1.0"


class TurnAction(StrEnum):
    CONTINUE = "CONTINUE"
    NUDGE = "NUDGE"
    REQUEST_TOOLS = "REQUEST_TOOLS"
    ASK_CLARIFICATION = "ASK_CLARIFICATION"
    FINISH_REQUESTED = "FINISH_REQUESTED"
    WAIT_RECONCILIATION = "WAIT_RECONCILIATION"
    STOP_STALLED = "STOP_STALLED"
    STOP_BUDGET = "STOP_BUDGET"
    STOP_CANCELLED = "STOP_CANCELLED"
    STOP_AUTHORITY_LOST = "STOP_AUTHORITY_LOST"
    STOP_ERROR = "STOP_ERROR"


class ToolEffectKind(StrEnum):
    PURE_READ = "PURE_READ"
    LOCAL_MUTATION = "LOCAL_MUTATION"
    EXTERNAL_WRITE = "EXTERNAL_WRITE"


class ToolStatus(StrEnum):
    OK = "OK"
    DENIED = "DENIED"
    SKIPPED = "SKIPPED"
    ERROR = "ERROR"
    WAIT_RECONCILIATION = "WAIT_RECONCILIATION"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True)
class TurnLimits:
    max_nudges: int = 2
    max_stall_turns: int = 3
    max_turns: int = 12
    max_tool_calls: int = 20
    max_observation_bytes: int = 65_536


@dataclass(frozen=True)
class TurnState:
    run_ref: str
    turn_seq: int = 0
    progress_digest: str | None = None
    empty_count: int = 0
    stall_count: int = 0
    remaining_turns: int = 12
    remaining_tool_calls: int = 20
    unresolved_operations: tuple[str, ...] = ()
    policy_version: str = SCHEMA_VERSION


@dataclass(frozen=True)
class TurnInput:
    run_ref: str
    turn_seq: int
    reply_text: str
    state: TurnState
    limits: TurnLimits
    now_iso: str
    policy_version: str = SCHEMA_VERSION
    requested_tools: tuple[str, ...] = ()
    claimed_progress: bool = False
    observation_digest: str | None = None
    finish_requested: bool = False
    needs_clarification: bool = False
    cancelled: bool = False
    authority_lost: bool = False
    unresolved_operations: tuple[str, ...] = ()


@dataclass(frozen=True)
class TurnDecision:
    action: TurnAction
    next_state: TurnState
    reason_code: str
    detail: str = ""
    unresolved_operations: tuple[str, ...] = ()
    approved: bool = False
    schema_version: str = SCHEMA_VERSION


@dataclass(frozen=True)
class PrincipalScope:
    principal_id: str
    tenant_ref: str
    allowed_tools: frozenset[str]
    allowed_targets: frozenset[str]
    policy_version: str = SCHEMA_VERSION


@dataclass(frozen=True)
class ToolSpec:
    name: str
    version: str
    effect_kind: ToolEffectKind
    allowed_fields: frozenset[str]
    required_fields: frozenset[str] = frozenset()
    max_response_bytes: int = 65_536
    timeout_seconds: float = 5.0


@dataclass(frozen=True)
class ToolGrant:
    grant_id: str
    principal_id: str
    tenant_ref: str
    tool_name: str
    target: str
    args_digest: str
    operation_id: str
    policy_version: str = SCHEMA_VERSION
    active: bool = True


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    operation_id: str
    tool_name: str
    target: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    policy_version: str = SCHEMA_VERSION


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    operation_id: str
    tool_name: str
    status: ToolStatus
    reason_code: str
    output: Mapping[str, Any] | None = None
    output_digest: str | None = None
    error_detail: str = ""


@dataclass(frozen=True)
class TraceEvent:
    # Intentionally excludes raw arguments and raw outputs by default.
    seq: int
    event_type: str
    call_id: str
    operation_id: str
    tool_name: str
    status: ToolStatus
    reason_code: str
    args_digest: str
    output_digest: str | None
    at_iso: str


@dataclass(frozen=True)
class BatchResult:
    results: tuple[ToolResult, ...]
    events: tuple[TraceEvent, ...]
    stopped_reason: str | None = None
    schema_version: str = SCHEMA_VERSION
