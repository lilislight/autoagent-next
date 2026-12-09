"""Unit tests for base model, multimodal sources/content, and items."""

import pytest
from pydantic import TypeAdapter, ValidationError

import autoagent.agent.models as models_pkg
from autoagent.agent.models import (
    AssetSource,
    AudioContent,
    DataSource,
    FileContent,
    ImageContent,
    LLMContent,
    LLMItem,
    LLMMediaContent,
    LLMMessage,
    LLMNativeData,
    LLMProviderItem,
    LLMReasoning,
    LLMSource,
    LLMToolCall,
    LLMToolResult,
    ProviderSource,
    TextContent,
    URLSource,
    VideoContent,
)


def test_model_is_frozen_and_forbids_extra_fields() -> None:
    part = TextContent(text="hello")
    with pytest.raises(ValidationError):
        part.text = "changed"  # type: ignore[misc]

    with pytest.raises(ValidationError):
        TextContent(text="hello", unexpected="value")  # type: ignore[call-arg]


def test_sources_and_multimodal_content_round_trip() -> None:
    native = LLMNativeData(
        provider_id="custom-vendor",
        protocol="custom.protocol.v1",
        payload={"opaque": [1, 2, {"flag": True}]},
    )
    # DataSource must not decode Base64 at construction time.
    raw_source = DataSource(data="not-validated-base64!!!", mime_type="image/png")

    contents: tuple[LLMContent, ...] = (
        TextContent(
            text="See attached media",
            annotations=({"type": "citation", "start": 0, "end": 3},),
            native=native,
        ),
        ImageContent(source=raw_source, detail="high", native=native),
        AudioContent(
            source=URLSource(url="https://example.com/a.mp3", mime_type="audio/mpeg"),
            transcript="hello audio",
        ),
        VideoContent(
            source=AssetSource(uri="asset://clip-1", mime_type="video/mp4"),
            start_seconds=1.5,
            end_seconds=10.0,
        ),
        FileContent(
            source=ProviderSource(
                provider_id="anthropic",
                file_id="file_123",
                mime_type="application/pdf",
            ),
            filename="spec.pdf",
            detail="auto",
        ),
    )

    assert not isinstance(contents[0], LLMMediaContent)
    assert all(isinstance(part, LLMMediaContent) for part in contents[1:])

    source_adapter = TypeAdapter(LLMSource)
    for media_part in contents[1:]:
        dumped_src = source_adapter.dump_python(media_part.source, mode="json")
        assert source_adapter.validate_python(dumped_src) == media_part.source

    content_adapter = TypeAdapter(tuple[LLMContent, ...])
    dumped = content_adapter.dump_python(contents, mode="json")
    assert content_adapter.validate_python(dumped) == contents
    dumped_json = content_adapter.dump_json(contents)
    assert content_adapter.validate_json(dumped_json) == contents


def test_flat_items_and_tool_output_round_trip() -> None:
    native = LLMNativeData(
        provider_id="openai",
        protocol="openai.responses",
        payload={"type": "web_search_call", "status": "completed"},
    )
    items: tuple[LLMItem, ...] = (
        LLMMessage(
            role="developer",
            content=(TextContent(text="Follow instructions."),),
            id="msg-dev",
        ),
        LLMMessage(
            role="user",
            content=(
                TextContent(text="Inspect image"),
                ImageContent(source=URLSource(url="https://example.com/img.jpg")),
            ),
        ),
        LLMReasoning(
            text="Thinking step by step",
            summary=("checked input",),
            signature="sig_abc",
            encrypted_content="enc_xyz",
            redacted=False,
            id="rsn-1",
        ),
        LLMToolCall(
            call_id="call_1",
            name="search",
            arguments='{"q": "broken json',
            id="tc-1",
        ),
        LLMToolResult(
            call_id="call_1",
            name="search",
            content=(
                TextContent(text='{"hits": [1, 2], "empty": null}'),
                FileContent(
                    source=AssetSource(uri="asset://out.csv"), filename="out.csv"
                ),
            ),
            is_error=False,
            id="tr-1",
        ),
        LLMProviderItem(
            provider_type="web_search_call",
            native=native,
            id="pi-1",
        ),
    )

    item_adapter = TypeAdapter(tuple[LLMItem, ...])
    assert (
        item_adapter.validate_python(item_adapter.dump_python(items, mode="json"))
        == items
    )
    assert item_adapter.validate_json(item_adapter.dump_json(items)) == items


def test_tool_result_output_contract_rejects_removed_fields() -> None:
    assert not hasattr(models_pkg, "ToolOutput")
    with pytest.raises(ValidationError):
        LLMToolResult(call_id="c1", structured_content={"ok": True})  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        LLMToolResult(call_id="c1", metadata={"latency_ms": 12})  # type: ignore[call-arg]


def test_llm_message_rejects_empty_content() -> None:
    with pytest.raises(ValidationError):
        LLMMessage(role="user", content=())
