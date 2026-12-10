"""Protocol interface for executable LLM tools."""

from typing import Protocol

from autoagent.agent.models import LLMToolCall, LLMToolDefinition, LLMToolResult


class Tool(Protocol):
    """Uniform async execution contract for a single LLM tool."""

    @property
    def definition(self) -> LLMToolDefinition: ...

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult: ...
