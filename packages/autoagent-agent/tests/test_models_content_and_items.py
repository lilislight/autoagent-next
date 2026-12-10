"""Unit tests for base model, multimodal content blocks, and flat interaction items."""

import pytest
from pydantic import TypeAdapter, ValidationError

from autoagent.agent.models import (
    AudioContent,
    ImageContent,
    LLMContent,
    LLMItem,
    LLMMessage,
    LLMReasoning,
    LLMToolCall,
    LLMToolResult,
    TextContent,
    VideoContent,
)


def test_model_is_mutable_and_forbids_extra_fields() -> None:
    part = TextContent(text="hello")
    part.text = "updated"
    assert part.text == "updated"

    with pytest.raises(ValidationError):
        TextContent(text="hello", unexpected="value")  # type: ignore[call-arg]

    first = LLMToolResult(call_id="c1")
    second = LLMToolResult(call_id="c2")
    first.content.append(TextContent(text="only-first"))
    assert second.content == []


def test_content_round_trip_and_native_data() -> None:
    contents: list[LLMContent] = [
        TextContent(text="See attached", native={"provider": "openai", "index": 0}),
        # Media data is opaque Base64 text; Model does not decode or validate it.
        ImageContent(
            data="not-validated-base64!!!",
            mime_type="image/png",
            native={"detail": "high"},
        ),
        AudioContent(data="V0FW", mime_type="audio/wav", native={"id": "aud_1"}),
        VideoContent(data="TVA0", mime_type="video/mp4"),
    ]

    adapter = TypeAdapter(list[LLMContent])
    dumped_py = adapter.dump_python(contents, mode="json")
    restored_py = adapter.validate_python(dumped_py)
    assert restored_py == contents
    assert [type(part) for part in restored_py] == [
        TextContent,
        ImageContent,
        AudioContent,
        VideoContent,
    ]

    restored_json = adapter.validate_json(adapter.dump_json(contents))
    assert restored_json == contents


def test_items_round_trip_native_and_removed_restrictions() -> None:
    items: list[LLMItem] = [
        LLMMessage(role="system", content=[TextContent(text="Be helpful.")]),
        LLMMessage(role="developer", content=[]),
        LLMMessage(
            role="user",
            content=[
                TextContent(text="Inspect"),
                ImageContent(data="aW1n", mime_type="image/jpeg"),
            ],
            native={"role_alias": "user"},
        ),
        LLMReasoning(
            text=None,
            native={
                "protocol": "openai.responses",
                "encrypted_content": "gAAAA_opaque",
            },
        ),
        LLMReasoning(text="Step 1", native={"signature": "sig_reasoning"}),
        LLMToolCall(
            call_id="call_1",
            name="search",
            arguments='{"query": "unterminated json',
            native={"thought_signature": "sig_tc_1"},
        ),
        LLMToolResult(call_id="call_1"),
        LLMToolResult(
            call_id="call_2",
            name="search",
            content=[TextContent(text="found")],
            is_error=True,
            native={"exit_code": 1},
        ),
    ]

    adapter = TypeAdapter(list[LLMItem])
    restored_py = adapter.validate_python(adapter.dump_python(items, mode="json"))
    assert restored_py == items
    assert [type(item) for item in restored_py] == [
        LLMMessage,
        LLMMessage,
        LLMMessage,
        LLMReasoning,
        LLMReasoning,
        LLMToolCall,
        LLMToolResult,
        LLMToolResult,
    ]
    assert adapter.validate_json(adapter.dump_json(items)) == items
