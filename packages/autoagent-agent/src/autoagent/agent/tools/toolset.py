"""Pure mutable Tool collection keyed by unique tool definition name."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from typing import Any, TypeVar

from autoagent.agent.models import LLMToolDefinition
from autoagent.agent.tools.tool import Tool, as_tool

T = TypeVar("T")


class ToolSet:
    """Pure mutable collection of Tools keyed by unique definition.name.

    ToolSet only manages tool registration, lookup, and definition export.
    Execution and permission evaluation live outside ToolSet.
    """

    def __init__(self, tools: Iterable[Tool | Callable[..., Any]] = ()) -> None:
        self._tools: dict[str, Tool] = {}
        for item in tools:
            self.add(item)

    def _register(self, item: Tool | Callable[..., Any]) -> tuple[str, Tool]:
        tool_obj = as_tool(item)
        name = tool_obj.definition.name
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Tool definition.name must be a non-empty string.")
        return name, tool_obj

    def add(self, item: Tool | Callable[..., Any]) -> Tool:
        """Register a Tool or callable; fails if a tool with the same name exists."""
        name, tool_obj = self._register(item)
        if name in self._tools:
            raise ValueError(f"Duplicate tool name: {name!r}")
        self._tools[name] = tool_obj
        return tool_obj

    def replace(self, item: Tool | Callable[..., Any]) -> Tool:
        """Explicitly replace an existing tool with the same definition.name."""
        name, tool_obj = self._register(item)
        if name not in self._tools:
            raise KeyError(f"Cannot replace unknown tool: {name!r}")
        self._tools[name] = tool_obj
        return tool_obj

    def remove(self, name: str) -> Tool:
        """Remove and return the tool registered under name."""
        if name not in self._tools:
            raise KeyError(name)
        return self._tools.pop(name)

    def get(self, name: str, default: T | None = None) -> Tool | T | None:
        """Return the tool registered under name, or default if absent."""
        return self._tools.get(name, default)

    @property
    def definitions(self) -> tuple[LLMToolDefinition, ...]:
        """Return a snapshot tuple of detached tool definitions."""
        return tuple(
            tool_obj.definition.model_copy(deep=True)
            for tool_obj in self._tools.values()
        )

    def keys(self) -> Iterable[str]:
        return self._tools.keys()

    def values(self) -> Iterable[Tool]:
        return self._tools.values()

    def items(self) -> Iterable[tuple[str, Tool]]:
        return self._tools.items()

    def __getitem__(self, name: str) -> Tool:
        return self._tools[name]

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def __iter__(self) -> Iterator[str]:
        return iter(self._tools)

    def __len__(self) -> int:
        return len(self._tools)
