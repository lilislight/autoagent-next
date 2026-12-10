"""Multimodal content blocks for LLM messages and tool results."""

from typing import Annotated, Literal

from pydantic import Field

from autoagent.agent.models._base import Model
from autoagent.core import JsonValue


class TextContent(Model):
    """Plain text content part."""

    type: Literal["text"] = "text"
    text: str
    native: dict[str, JsonValue] | None = None


class ImageContent(Model):
    """Base64-encoded image content part."""

    type: Literal["image"] = "image"
    data: str
    mime_type: str
    native: dict[str, JsonValue] | None = None


class AudioContent(Model):
    """Base64-encoded audio content part."""

    type: Literal["audio"] = "audio"
    data: str
    mime_type: str
    native: dict[str, JsonValue] | None = None


class VideoContent(Model):
    """Base64-encoded video content part."""

    type: Literal["video"] = "video"
    data: str
    mime_type: str
    native: dict[str, JsonValue] | None = None


LLMContent = Annotated[
    TextContent | ImageContent | AudioContent | VideoContent,
    Field(discriminator="type"),
]
