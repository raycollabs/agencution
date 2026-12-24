from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from agencution.contracts import ToolSpec

ToolHandler = Callable[[Mapping[str, Any]], Mapping[str, Any]]


@dataclass(frozen=True)
class ToolEntry:
    spec: ToolSpec
    handler: ToolHandler
    drained: bool = False


class ToolRegistry:
    # Explicit registry supporting registration, replacement, and versioned draining.
    def __init__(self) -> None:
        self._entries: dict[str, ToolEntry] = {}

    def register(self, spec: ToolSpec, handler: ToolHandler) -> None:
        if spec.name in self._entries:
            raise ValueError(f"tool {spec.name!r} already registered")
        self._entries[spec.name] = ToolEntry(spec=spec, handler=handler, drained=False)

    def replace(self, spec: ToolSpec, handler: ToolHandler) -> None:
        self._entries[spec.name] = ToolEntry(spec=spec, handler=handler, drained=False)

    def drain(self, name: str, version: str | None = None) -> bool:
        entry = self._entries.get(name)
        if entry is None:
            return False
        if version is not None and entry.spec.version != version:
            return False
        self._entries[name] = ToolEntry(spec=entry.spec, handler=entry.handler, drained=True)
        return True

    def get(self, name: str) -> ToolEntry | None:
        entry = self._entries.get(name)
        if entry is None or entry.drained:
            return None
        return entry
