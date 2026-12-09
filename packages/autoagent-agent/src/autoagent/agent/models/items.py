"""Flat ordered interaction items for LLM requests and responses."""

from typing import Annotated, Any, Literal

from pydantic import Field

from autoagent.agent.models._base import Model
from autoagent.agent.models.content import LLMContent, LLMNativeData

type LLMRole = Literal["system", "developer", "user", "assistant"]


class LLMMessage(Model):
    """Conversation message item."""

    type: Literal["message"] = "message"
    role: LLMRole
    content: Annotated[tuple[LLMContent, ...], Field(min_length=1)]
    id: str | None = None
    native: LLMNativeData | None = None


class LLMToolCall(Model):
    """Tool invocation item with raw unparsed JSON arguments."""

    type: Literal["tool_call"] = "tool_call"
    call_id: str
    name: str
    arguments: str
    id: str | None = None
    native: LLMNativeData | None = None


class LLMToolResult(Model):
    """Tool execution result bound to a prior tool call."""

    type: Literal["tool_result"] = "tool_result"
    call_id: str
    name: str | None = None
    content: tuple[LLMContent, ...] = ()
    structured_content: Any = None
    is_error: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
    id: str | None = None
    native: LLMNativeData | None = None


class LLMReasoning(Model):
    """Model reasoning item supporting plaintext, summary, signature, and encrypted replay."""

    type: Literal["reasoning"] = "reasoning"
    text: str | None = None
    summary: tuple[str, ...] = ()
    signature: str | None = None
    encrypted_content: str | None = None
    redacted: bool = False
    id: str | None = None
    native: LLMNativeData | None = None


class LLMProviderItem(Model):
    """Provider-specific item preserved without masquerading as a local tool call."""

    type: Literal["provider_item"] = "provider_item"
    provider_type: str
    native: LLMNativeData
    id: str | None = None


type LLMOutputItem = Annotated[
    LLMMessage | LLMToolCall | LLMReasoning | LLMProviderItem,
    Field(discriminator="type"),
]

type LLMItem = Annotated[
    LLMMessage | LLMToolCall | LLMToolResult | LLMReasoning | LLMProviderItem,
    Field(discriminator="type"),
]
