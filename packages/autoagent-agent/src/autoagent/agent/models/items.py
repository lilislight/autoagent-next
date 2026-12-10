"""Flat interaction items shared across LLM requests, responses, and streams."""

from typing import Annotated, Literal

from pydantic import Field

from autoagent.agent.models._base import Model
from autoagent.agent.models.content import LLMContent
from autoagent.core import JsonValue

LLMRole = Literal["system", "developer", "user", "assistant"]


class LLMMessage(Model):
    """Role-tagged message containing multimodal content parts."""

    type: Literal["message"] = "message"
    role: LLMRole
    content: list[LLMContent]
    native: dict[str, JsonValue] | None = None


class LLMToolCall(Model):
    """Model-emitted tool invocation retaining raw arguments text."""

    type: Literal["tool_call"] = "tool_call"
    call_id: str
    name: str
    arguments: str
    native: dict[str, JsonValue] | None = None


class LLMToolResult(Model):
    """Tool execution outcome linked to a prior LLMToolCall by call_id."""

    type: Literal["tool_result"] = "tool_result"
    call_id: str
    name: str | None = None
    content: list[LLMContent] = Field(default_factory=list)
    is_error: bool = False
    native: dict[str, JsonValue] | None = None


class LLMReasoning(Model):
    """Optional visible reasoning text and/or provider-native reasoning state."""

    type: Literal["reasoning"] = "reasoning"
    text: str | None = None
    native: dict[str, JsonValue] | None = None


LLMItem = Annotated[
    LLMMessage | LLMToolCall | LLMToolResult | LLMReasoning,
    Field(discriminator="type"),
]
