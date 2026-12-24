from __future__ import annotations

import hashlib
import json
from typing import Any

from agencution.contracts.errors import AgencutionError, ErrorCode


def canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    except (TypeError, ValueError) as exc:
        raise AgencutionError(ErrorCode.INVALID_ARGUMENT, type(exc).__name__) from None


def canonical_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()
