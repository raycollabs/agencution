from __future__ import annotations

import json
import math
import mimetypes
import re
from pathlib import Path
from typing import Any

from agencution.boxes.artifacts import FolderArtifacts
from agencution.boxes.spec import folder_files
from agencution.contracts.digest import canonical_digest
from agencution.records import (
    Artifact,
    Continuation,
    Evidence,
    Execution,
    Finding,
    FindingLink,
    OutboxItem,
    Submission,
    finding_digest,
)
from agencution.records.models import RELATIONS
from agencution.stores import Insert, SqlStore, StoreConflictError, utc_now
from agencution.stores.base import Operation

MANIFEST = "manifest.json"
MANIFEST_BYTES = 2_000_000
MAX_RECORDS = 5_000
MAX_TEXT = 1_000
SECRETS = (
    re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(rb"\bA(?:KIA|SIA)[0-9A-Z]{16}\b"),
    re.compile(rb"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(rb"\bgithub_pat_[A-Za-z0-9_]{30,}"),
    re.compile(rb"\bwhsec_[A-Za-z0-9+/=]{20,}"),
    re.compile(rb"\bglpat-[A-Za-z0-9_-]{20,}"),
    re.compile(rb"\b[rs]k_live_[A-Za-z0-9]{16,}"),
    re.compile(rb"\bAIza[A-Za-z0-9_-]{35}"),
    re.compile(rb"\bxox[abeprs]-[A-Za-z0-9-]{20,}"),
    re.compile(rb"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{16,}"),
    re.compile(rb"(?i)\bbearer\s{1,4}[A-Za-z0-9._~+/-]{20,}"),
    re.compile(rb"://[^\s/:@]{1,200}:[^\s/@]{8,200}@"),
    re.compile(rb"(?i)\b(?:password|passwd|api[_-]?key|secret)\b[\"']?\s*[:=]\s*(?:[\"'][^\s\"']{8,}|(?![\w.]{1,200}[(\[])[^\s\"']{8,})"),
)
NEEDS_EVIDENCE = frozenset({"FACT", "DEFECT", "METRIC"})
FIELDS = {
    "": {"findings", "continuation", "files"},
    "finding": {
        "key", "kind", "title", "statement", "data", "data_schema", "tags",
        "confidence", "sensitivity", "evidence", "links",
    },
    "evidence": {"file", "reference", "locator"},
    "link": {"relation", "finding", "ref"},
    "continuation": {
        "plan_revision", "done", "remaining", "next_action", "open_questions", "blockers",
    },
}


class ManifestError(ValueError):
    pass


def redact(text: str) -> str:
    # Sample: Read "password=hunter2hunter2 ok". Return "[REDACTED] ok".
    for pattern in SECRETS:
        text = pattern.sub(b"[REDACTED]", text.encode(errors="replace")).decode(errors="replace")
    return text


def _need(test: bool, text: str) -> None:
    if not test:
        raise ManifestError(text)


def _shape(value: Any, kind: str) -> dict[str, Any]:
    # Sample: Read a finding with the extra field status. Raise ManifestError.
    _need(isinstance(value, dict) and not set(value) - FIELDS[kind], f"Invalid {kind or 'manifest'}")
    return dict(value)


def _number(text: str) -> float:
    # Sample: Read 0.9. Return it. Read NaN or 1e999. Raise ManifestError.
    value = float(text)
    _need(math.isfinite(value), "A number is not finite")
    return value


def _text(value: Any, name: str) -> None:
    # Sample: Read reference "commit C-2". Pass. Read {"a": 1} or a text of 9000 characters. Raise ManifestError.
    good = value is None or (isinstance(value, str) and len(value) <= MAX_TEXT and "\0" not in value)
    _need(good, f"{name} must be a text of at most {MAX_TEXT} characters")


def _items(value: Any, name: str) -> list[Any]:
    _need(isinstance(value, list) and len(value) <= 10_000, f"{name} must be a list")
    return list(value)


def build(execution: Execution, folder: Path, submission_index: int = 1) -> tuple[
    Submission, list[Operation], dict[str, str]
]:
    # Sample: Read /out of box E-1 with one DEFECT and test.log. Return S, A, F, V and an outbox row.
    files = folder_files(folder)
    _need(MANIFEST in files, "The box has no manifest.json")
    _need((folder / MANIFEST).stat().st_size <= MANIFEST_BYTES, "manifest.json is too large")
    for name in files:
        raw = (folder / name).read_bytes()
        _need(not any(p.search(raw) for p in SECRETS), f"A secret is in {name}")
    try:
        text = (folder / MANIFEST).read_text(encoding="utf-8")
        document = _shape(json.loads(text, parse_float=_number, parse_constant=_number), "")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ManifestError("manifest.json is not valid JSON") from None
    declared = document.get("files", {})
    _need(isinstance(declared, dict), "files must be an object")
    _need(all(files.get(k) == v for k, v in declared.items()), "A file differs from its manifest")
    manifest_digest = canonical_digest(files)
    tenant, now = execution.tenant, utc_now()
    root = canonical_digest([tenant, execution.id, manifest_digest])[:24]
    common: dict[str, Any] = {"tenant": tenant, "created_at": now}
    owner: dict[str, Any] = {**common, "execution_id": execution.id, "submission_id": f"S-{root}"}
    findings = [_shape(item, "finding") for item in _items(document.get("findings", []), "findings")]
    records: list[Operation] = []
    artifact_ids = {}
    for index, (name, digest) in enumerate(files.items(), 1):
        artifact_ids[name] = f"A-{root}-{index}"
        records.append(Insert(Artifact(
            **owner, id=artifact_ids[name], digest=digest, path=name,
            media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
            size_bytes=(folder / name).stat().st_size,
        )))
    _need(len(findings) + sum(
        len(_items(item.get(name, []), name)) for item in findings for name in ("evidence", "links")
    ) <= MAX_RECORDS, f"The manifest has more than {MAX_RECORDS} records")
    keys = [item.get("key") or str(index) for index, item in enumerate(findings, 1)]
    _need(len(set(keys)) == len(keys), "Two findings have the same key")
    ids = {key: f"F-{root}-{index}" for index, key in enumerate(keys, 1)}
    late: list[Operation] = []
    for key, item in zip(keys, findings, strict=True):
        evidence = [_shape(e, "evidence") for e in _items(item.pop("evidence", []), "evidence")]
        links = [_shape(e, "link") for e in _items(item.pop("links", []), "links")]
        item.pop("key", None)
        _need(bool(evidence) or item.get("kind") not in NEEDS_EVIDENCE, f"Finding {key} needs evidence")
        content: dict[str, Any] = {
            "kind": item.get("kind"), "title": item.get("title"),
            "statement": item.get("statement"), "data": item.get("data", {}),
            "data_schema": item.get("data_schema", "none/v1"), "tags": item.get("tags", []),
            "confidence": item.get("confidence"),
            "sensitivity": item.get("sensitivity", "INTERNAL"),
        }
        texts = ("kind", "title", "statement", "data_schema", "sensitivity")
        _need(
            all(isinstance(content[n], str) and "\0" not in content[n] for n in texts)
            and isinstance(content["data"], dict) and isinstance(content["tags"], list)
            and all(isinstance(tag, str) for tag in content["tags"])
            and (content["confidence"] is None or type(content["confidence"]) in (int, float)),
            f"Finding {key} has a wrong field type",
        )
        records.append(Insert(Finding(
            **owner, **content, id=ids[key], digest=finding_digest(content)
        )))
        for number, source in enumerate(evidence, 1):
            cited = source.get("file")
            _need(cited is None or cited in artifact_ids, f"Finding {key} cites an absent file")
            _text(source.get("reference"), "A reference")
            _need(isinstance(source.get("locator", {}), dict), "A locator must be an object")
            late.append(Insert(Evidence(
                **common, id=f"V-{ids[key][2:]}-{number}", finding_id=ids[key],
                artifact_id=artifact_ids[cited] if cited else None,
                reference=source.get("reference"), locator=source.get("locator", {}),
            )))
        for number, link in enumerate(links, 1):
            target = link.get("finding")
            _need(link.get("relation") in RELATIONS, f"Finding {key} has a wrong relation")
            _text(link.get("ref"), "A ref")
            _text(target, "A finding link")
            late.append(Insert(FindingLink(
                **common, id=f"L-{ids[key][2:]}-{number}", finding_id=ids[key],
                relation=link["relation"],
                target_finding_id=ids.get(target, target) if target else None,
                target_ref=link.get("ref"),
            )))
        late.append(Insert(OutboxItem(
            **common, id=f"O-{ids[key][2:]}", topic="finding.added", record_type="finding",
            record_id=ids[key],
        )))
    submission = Submission(
        **common, id=f"S-{root}", execution_id=execution.id, manifest_digest=manifest_digest,
        finding_count=len(findings), artifact_count=len(files),
    )
    if document.get("continuation") is not None:
        plan = _shape(document["continuation"], "continuation")
        _text(plan.get("next_action"), "next_action")
        revision = plan.get("plan_revision", 1)
        _need(type(revision) is int and 0 < revision < 2**31, "plan_revision must be a number from 1")
        for name in ("done", "remaining", "open_questions", "blockers"):
            _need(all(isinstance(entry, str) for entry in _items(plan.get(name, []), name)), f"{name} must have texts")
        body: dict[str, Any] = {
            "workflow_id": execution.workflow_id, "input_digest": execution.input_digest,
            "plan_revision": plan.get("plan_revision", 1), "next_action": plan.get("next_action"),
            **{n: plan.get(n, []) for n in ("done", "remaining", "open_questions", "blockers")},
        }
        late.append(Insert(Continuation(
            **common, **body, id=f"C-{root}", execution_id=execution.id, digest=canonical_digest(body)
        )))
    return submission, [Insert(submission), *records, *late], files


def submit(
    store: SqlStore, artifacts: FolderArtifacts, execution: Execution, folder: Path,
    also: tuple[Operation, ...] = (),
) -> Submission:
    # Sample: Submit E-1. The reply is lost. Submit again. Return the first receipt and add no row.
    submission, operations, files = build(execution, folder)
    held = store.one("submission", execution.tenant, id=submission.id)
    if held is None:
        for name, digest in files.items():
            artifacts.put(execution.tenant, folder / name, digest)
        try:
            # Sample: Another host marks E-1 LOST during this write. It waits for the row. Then its change is refused.
            store.write(*also, *operations)
            held = submission
        except StoreConflictError as error:
            held = store.one("submission", execution.tenant, id=submission.id)
            if held is None:
                raise ManifestError("The store refused the records: " + str(error)) from None
    if held.manifest_digest != submission.manifest_digest:
        raise ManifestError("The receipt has another manifest")
    # Sample: A person deletes the same file of an older box at this moment. Store it again.
    for name, digest in files.items():
        if not artifacts.path(execution.tenant, digest).exists():
            artifacts.put(execution.tenant, folder / name, digest)
    return held
