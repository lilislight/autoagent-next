"""Unit tests for LLM request/response contracts, structured parsing, and streaming."""

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from autoagent.agent.models import (
    AssetSource,
    AudioContent,
    ImageContent,
    LLMJsonFormat,
    LLMJsonSchemaFormat,
    LLMMessage,
    LLMNamedToolChoice,
    LLMNativeData,
    LLMOutputOptions,
    LLMProviderItem,
    LLMProviderOptions,
    LLMReasoning,
    LLMReasoningOptions,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    LLMStructuredOutputError,
    LLMTextFormat,
    LLMToolCall,
    LLMToolDefinition,
    LLMUsage,
    TextContent,
    URLSource,
)


class Answer(BaseModel):
    summary: str
    score: int


def test_llm_request_round_trip_and_extensibility() -> None:
    schema_format = LLMJsonSchemaFormat.from_type(
        Answer,
        description="Structured answer",
    )
    assert schema_format.name == "Answer"
    assert schema_format.strict is True
    assert schema_format.json_schema["type"] == "object"

    req = LLMRequest(
        model="claude-sonnet",
        instructions=(TextContent(text="Be concise."),),
        input=(LLMMessage(role="user", content=(TextContent(text="Summarize."),)),),
        streaming=True,
        routing={"tenant": "t1", "tier": "priority"},
        reasoning=LLMReasoningOptions(enabled=True, effort="high", budget_tokens=2048),
        tools=(
            LLMToolDefinition(
                name="lookup",
                description="Look up a record",
                parameters={"type": "object", "properties": {"id": {"type": "string"}}},
                strict=True,
            ),
        ),
        tool_choice=LLMNamedToolChoice(name="lookup"),
        parallel_tool_calls=False,
        max_output_tokens=1024,
        temperature=0.2,
        top_p=0.9,
        stop_sequences=("END",),
        output_options=LLMOutputOptions(
            modalities=("text", "image", "audio"),
            text_format=schema_format,
            audio={"voice": "alloy", "format": "wav"},
            image={"size": "1024x1024"},
        ),
        provider_options=(
            LLMProviderOptions(
                protocol="anthropic.messages",
                provider_id="anthropic-main",
                values={"temperature": 0.1, "beta_flag": True},
            ),
            LLMProviderOptions(
                protocol="google.genai",
                values={"safety_settings": []},
            ),
        ),
    )

    assert LLMRequest.model_validate(req.model_dump(mode="json")) == req
    assert LLMRequest.model_validate_json(req.model_dump_json()) == req

    # Also verify string instructions, literal tool_choice, and other text formats.
    for text_format in (LLMTextFormat(), LLMJsonFormat()):
        simple = LLMRequest(
            model="gpt-5",
            instructions="Plain instructions",
            input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
            tool_choice="auto",
            output_options=LLMOutputOptions(text_format=text_format),
        )
        assert LLMRequest.model_validate_json(simple.model_dump_json()) == simple


def test_llm_request_basic_validation() -> None:
    with pytest.raises(ValidationError):
        LLMRequest(model="gpt-5", input=())

    dup_tool = LLMToolDefinition(name="calc", parameters={"type": "object"})
    with pytest.raises(ValidationError, match="unique"):
        LLMRequest(
            model="gpt-5",
            input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
            tools=(dup_tool, dup_tool),
        )


def test_json_schema_format_from_generic_type() -> None:
    fmt = LLMJsonSchemaFormat.from_type(list[Answer], name="answer_list", strict=False)
    assert fmt.name == "answer_list"
    assert fmt.strict is False
    assert fmt.json_schema["type"] == "array"


def test_llm_response_properties_round_trip_and_role_check() -> None:
    img = ImageContent(source=URLSource(url="https://example.com/out.png"))
    aud = AudioContent(source=AssetSource(uri="asset://speech.wav"), transcript="hi")
    rsn = LLMReasoning(text="step 1", signature="sig_1")
    tc = LLMToolCall(call_id="c1", name="fetch", arguments='{"url":"https://a.test"}')
    provider_item = LLMProviderItem(
        provider_type="code_execution",
        native=LLMNativeData(
            provider_id="google",
            protocol="google.genai",
            payload={"outcome": "ok"},
        ),
    )

    resp = LLMResponse(
        model="gemini-2.5-pro",
        output=(
            rsn,
            LLMMessage(
                role="assistant",
                content=(TextContent(text="Hello "), img),
            ),
            tc,
            LLMMessage(
                role="assistant",
                content=(TextContent(text="world"), aud),
            ),
            provider_item,
        ),
        finish_reason="tool_calls",
        usage=LLMUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            reasoning_tokens=20,
            cache_read_tokens=10,
            cache_write_tokens=5,
            native={"raw_total": 150},
        ),
        provider_response_id="resp_123",
        provider_metadata={"region": "us-central1"},
    )

    assert resp.text == "Hello world"
    assert resp.tool_calls == (tc,)
    assert resp.reasoning == (rsn,)
    assert resp.media == (img, aud)

    assert LLMResponse.model_validate(resp.model_dump(mode="json")) == resp
    assert LLMResponse.model_validate_json(resp.model_dump_json()) == resp

    for invalid_role in ("system", "developer", "user"):
        with pytest.raises(ValidationError, match="assistant"):
            LLMResponse(
                model="gpt-5",
                output=(
                    LLMMessage(
                        role=invalid_role,  # type: ignore[arg-type]
                        content=(TextContent(text="nope"),),
                    ),
                ),
                finish_reason="stop",
            )


