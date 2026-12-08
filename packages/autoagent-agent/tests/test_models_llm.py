"""Tests for vendor-neutral LLMRequest, LLMResponse, LLMUsage, and streaming."""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from autoagent.agent.models import (
    ImageContent,
    LLMAudioOutput,
    LLMImageOutput,
    LLMJsonSchemaFormat,
    LLMMessage,
    LLMNamedToolChoice,
    LLMOutputOptions,
    LLMProviderOptions,
    LLMReasoning,
    LLMReasoningOptions,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    LLMToolCall,
    LLMToolDefinition,
    LLMUsage,
    RefusalContent,
    TextContent,
    URLSource,
)


def test_llm_request_vendor_neutral_roundtrip() -> None:
    tool = LLMToolDefinition(
        name="mcp.fs:read_file",
        description="Read a file from workspace",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
    )
    req = LLMRequest(
        model="claude-sonnet-4-5",
        instructions=(TextContent(text="Be concise."),),
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
        streaming=True,
        routing={"tenant": "t1"},
        reasoning=LLMReasoningOptions(enabled=True, budget_tokens=2048),
        tools=(tool,),
        tool_choice=LLMNamedToolChoice(name="mcp.fs:read_file"),
        parallel_tool_calls=False,
        max_output_tokens=1024,
        temperature=0,
        top_p=0.9,
        stop_sequences=("END",),
        output_options=LLMOutputOptions(
            modalities=("text", "image"),
            image=LLMImageOutput(size="1024x1024", format="png"),
        ),
        provider_options=LLMProviderOptions(
            protocol="anthropic.messages",
            provider_id="anthropic-main",
            values={"betas": ["interleaved-thinking-2025-05-14"]},
        ),
    )

    as_dict = req.model_dump(mode="json")
    assert LLMRequest.model_validate(as_dict) == req
    assert LLMRequest.model_validate_json(req.model_dump_json()) == req


def test_llm_request_validation_invariants() -> None:
    base_msg = (LLMMessage(role="user", content=(TextContent(text="hi"),)),)
    tool = LLMToolDefinition(name="search", parameters={"type": "object"})

    with pytest.raises(ValidationError):
        LLMRequest(input=base_msg, tools=(tool, tool))
    with pytest.raises(ValidationError):
        LLMRequest(input=base_msg, tool_choice="required")
    with pytest.raises(ValidationError):
        LLMRequest(
            input=base_msg, tools=(tool,), tool_choice=LLMNamedToolChoice(name="other")
        )
    with pytest.raises(ValidationError):
        LLMRequest(input=base_msg, instructions=())
    with pytest.raises(ValidationError):
        LLMRequest(input=base_msg, stop_sequences=())
    with pytest.raises(ValidationError):
        LLMReasoningOptions(enabled=False, budget_tokens=1024)
    with pytest.raises(ValidationError):
        LLMOutputOptions(modalities=("text",), image=LLMImageOutput(size="512x512"))
    with pytest.raises(ValidationError):
        LLMOutputOptions(
            modalities=("text",),
            audio=LLMAudioOutput(voice="alloy", format="wav"),
        )
    with pytest.raises(ValidationError):
        LLMProviderOptions(protocol="google.genai", values={"temperature": 0.5})
    with pytest.raises(ValidationError):
        LLMToolDefinition(name="bad", parameters={"type": "array"})
    with pytest.raises(ValidationError):
        LLMRequest(input=base_msg, max_output_tokens=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        LLMRequest(input=base_msg, routing={"bad": float("nan")})


def test_llm_response_properties_and_usage_cache_write() -> None:
    img = ImageContent(source=URLSource(url="https://example.com/out.png"))
    resp = LLMResponse(
        model="gemini-2.5-pro",
        output=(
            LLMReasoning(text="thinking...", signature="sig_1"),
            LLMMessage(
                role="assistant",
                content=(TextContent(text="hello "), img, RefusalContent(text="no")),
            ),
            LLMToolCall(call_id="c1", name="run", arguments="{}"),
        ),
        finish_reason="tool_calls",
        usage=LLMUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            reasoning_tokens=20,
            cache_read_tokens=40,
            cache_write_tokens=60,
        ),
        provider_response_id="resp_1",
    )

    assert resp.text == "hello "
    assert len(resp.tool_calls) == 1
    assert len(resp.reasoning) == 1
    assert resp.media == (img,)
    assert resp.usage is not None
    assert resp.usage.cache_write_tokens == 60

    with pytest.raises(ValidationError):
        LLMResponse(
            model="m",
            output=(LLMMessage(role="user", content=(TextContent(text="x"),)),),
            finish_reason="stop",
        )


def test_streaming_discriminated_union() -> None:
    adapter = TypeAdapter(LLMStreamChunk)
    resp = LLMResponse(
        model="m",
        output=(LLMMessage(role="assistant", content=(TextContent(text="ok"),)),),
        finish_reason="stop",
    )

    chunks = (
        LLMStreamDelta(item_key="i0", kind="text", delta="o", content_index=0),
        LLMStreamItem(
            item_key="i0",
            item=LLMMessage(role="assistant", content=(TextContent(text="ok"),)),
        ),
        LLMStreamCompleted(response=resp),
    )

    for chunk in chunks:
        restored = adapter.validate_python(chunk.model_dump(mode="json"))
        assert restored == chunk

    with pytest.raises(ValidationError):
        adapter.validate_python({"type": "delta", "item_key": "i0"})


def test_json_schema_format_from_type() -> None:
    from pydantic import BaseModel

    class Answer(BaseModel):
        summary: str
        score: int

    fmt = LLMJsonSchemaFormat.from_type(Answer)
    assert fmt.name == "Answer"
    assert fmt.json_schema["type"] == "object"
