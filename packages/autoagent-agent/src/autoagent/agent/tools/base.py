"""Protocol interface for executable LLM tools."""

from typing import Any, Protocol

from autoagent.agent.models import LLMToolCall, LLMToolDefinition, LLMToolResult
from autoagent.agent.tools.policy import OperationResolver, ToolPolicy


class Tool(Protocol):
    """Uniform async execution and policy-binding contract for a single LLM tool."""

    @property
    def definition(self) -> LLMToolDefinition: ...

    policies: list[ToolPolicy]
    default_policy: ToolPolicy | None
    operation_resolver: OperationResolver | None

    def parse_arguments(self, call: LLMToolCall) -> dict[str, Any]: ...

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult: ...
