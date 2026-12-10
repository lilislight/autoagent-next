"""Mutable collection of uniquely named Tool instances."""

from collections.abc import Iterable, Iterator

from autoagent.agent.models import LLMToolDefinition
from autoagent.agent.tools.base import Tool


class ToolSet:
    """Mutable collection of tools keyed by exact ``tool.definition.name``."""

    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        self._tools: dict[str, Tool] = {}
        for item in tools:
            self.add(item)

    def add(self, tool: Tool) -> None:
        """Register ``tool``; raise ValueError if its name is already present."""
        name = tool.definition.name
        if name in self._tools:
            raise ValueError(f"Duplicate tool name: {name!r}")
        self._tools[name] = tool

    def remove(self, name: str) -> None:
        """Remove a tool by exact name; raise KeyError if absent."""
        del self._tools[name]

    def get(self, name: str) -> Tool | None:
        """Return the registered tool for ``name``, or None if absent."""
        return self._tools.get(name)

    @property
    def definitions(self) -> list[LLMToolDefinition]:
        """Return a fresh list of tool definitions in registration order."""
        return [item.definition for item in self._tools.values()]

    def __iter__(self) -> Iterator[Tool]:
        return iter(self._tools.values())

    def __len__(self) -> int:
        return len(self._tools)
