from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Protocol

from agencution.contracts.types import PrincipalScope, ToolCall, ToolGrant, ToolStatus


class ClockPort(Protocol):
    def now_iso(self) -> str: ...


class AuthorizationPort(Protocol):
    def check(
        self, scope: PrincipalScope, call: ToolCall, args_digest: str
    ) -> ToolGrant | None: ...


class DurableEffectPort(Protocol):
    def execute(
        self,
        call: ToolCall,
        args_digest: str,
        handler: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    ) -> tuple[ToolStatus, Mapping[str, Any] | None, str]: ...
