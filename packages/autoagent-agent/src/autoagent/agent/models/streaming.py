"""Discriminated union streaming events for LLM observation."""

from typing import Annotated, Literal

from pydantic import Field, field_validator

from autoagent.agent.models._base import Model
from autoagent.agent.models.items import LLMMessage, LLMOutputItem
from autoagent.agent.models.llm import LLMResponse

type LLMStreamDeltaKind = Literal[
    "text",
    "reasoning",
    "reasoning_summary",
    "tool_arguments",
    "audio",
    "audio_transcript",
]


class LLMStreamDelta(Model):
    """Incremental text or payload fragment emitted during streaming."""

    type: Literal["delta"] = "delta"
    item_key: str
    kind: LLMStreamDeltaKind
    delta: str
    content_index: int | None = None


class LLMStreamItem(Model):
    """Complete output item emitted once ready during streaming."""

    type: Literal["item"] = "item"
    item_key: str
    item: LLMOutputItem

    @field_validator("item")
    @classmethod
    def _validate_assistant_message(cls, item: LLMOutputItem) -> LLMOutputItem:
        if isinstance(item, LLMMessage) and item.role != "assistant":
            raise ValueError("LLMStreamItem messages must have role 'assistant'")
        return item


class LLMStreamCompleted(Model):
    """Terminal streaming event carrying the authoritative LLM response."""

    type: Literal["completed"] = "completed"
    response: LLMResponse


type LLMStreamChunk = Annotated[
    LLMStreamDelta | LLMStreamItem | LLMStreamCompleted,
    Field(discriminator="type"),
]
