from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    INVALID_INPUT = "INVALID_INPUT"
    UNLISTED_TOOL = "UNLISTED_TOOL"
    EXTRA_FIELD = "EXTRA_FIELD"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    GRANT_REVOKED = "GRANT_REVOKED"
    ARGUMENT_MISMATCH = "ARGUMENT_MISMATCH"
    CANCELLED = "CANCELLED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    UNKNOWN_OUTCOME = "UNKNOWN_OUTCOME"
    UNPROTECTED_WRITE = "UNPROTECTED_WRITE"
    RESPONSE_TOO_LARGE = "RESPONSE_TOO_LARGE"
    STALLED = "STALLED"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
    TOOL_ERROR = "TOOL_ERROR"
    UNSAFE_TRACE = "UNSAFE_TRACE"


class AgencutionError(Exception):
    def __init__(self, code: ErrorCode, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        # Never embed raw arguments or sensitive payloads in exception text.
        super().__init__(f"{code.value}: {detail}" if detail else code.value)
