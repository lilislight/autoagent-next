"""Tool execution output model prior to call_id binding."""

from typing import Any

from pydantic import Field

from autoagent.agent.models._base import Model
from autoagent.agent.models.content import LLMContent


class ToolOutput(Model):
    """Result returned by a tool implementation before binding to an LLMToolResult."""

    content: tuple[LLMContent, ...] = ()
    structured_content: Any = None
    is_error: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