def test_llm_response_parse_success_and_error_cases() -> None:
    ok_resp = LLMResponse(
        model="gpt-5",
        output=(
            LLMMessage(
                role="assistant",
                content=(TextContent(text='{"summary": "all good", "score": 9}'),),
            ),
        ),
        finish_reason="stop",
    )
    parsed = ok_resp.parse(Answer)
    assert parsed == Answer(summary="all good", score=9)

    list_resp = LLMResponse(
        model="gpt-5",
        output=(
            LLMMessage(
                role="assistant",
                content=(
                    TextContent(
                        text='[{"summary": "a", "score": 1}, {"summary": "b", "score": 2}]'
                    ),
                ),
            ),
        ),
        finish_reason="stop",
    )
    assert list_resp.parse(list[Answer]) == [
        Answer(summary="a", score=1),
        Answer(summary="b", score=2),
    ]

    refused_resp = LLMResponse(
        model="gpt-5",
        output=(
            LLMMessage(
                role="assistant",
                content=(TextContent(text='{"summary": "ignored", "score": 1}'),),
            ),
        ),
        finish_reason="content_filter",
        refusal="Cannot comply with safety policy.",
    )
    with pytest.raises(LLMStructuredOutputError, match="refused"):
        refused_resp.parse(Answer)

    empty_resp = LLMResponse(model="gpt-5", output=(), finish_reason="stop")
    with pytest.raises(LLMStructuredOutputError, match="no text"):
        empty_resp.parse(Answer)

    bad_json_resp = LLMResponse(
        model="gpt-5",
        output=(
            LLMMessage(role="assistant", content=(TextContent(text="{bad json"),)),
        ),
        finish_reason="length",
    )
    with pytest.raises(LLMStructuredOutputError) as exc_info:
        bad_json_resp.parse(Answer)
    assert isinstance(exc_info.value.__cause__, ValidationError)

    mismatch_resp = LLMResponse(
        model="gpt-5",
        output=(
            LLMMessage(
                role="assistant",
                content=(TextContent(text='{"summary": "missing score"}'),),
            ),
        ),
        finish_reason="stop",
    )
    with pytest.raises(LLMStructuredOutputError) as mismatch_info:
        mismatch_resp.parse(Answer)
    assert isinstance(mismatch_info.value.__cause__, ValidationError)


def test_streaming_chunks_round_trip_and_role_consistency() -> None:
    response = LLMResponse(
        model="gpt-5",
        output=(LLMMessage(role="assistant", content=(TextContent(text="hello"),)),),
        finish_reason="stop",
    )
    chunks: tuple[LLMStreamChunk, ...] = (
        LLMStreamDelta(item_key="r0", kind="reasoning", delta="think"),
        LLMStreamDelta(item_key="r0", kind="reasoning_summary", delta="sum"),
        LLMStreamDelta(item_key="m0", kind="text", delta="hel", content_index=0),
        LLMStreamDelta(item_key="t0", kind="tool_arguments", delta='{"a":1}'),
        LLMStreamDelta(item_key="a0", kind="audio", delta="AAA=", content_index=1),
        LLMStreamDelta(item_key="a0", kind="audio_transcript", delta="hi"),
        LLMStreamItem(
            item_key="m0",
            item=LLMMessage(role="assistant", content=(TextContent(text="hello"),)),
        ),
        LLMStreamItem(
            item_key="t0",
            item=LLMToolCall(call_id="c1", name="echo", arguments='{"a":1}'),
        ),
        LLMStreamCompleted(response=response),
    )

    chunk_adapter = TypeAdapter(tuple[LLMStreamChunk, ...])
    assert (
        chunk_adapter.validate_python(chunk_adapter.dump_python(chunks, mode="json"))
        == chunks
    )
    assert chunk_adapter.validate_json(chunk_adapter.dump_json(chunks)) == chunks

    for invalid_role in ("system", "developer", "user"):
        with pytest.raises(ValidationError, match="assistant"):
            LLMStreamItem(
                item_key="m0",
                item=LLMMessage(
                    role=invalid_role,  # type: ignore[arg-type]
                    content=(TextContent(text="invalid"),),
                ),
            )
