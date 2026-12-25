from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Any

from agencution.contracts.digest import canonical_digest

EXECUTION_STATES = (
    "REQUESTED", "APPROVED", "RUNNING", "SUBMITTING", "SUBMITTED",
    "DESTROYED", "HOLD", "FAILED", "CANCELLED", "LOST",
)
DELETED = "[deleted]"
FINDING_KINDS = ("FACT", "DEFECT", "DECISION", "METRIC", "LESSON", "QUESTION", "RISK")
FINDING_STATUSES = ("PROPOSED", "ACCEPTED", "REFUSED", "SUPERSEDED", "WITHDRAWN")
RELATIONS = ("SUPPORTS", "CONTRADICTS", "SUPERSEDES", "CAUSED_BY", "RESOLVES", "ABOUT")
SENSITIVITIES = ("PUBLIC", "INTERNAL", "RESTRICTED")
FINDING_CONTENT = (
    "kind", "title", "statement", "data", "data_schema", "tags", "confidence", "sensitivity",
)


@dataclass(frozen=True, kw_only=True)
class Execution:
    tenant: str
    id: str
    workflow_id: str
    parent_id: str | None = None
    kind: str
    goal: str
    state: str = "REQUESTED"
    attempt: int = 1
    spec_digest: str
    input_digest: str
    code_version: str | None = None
    model_version: str | None = None
    cost_usd_micros: int = 0
    reason_code: str | None = None
    owner: str | None = None
    generation: int = 0
    lease_until: str | None = None
    created_at: str
    started_at: str | None = None
    ended_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class ExecutionEvent:
    tenant: str
    execution_id: str
    seq: int
    event_type: str
    state: str | None = None
    actor: str
    reason_code: str | None = None
    note: str | None = None
    args_digest: str | None = None
    output_digest: str | None = None
    created_at: str


@dataclass(frozen=True, kw_only=True)
class Submission:
    tenant: str
    id: str
    execution_id: str
    manifest_digest: str
    finding_count: int
    artifact_count: int
    created_at: str


@dataclass(frozen=True, kw_only=True)
class Artifact:
    tenant: str
    id: str
    execution_id: str
    submission_id: str
    digest: str
    path: str
    media_type: str
    size_bytes: int
    sensitivity: str = "INTERNAL"
    retain_until: str | None = None
    created_at: str


@dataclass(frozen=True, kw_only=True)
class Finding:
    tenant: str
    id: str
    execution_id: str
    submission_id: str
    kind: str
    title: str
    statement: str
    data: dict[str, Any]
    data_schema: str
    tags: list[str]
    confidence: float | None = None
    sensitivity: str = "INTERNAL"
    status: str = "PROPOSED"
    digest: str
    created_at: str


@dataclass(frozen=True, kw_only=True)
class Evidence:
    tenant: str
    id: str
    finding_id: str
    artifact_id: str | None = None
    reference: str | None = None
    locator: dict[str, Any]
    created_at: str


@dataclass(frozen=True, kw_only=True)
class FindingLink:
    tenant: str
    id: str
    finding_id: str
    relation: str
    target_finding_id: str | None = None
    target_ref: str | None = None
    created_at: str


@dataclass(frozen=True, kw_only=True)
class Continuation:
    tenant: str
    id: str
    workflow_id: str
    execution_id: str
    plan_revision: int
    input_digest: str
    done: list[str]
    remaining: list[str]
    next_action: str | None = None
    open_questions: list[str]
    blockers: list[str]
    digest: str
    created_at: str


@dataclass(frozen=True, kw_only=True)
class Review:
    tenant: str
    id: str
    finding_id: str
    finding_digest: str
    decision: str
    reviewer: str
    reason: str
    created_at: str


@dataclass(frozen=True, kw_only=True)
class OutboxItem:
    tenant: str
    id: str
    topic: str
    record_type: str
    record_id: str
    created_at: str
    done_at: str | None = None


Record = (
    Execution | ExecutionEvent | Submission | Artifact | Finding
    | Evidence | FindingLink | Continuation | Review | OutboxItem
)

TABLES: dict[str, type[Record]] = {
    "execution": Execution,
    "execution_event": ExecutionEvent,
    "submission": Submission,
    "artifact": Artifact,
    "finding": Finding,
    "evidence": Evidence,
    "finding_link": FindingLink,
    "continuation": Continuation,
    "review": Review,
    "outbox": OutboxItem,
}
KEYS: dict[str, tuple[str, ...]] = {
    name: ("tenant", "execution_id", "seq") if name == "execution_event" else ("tenant", "id")
    for name in TABLES
}
JSON_COLUMNS = frozenset(
    {"data", "tags", "locator", "done", "remaining", "open_questions", "blockers"}
)


def table_of(record: Record) -> str:
    # Sample: Pass a Finding. Return finding.
    return next(name for name, model in TABLES.items() if model is type(record))


def columns(table: str) -> tuple[str, ...]:
    # Sample: Read outbox. Return tenant, id, topic, record_type, record_id, created_at and done_at.
    return tuple(item.name for item in fields(TABLES[table]))


def to_dict(record: Record) -> dict[str, Any]:
    # Sample: Pass finding F-1. Return its fields with the same names as the table columns.
    return asdict(record)


def finding_digest(content: dict[str, Any]) -> str:
    # Sample: Change the title of F-1. Check a new digest. Change only its status. Check the same one.
    return canonical_digest({name: content[name] for name in FINDING_CONTENT})
