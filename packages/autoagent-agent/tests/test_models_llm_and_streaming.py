"""Unit tests for LLM request/response contracts, parsing, and streaming chunks."""

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from autoagent.agent.models import (
    AudioContent,
    ImageContent,
    LLMMessage,
    LLMReasoning,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    LLMUsage,
    TextContent,
    VideoContent,
)


class Answer(BaseModel):
    summary: str
    score: int


def test_llm_request_round_trip_and_removed_restrictions() -> None:
    tool_def = LLMToolDefinition(
        name="lookup",
        description="Look up a record",
        parameters={"type": "object", "properties": {"id": {"type": "string"}}},
    )
    req = LLMRequest(
        model="gpt-5",
        input=[
            LLMMessage(role="user", content=[TextContent(text="Summarize.")]),
            LLMReasoning(native={"encrypted_content": "enc_1"}),
            LLMToolCall(call_id="c1", name="lookup", arguments='{"id": "1"}'),
            LLMToolResult(
                call_id="c1", name="lookup", content=[TextContent(text="row 1")]
            ),
        ],
        instructions="Be concise.",
        tools=[tool_def],
        temperature=0.2,
        top_p=0.9,
        max_output_tokens=512,
        output_schema=Answer.model_json_schema(),
        provider_options={
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "stop": ["END"],
            "reasoning": {"effort": "medium"},
        },
    )

    assert LLMRequest.model_validate(req.model_dump(mode="json")) == req
    assert LLMRequest.model_validate_json(req.model_dump_json()) == req

    # Empty input and duplicate tool names are not blocked by Models.
    minimal = LLMRequest(model="gpt-5", input=[], tools=[tool_def, tool_def])
    assert minimal.tools == [tool_def, tool_def]
    assert minimal.provider_options == {}

    # Removed fields are rejected by extra="forbid".
    for removed in (
        "tool_choice",
        "parallel_tool_calls",
        "stop_sequences",
        "streaming",
    ):
        with pytest.raises(ValidationError):
            LLMRequest(model="gpt-5", input=[], **{removed: "x"})  # type: ignore[arg-type]


def test_llm_response_helpers_round_trip_and_parse() -> None:
    img = ImageContent(data="aW1n", mime_type="image/png")
    aud = AudioContent(data="YXVk", mime_type="audio/wav")
    vid = VideoContent(data="dmlk", mime_type="video/mp4")
    rsn = LLMReasoning(text="step 1", native={"sig": "s1"})
    tc = LLMToolCall(call_id="c1", name="fetch", arguments='{"url": "https://a.test"}')

    resp = LLMResponse(
        model="gemini-2.5-pro",
        output=[
            rsn,
            LLMMessage(role="assistant", content=[TextContent(text="Hello "), img]),
            tc,
            LLMMessage(role="assistant", content=[TextContent(text="world"), aud, vid]),
            LLMToolResult(call_id="c1", content=[TextContent(text="ignored-by-text")]),
        ],
        finish_reason="tool_calls",
        usage=LLMUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            reasoning_tokens=20,
            cache_read_tokens=10,
            cache_write_tokens=5,
        ),
        native={"response_id": "resp_123", "service_tier": "default"},
    )

    assert resp.text == "Hello world"
    assert resp.tool_calls == [tc]
    assert resp.reasoning == [rsn]
    assert resp.media == [img, aud, vid]
    assert LLMResponse.model_validate(resp.model_dump(mode="json")) == resp
    assert LLMResponse.model_validate_json(resp.model_dump_json()) == resp

    # Structured output parsing delegates directly to Pydantic TypeAdapter.
    json_resp = LLMResponse(
        model="gpt-5",
        output=[
            LLMMessage(
                role="assistant",
                content=[TextContent(text='{"summary": "ok", "score": 9}')],
            )
        ],
        finish_reason="stop",
    )
    assert json_resp.parse(Answer) == Answer(summary="ok", score=9)

    list_resp = LLMResponse(
        model="gpt-5",
        output=[
            LLMMessage(
                role="assistant",
                content=[
                    TextContent(
                        text='[{"summary": "a", "score": 1}, {"summary": "b", "score": 2}]'
                    )
                ],
            )
        ],
    )
    assert list_resp.parse(list[Answer]) == [
        Answer(summary="a", score=1),
        Answer(summary="b", score=2),
    ]

    # Invalid JSON / empty text propagate native Pydantic ValidationError directly.
    empty_resp = LLMResponse(model="gpt-5", output=[])
    with pytest.raises(ValidationError):
        empty_resp.parse(Answer)

    bad_resp = LLMResponse(
        model="gpt-5",
        output=[LLMMessage(role="assistant", content=[TextContent(text="{bad")])],
    )
    with pytest.raises(ValidationError):
        bad_resp.parse(Answer)


def test_streaming_chunks_round_trip() -> None:
    response = LLMResponse(
        model="gpt-5",
        output=[
            LLMReasoning(text="think", native={"encrypted_content": "enc"}),
            LLMMessage(role="assistant", content=[TextContent(text="hello")]),
        ],
        finish_reason="stop",
        native={"id": "resp_stream_1"},
    )
    chunks: list[LLMStreamChunk] = [
        LLMStreamDelta(item_key="r0", kind="reasoning", delta="think"),
        LLMStreamDelta(item_key="m0", kind="text", delta="hel", content_index=0),
        LLMStreamDelta(item_key="t0", kind="tool_arguments", delta='{"a": 1}'),
        LLMStreamItem(
            item_key="m0",
            item=LLMMessage(role="assistant", content=[TextContent(text="hello")]),
        ),
        LLMStreamItem(
            item_key="t0",
            item=LLMToolCall(
                call_id="c1", name="echo", arguments='{"a": 1}', native={"sig": "k"}
            ),
        ),
        LLMStreamCompleted(response=response),
    ]

    adapter = TypeAdapter(list[LLMStreamChunk])
    restored = adapter.validate_json(adapter.dump_json(chunks))
    assert restored == chunks
    assert [type(chunk) for chunk in restored] == [
        LLMStreamDelta,
        LLMStreamDelta,
        LLMStreamDelta,
        LLMStreamItem,
        LLMStreamItem,
        LLMStreamCompleted,
    ]
