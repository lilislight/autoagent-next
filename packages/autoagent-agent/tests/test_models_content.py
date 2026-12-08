"""Tests for multimodal sources, content blocks, flat items, and ToolOutput."""

from __future__ import annotations

import base64
from unittest.mock import patch

import pytest
from pydantic import TypeAdapter, ValidationError

from autoagent.agent.models import (
    AssetSource,
    AudioContent,
    DataSource,
    FileContent,
    ImageContent,
    LLMContent,
    LLMItem,
    LLMMessage,
    LLMNativeData,
    LLMProviderItem,
    LLMReasoning,
    LLMSource,
    LLMToolCall,
    LLMToolResult,
    ProviderSource,
    RefusalContent,
    TextContent,
    ToolOutput,
    URLSource,
    VideoContent,
)


def test_url_source_validation() -> None:
    src = URLSource(url="https://example.com/a.png", mime_type="image/png")
    assert src.type == "url"
    assert src.mime_type == "image/png"

    with pytest.raises(ValidationError):
        URLSource(url="data:image/png;base64,AAAA")
    with pytest.raises(ValidationError):
        URLSource(url="https://example.com/has space.png")
    with pytest.raises(ValidationError):
        URLSource(url="https://example.com:99999/a.png")
    with pytest.raises(ValidationError):
        URLSource(url="https://example.com/a.png", mime_type="invalid-mime")


def test_data_source_validates_base64_once_and_does_not_redecode_when_embedded() -> (
    None
):
    payload = base64.b64encode(b"hello-media").decode("ascii")
    src = DataSource(data=payload, mime_type="image/png; charset=binary")
    assert src.data == payload

    # Embedding an already-validated frozen DataSource into ImageContent and
    # LLMMessage must not re-run base64.b64decode.
    with patch(
        "autoagent.agent.models.sources.base64.b64decode",
        side_effect=AssertionError("unexpected re-decode"),
    ):
        image = ImageContent(source=src, detail="high")
        message = LLMMessage(role="user", content=(image,))
    assert message.content == (image,)

    with pytest.raises(ValidationError):
        DataSource(data="not-valid-base64!!!", mime_type="image/png")
    with pytest.raises(ValidationError):
        DataSource(data=payload, mime_type="not_a_mime")


def test_source_discriminated_union_and_native_open_protocol() -> None:
    adapter = TypeAdapter(LLMSource)
    asset = adapter.validate_python(
        {"type": "asset", "uri": "asset://img/1", "mime_type": "image/jpeg"}
    )
    provider = adapter.validate_python(
        {
            "type": "provider",
            "provider_id": "gemini-main",
            "file_id": "files/abc123",
            "mime_type": "application/pdf",
        }
    )
    assert isinstance(asset, AssetSource)
    assert isinstance(provider, ProviderSource)

    native = LLMNativeData(
        provider_id="claude-prod",
        protocol="anthropic.messages",
        payload={"cache_control": {"type": "ephemeral"}},
    )
    assert native.protocol == "anthropic.messages"


def test_multimodal_content_and_video_interval() -> None:
    video = VideoContent(
        source=URLSource(url="https://example.com/clip.mp4"),
        start_seconds=0,
        end_seconds=12.5,
    )
    assert video.start_seconds == 0.0
    assert video.end_seconds == 12.5

    with pytest.raises(ValidationError):
        VideoContent(
            source=URLSource(url="https://example.com/clip.mp4"),
            start_seconds=5,
            end_seconds=5,
        )
    with pytest.raises(ValidationError):
        VideoContent(
            source=URLSource(url="https://example.com/clip.mp4"),
            start_seconds=True,  # type: ignore[arg-type]
        )

    audio = AudioContent(
        source=AssetSource(uri="asset://audio/1", mime_type="audio/wav"),
        transcript="hello",
    )
    doc = FileContent(
        source=ProviderSource(provider_id="openai-1", file_id="file_123"),
        filename="report.pdf",
        detail="high",
    )
    content_adapter = TypeAdapter(tuple[LLMContent, ...])
    roundtripped = content_adapter.validate_python(
        [
            TextContent(text="see attached").model_dump(mode="json"),
            audio.model_dump(mode="json"),
            video.model_dump(mode="json"),
            doc.model_dump(mode="json"),
        ]
    )
    assert len(roundtripped) == 4


def test_message_role_rules_and_cross_provider_items() -> None:
    with pytest.raises(ValidationError):
        LLMMessage(
            role="system",
            content=(ImageContent(source=URLSource(url="https://example.com/x.png")),),
        )
    with pytest.raises(ValidationError):
        LLMMessage(
            role="user",
            content=(RefusalContent(text="cannot comply"),),
        )

    assistant_refusal = LLMMessage(
        role="assistant",
        content=(RefusalContent(text="cannot comply"),),
    )
    call = LLMToolCall(call_id="c1", name="math.add", arguments="{invalid json")
    result = LLMToolResult(
        call_id="c1",
        name="math.add",
        content=(TextContent(text="42"),),
        structured_content={"sum": 42},
    )
    reasoning = LLMReasoning(
        text="step by step",
        summary=("short summary",),
        signature="sig_abc123",
        encrypted_content="enc_xyz",
        redacted=False,
    )
    provider_item = LLMProviderItem(
        provider_type="web_search_call",
        native=LLMNativeData(
            provider_id="gemini-1",
            protocol="google.genai",
            payload={"query": "autoagent"},
        ),
    )
    items_adapter = TypeAdapter(tuple[LLMItem, ...])
    restored = items_adapter.validate_python(
        [
            item.model_dump(mode="json")
            for item in (assistant_refusal, call, result, reasoning, provider_item)
        ]
    )
    assert restored == (assistant_refusal, call, result, reasoning, provider_item)
    assert result.structured_content_present is True


def test_structured_content_presence_distinguishes_absent_from_null() -> None:
    absent = ToolOutput(content=(TextContent(text="ok"),))
    explicit_null = ToolOutput(structured_content=None)

    assert absent.structured_content_present is False
    assert explicit_null.structured_content_present is True

    # Presence flag survives default-inclusive JSON round-trip.
    assert (
        ToolOutput.model_validate(
            absent.model_dump(mode="json")
        ).structured_content_present
        is False
    )
    assert (
        ToolOutput.model_validate(
            explicit_null.model_dump(mode="json")
        ).structured_content_present
        is True
    )

    with pytest.raises(ValidationError):
        ToolOutput(structured_content={"k": 1}, structured_content_present=False)
