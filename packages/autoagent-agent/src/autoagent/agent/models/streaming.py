"""Portable streaming observations with an authoritative terminal response."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from ._base import Model, NonEmpty, StrictInt, StrictStr
from .items import LLMOutputItem
from .llm import LLMResponse

LLMStreamDeltaKind = Literal[
    "text",
    "refusal",
    "reasoning",
    "reasoning_summary",
    "tool_arguments",
    "audio",
    "audio_transcript",
]


class LLMStreamDelta(Model):
    """An incremental observation for an in-flight output item.

    item_key is stable within one stream regardless of whether the underlying
    protocol exposes numeric output indices. content_index is optional and
    populated when the protocol provides one.
    """

    type: Literal["delta"] = "delta"
    item_key: NonEmpty
    kind: LLMStreamDeltaKind
    delta: StrictStr
    content_index: StrictInt | None = Field(default=None, ge=0)


class LLMStreamItem(Model):
    """A completed output item emitted before stream termination."""

    type: Literal["item"] = "item"
    item_key: NonEmpty
    item: LLMOutputItem


class LLMStreamCompleted(Model):
    """The authoritative terminal response for a completed stream."""

    type: Literal["completed"] = "completed"
    response: LLMResponse


LLMStreamChunk = Annotated[
    LLMStreamDelta | LLMStreamItem | LLMStreamCompleted,
    Field(discriminator="type"),
]

__all__ = [
    "LLMStreamChunk",
    "LLMStreamCompleted",
    "LLMStreamDelta",
    "LLMStreamDeltaKind",
    "LLMStreamItem",
]
