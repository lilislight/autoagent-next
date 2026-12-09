"""Vendor-neutral multimodal sources, content blocks, and native payloads."""

from typing import Annotated, Any, Literal

from pydantic import Field

from autoagent.agent.models._base import Model


class LLMNativeData(Model):
    """Protocol-specific payload preserved for lossless replay."""

    provider_id: str
    protocol: str
    payload: Any


class URLSource(Model):
    """Remote URL media source."""

    type: Literal["url"] = "url"
    url: str
    mime_type: str | None = None


class DataSource(Model):
    """Inline Base64-encoded media source (not decoded on construction)."""

    type: Literal["data"] = "data"
    data: str
    mime_type: str


class AssetSource(Model):
    """Application-managed media asset URI reference."""

    type: Literal["asset"] = "asset"
    uri: str
    mime_type: str | None = None


class ProviderSource(Model):
    """Provider-managed file identifier reference."""

    type: Literal["provider"] = "provider"
    provider_id: str
    file_id: str
    mime_type: str | None = None


type LLMSource = Annotated[
    URLSource | DataSource | AssetSource | ProviderSource,
    Field(discriminator="type"),
]


class TextContent(Model):
    """Plain text content block."""

    type: Literal["text"] = "text"
    text: str
    annotations: tuple[dict[str, Any], ...] = ()
    native: LLMNativeData | None = None


class ImageContent(Model):
    """Image content block."""

    type: Literal["image"] = "image"
    source: LLMSource
    detail: str | None = None
    native: LLMNativeData | None = None


class AudioContent(Model):
    """Audio content block."""

    type: Literal["audio"] = "audio"
    source: LLMSource
    transcript: str | None = None
    native: LLMNativeData | None = None


class VideoContent(Model):
    """Video content block."""

    type: Literal["video"] = "video"
    source: LLMSource
    start_seconds: float | None = None
    end_seconds: float | None = None
    native: LLMNativeData | None = None


class FileContent(Model):
    """Generic file content block."""

    type: Literal["file"] = "file"
    source: LLMSource
    filename: str | None = None
    detail: str | None = None
    native: LLMNativeData | None = None


LLMMediaContent = ImageContent | AudioContent | VideoContent | FileContent

type LLMContent = Annotated[
    TextContent | ImageContent | AudioContent | VideoContent | FileContent,
    Field(discriminator="type"),
]
