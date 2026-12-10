"""Streaming chunks emitted during incremental LLM responses."""

from typing import Annotated, Literal

from pydantic import Field

from autoagent.agent.models._base import Model
from autoagent.agent.models.items import LLMItem
from autoagent.agent.models.llm import LLMResponse


class LLMStreamDelta(Model):
    """Incremental text, reasoning, or tool-argument delta for an item."""

    type: Literal["delta"] = "delta"
    item_key: str
    kind: str
    delta: str
    content_index: int | None = None


class LLMStreamItem(Model):
    """Completed interaction item emitted during streaming."""

    type: Literal["item"] = "item"
    item_key: str
    item: LLMItem


class LLMStreamCompleted(Model):
    """Final authoritative response terminating a stream."""

    type: Literal["completed"] = "completed"
    response: LLMResponse


LLMStreamChunk = Annotated[
    LLMStreamDelta | LLMStreamItem | LLMStreamCompleted,
    Field(discriminator="type"),
]
