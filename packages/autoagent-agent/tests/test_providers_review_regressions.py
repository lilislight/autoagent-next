"""Offline regression tests covering Phase 2 review items R1-R14 and §3 checks."""

import base64
import copy
import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from autoagent.agent.models import (
    AudioContent,
    DataSource,
    EmbeddingRequest,
    FileContent,
    LLMJsonSchemaFormat,
    LLMMessage,
    LLMOutputOptions,
    LLMProviderItem,
    LLMProviderOptions,
    LLMReasoning,
    LLMReasoningOptions,
    LLMRequest,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    LLMToolCall,
    LLMToolDefinition,
    ProviderSource,
    TextContent,
)
from autoagent.agent.providers import (
    HTTPEmbeddingProvider,
    HTTPLLMProvider,
    OpenAIChatCompletionsAdapter,
    OpenAIEmbeddingsAdapter,
    OpenAIResponsesAdapter,
    ProviderAPIError,
    ProviderProtocolError,
    ProviderTimeoutError,
    ProviderUnsupportedError,
)


def _sse(blocks: list[str], *, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        content="".join(blocks).encode("utf-8"),
        headers={"content-type": "text/event-stream", **(headers or {})},
    )


# ---------------------------------------------------------------------------
# R1: Chat Completions multi-candidate rejection
# ---------------------------------------------------------------------------


async def test_r1_chat_rejects_multi_candidate_responses_and_streams() -> None:
    sent_bodies: list[dict[str, Any]] = []
    queue = [
        # 1. Non-streaming with len(choices) > 1
        httpx.Response(
            200,
            json={
                "id": "cmpl-multi",
                "model": "gpt-5",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "A"},
                        "finish_reason": "stop",
                    },
                    {
                        "index": 1,
                        "message": {"role": "assistant", "content": "B"},
                        "finish_reason": "stop",
                    },
                ],
            },
        ),
        # 2. Non-streaming with single choice index != 0
        httpx.Response(
            200,
            json={
                "id": "cmpl-idx1",
                "model": "gpt-5",
                "choices": [
                    {
                        "index": 1,
                        "message": {"role": "assistant", "content": "B"},
                        "finish_reason": "stop",
                    }
                ],
            },
        ),
        # 3. Streaming with multiple choices in one chunk
        _sse(
            [
                'data: {"id":"s1","model":"gpt-5","choices":[{"index":0,"delta":{"content":"A"},"finish_reason":null},{"index":1,"delta":{"content":"B"},"finish_reason":null}]}\n\n',
                "data: [DONE]\n\n",
            ]
        ),
        # 4. Streaming with interleaved index 0 and index 1 sharing tool index 0
        _sse(
            [
                'data: {"id":"s2","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c0","type":"function","function":{"name":"f","arguments":"{"}}]},"finish_reason":null}]}\n\n',
                'data: {"id":"s2","model":"gpt-5","choices":[{"index":1,"delta":{"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"g","arguments":"}"}}]},"finish_reason":null}]}\n\n',
                "data: [DONE]\n\n",
            ]
        ),
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(req.content))
        return queue.pop(0)

    # Native options with {"n": 2} must NOT be blacklisted on send.
    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
        provider_options=(
            LLMProviderOptions(protocol="openai.chat_completions", values={"n": 2}),
        ),
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )

        with pytest.raises(ProviderUnsupportedError):
            await provider.ainvoke(req)
        assert sent_bodies[0]["n"] == 2

        with pytest.raises(ProviderUnsupportedError):
            await provider.ainvoke(req)

        with pytest.raises(ProviderUnsupportedError):
            _ = [c async for c in provider.astream(req)]

        with pytest.raises(ProviderUnsupportedError):
            _ = [c async for c in provider.astream(req)]


# ---------------------------------------------------------------------------
# R2: Non-terminal responses rejected (Responses & Chat)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "expected_error"),
    [
        ({"id": "r1", "status": "queued", "output": []}, ProviderUnsupportedError),
        ({"id": "r2", "status": "in_progress", "output": []}, ProviderUnsupportedError),
        ({"id": "r3", "status": "cancelled", "output": []}, ProviderProtocolError),
        ({"id": "r4", "output": []}, ProviderProtocolError),
    ],
)
async def test_r2_responses_rejects_non_terminal_and_missing_status(
    payload: dict[str, Any],
    expected_error: type[Exception],
) -> None:
    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    ) as client:
        provider = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.openai.com/v1",
            client=client,
        )
        with pytest.raises(expected_error):
            await provider.ainvoke(req)


async def test_r2_responses_stream_inconsistent_terminal_and_chat_missing_finish_reason() -> (
    None
):
    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
    )

    # Responses stream with inconsistent status in response.completed
    sse_mismatch = _sse(
        [
            'event: response.completed\ndata: {"type":"response.completed","response":{"id":"r1","status":"in_progress","output":[]}}\n\n'
        ]
    )
    sse_cancelled = _sse(
        [
            'event: response.cancelled\ndata: {"type":"response.cancelled","response":{"id":"r2","status":"cancelled","output":[]}}\n\n'
        ]
    )
    queue = [sse_mismatch, sse_cancelled]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: queue.pop(0))
    ) as client:
        provider = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.openai.com/v1",
            client=client,
        )
        with pytest.raises(ProviderProtocolError):
            _ = [c async for c in provider.astream(req)]
        with pytest.raises(ProviderProtocolError):
            _ = [c async for c in provider.astream(req)]

    # Chat non-streaming missing finish_reason -> ProviderProtocolError
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "id": "cmpl-no-finish",
                    "model": "gpt-5",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "hi"},
                            "finish_reason": None,
                        }
                    ],
                },
            )
        )
    ) as client:
        chat_provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )
        with pytest.raises(ProviderProtocolError):
            await chat_provider.ainvoke(req)


# ---------------------------------------------------------------------------
# R3: reasoning.enabled handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "adapter_cls",
    [OpenAIChatCompletionsAdapter, OpenAIResponsesAdapter],
)
def test_r3_reasoning_enabled_validation_and_valid_combinations(
    adapter_cls: type[OpenAIChatCompletionsAdapter] | type[OpenAIResponsesAdapter],
) -> None:
    adapter = adapter_cls()

    for bad_reasoning in (
        LLMReasoningOptions(enabled=False),
        LLMReasoningOptions(enabled=False, effort="low"),
        LLMReasoningOptions(enabled=True),
    ):
        req = LLMRequest(
            model="o3",
            input=(LLMMessage(role="user", content=(TextContent(text="solve"),)),),
            reasoning=bad_reasoning,
        )
        with pytest.raises(ProviderUnsupportedError):
            adapter.build_request(req, stream=False)

    # enabled=True with effort is expressible and maps effort
    req_ok = LLMRequest(
        model="o3",
        input=(LLMMessage(role="user", content=(TextContent(text="solve"),)),),
        reasoning=LLMReasoningOptions(enabled=True, effort="high"),
    )
    spec = adapter.build_request(req_ok, stream=False)
    if isinstance(adapter, OpenAIChatCompletionsAdapter):
        assert spec.json_body["reasoning_effort"] == "high"
    else:
        assert spec.json_body["reasoning"] == {"effort": "high"}

    # Empty LLMReasoningOptions() is a no-op
    req_noop = LLMRequest(
        model="o3",
        input=(LLMMessage(role="user", content=(TextContent(text="solve"),)),),
        reasoning=LLMReasoningOptions(),
    )
    spec_noop = adapter.build_request(req_noop, stream=False)
    assert "reasoning_effort" not in spec_noop.json_body
    assert "reasoning" not in spec_noop.json_body


# ---------------------------------------------------------------------------
# R4: Audio MIME type (incl. provider_options override) & Base64 chunk joining
# ---------------------------------------------------------------------------


async def test_r4_audio_mime_and_padded_streaming_base64_aggregation() -> None:
    raw_bytes = b"Hi!ab"
    # Three independent padded Base64 chunks: "SGk=" + "IQ==" + "YWI="
    c1 = base64.b64encode(b"Hi").decode("ascii")
    c2 = base64.b64encode(b"!").decode("ascii")
    c3 = base64.b64encode(b"ab").decode("ascii")
    assert "=" in c1 and "=" in c2 and "=" in c3
    full_b64 = base64.b64encode(raw_bytes).decode("ascii")

    # Also test a continuous Base64 string split at non-4-byte boundaries
    cont_1, cont_2 = full_b64[:3], full_b64[3:]

    queue = [
        # 1. Non-streaming MP3 (from output_options.audio)
        httpx.Response(
            200,
            json={
                "id": "a1",
                "model": "gpt-4o-audio",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "audio": {
                                "id": "aud_1",
                                "data": full_b64,
                                "transcript": "Hi!ab",
                            },
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        ),
        # 2. Streaming MP3 with independent padded Base64 chunks
        _sse(
            [
                f'data: {{"id":"a1","model":"gpt-4o-audio","choices":[{{"index":0,"delta":{{"audio":{{"id":"aud_1","data":"{c1}","transcript":"Hi"}}}},"finish_reason":null}}]}}\n\n',
                f'data: {{"id":"a1","model":"gpt-4o-audio","choices":[{{"index":0,"delta":{{"audio":{{"data":"{c2}","transcript":"!"}}}},"finish_reason":null}}]}}\n\n',
                f'data: {{"id":"a1","model":"gpt-4o-audio","choices":[{{"index":0,"delta":{{"audio":{{"data":"{c3}","transcript":"ab"}}}},"finish_reason":null}}]}}\n\n',
                'data: {"id":"a1","model":"gpt-4o-audio","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ]
        ),
        # 3. Streaming with provider_options overriding format to pcm16 & continuous split
        _sse(
            [
                f'data: {{"id":"a2","model":"gpt-4o-audio","choices":[{{"index":0,"delta":{{"audio":{{"id":"aud_2","data":"{cont_1}"}}}},"finish_reason":null}}]}}\n\n',
                f'data: {{"id":"a2","model":"gpt-4o-audio","choices":[{{"index":0,"delta":{{"audio":{{"data":"{cont_2}"}}}},"finish_reason":null}}]}}\n\n',
                'data: {"id":"a2","model":"gpt-4o-audio","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ]
        ),
    ]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: queue.pop(0))
    ) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            provider_id="conn-audio",
            client=client,
        )

        req_mp3 = LLMRequest(
            model="gpt-4o-audio",
            input=(LLMMessage(role="user", content=(TextContent(text="speak"),)),),
            output_options=LLMOutputOptions(
                modalities=("text", "audio"),
                audio={"voice": "alloy", "format": "mp3"},
            ),
        )
        r_sync = await provider.ainvoke(req_mp3)
        stream_chunks = [c async for c in provider.astream(req_mp3)]
        assert isinstance(stream_chunks[-1], LLMStreamCompleted)
        r_stream = stream_chunks[-1].response

        assert isinstance(r_sync.media[0], AudioContent)
        assert isinstance(r_sync.media[0].source, DataSource)
        assert r_sync.media[0].source.mime_type == "audio/mpeg"
        assert base64.b64decode(r_sync.media[0].source.data) == raw_bytes

        # Non-streaming and streaming produce identical final audio bytes & MIME
        assert r_stream == r_sync

        # provider_options overrides format from wav -> pcm16
        req_override = LLMRequest(
            model="gpt-4o-audio",
            input=(LLMMessage(role="user", content=(TextContent(text="speak"),)),),
            output_options=LLMOutputOptions(
                modalities=("text", "audio"),
                audio={"voice": "alloy", "format": "wav"},
            ),
            provider_options=(
                LLMProviderOptions(
                    protocol="openai.chat_completions",
                    provider_id="conn-audio",
                    values={"audio": {"voice": "alloy", "format": "pcm16"}},
                ),
            ),
        )
        chunks_pcm = [c async for c in provider.astream(req_override)]
        assert isinstance(chunks_pcm[-1], LLMStreamCompleted)
        pcm_audio = chunks_pcm[-1].response.media[0]
        assert isinstance(pcm_audio, AudioContent)
        assert isinstance(pcm_audio.source, DataSource)
        assert pcm_audio.source.mime_type == "audio/pcm"
        assert base64.b64decode(pcm_audio.source.data) == raw_bytes


# ---------------------------------------------------------------------------
# R5: Anonymous connection protection for ProviderSource & LLMNativeData
# ---------------------------------------------------------------------------


def test_r5_anonymous_connection_blocks_connection_scoped_replay() -> None:
    chat = OpenAIChatCompletionsAdapter()
    responses = OpenAIResponsesAdapter()

    # Plain text call still works when provider_id=None
    plain_req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="hello"),)),),
    )
    assert chat.build_request(plain_req, stream=False, provider_id=None).json_body
    assert responses.build_request(plain_req, stream=False, provider_id=None).json_body

    # ProviderSource rejected on anonymous provider_id=None
    file_req = LLMRequest(
        model="gpt-5",
        input=(
            LLMMessage(
                role="user",
                content=(
                    FileContent(
                        source=ProviderSource(provider_id="conn-a", file_id="f1")
                    ),
                ),
            ),
        ),
    )
    with pytest.raises(ProviderUnsupportedError):
        chat.build_request(file_req, stream=False, provider_id=None)
    with pytest.raises(ProviderUnsupportedError):
        responses.build_request(file_req, stream=False, provider_id=None)

    # Decoded Responses encrypted reasoning from anonymous provider cannot be replayed
    anon_resp = responses.parse_response(
        {
            "id": "r1",
            "model": "gpt-5",
            "status": "completed",
            "output": [
                {
                    "id": "rs_1",
                    "type": "reasoning",
                    "summary": [],
                    "encrypted_content": "enc_from_anon",
                }
            ],
        },
        request=plain_req,
        provider_id=None,
    )
    replay_req = LLMRequest(model="gpt-5", input=anon_resp.output)
    with pytest.raises(ProviderUnsupportedError):
        responses.build_request(replay_req, stream=False, provider_id=None)
    with pytest.raises(ProviderUnsupportedError):
        responses.build_request(
            replay_req, stream=False, provider_id="openai.responses"
        )

    # Named provider replays cleanly to itself, but not to anonymous or another named connection
    named_resp = responses.parse_response(
        {
            "id": "r2",
            "model": "gpt-5",
            "status": "completed",
            "output": [
                {
                    "id": "ws_1",
                    "type": "web_search_call",
                    "status": "completed",
                }
            ],
        },
        request=plain_req,
        provider_id="conn-a",
    )
    named_replay = LLMRequest(model="gpt-5", input=named_resp.output)
    assert responses.build_request(named_replay, stream=False, provider_id="conn-a")
    with pytest.raises(ProviderUnsupportedError):
        responses.build_request(named_replay, stream=False, provider_id=None)
    with pytest.raises(ProviderUnsupportedError):
        responses.build_request(named_replay, stream=False, provider_id="conn-b")


# ---------------------------------------------------------------------------
# R6: OpenAI strict=True schema additionalProperties: false helper
# ---------------------------------------------------------------------------


class _NestedItem(BaseModel):
    key: str
    count: int = 1


class _StructuredPayload(BaseModel):
    title: str
    nested: _NestedItem
    items: list[_NestedItem]
    note: str | None = None


@pytest.mark.parametrize(
    "adapter_cls",
    [OpenAIChatCompletionsAdapter, OpenAIResponsesAdapter],
)
def test_r6_strict_schema_adds_additional_properties_false_without_mutating_input(
    adapter_cls: type[OpenAIChatCompletionsAdapter] | type[OpenAIResponsesAdapter],
) -> None:
    adapter = adapter_cls()
    fmt_strict = LLMJsonSchemaFormat.from_type(_StructuredPayload)
    fmt_non_strict = LLMJsonSchemaFormat.from_type(_StructuredPayload, strict=False)
    orig_schema_snapshot = copy.deepcopy(fmt_strict.json_schema)
    assert "additionalProperties" not in orig_schema_snapshot

    tool_params = {
        "type": "object",
        "properties": {
            "cfg": {"type": "object", "properties": {"flag": {"type": "boolean"}}}
        },
    }
    orig_tool_snapshot = copy.deepcopy(tool_params)

    req_strict = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="go"),)),),
        tools=(
            LLMToolDefinition(name="run", parameters=tool_params, strict=True),
            LLMToolDefinition(name="loose", parameters=tool_params, strict=False),
        ),
        output_options=LLMOutputOptions(text_format=fmt_strict),
    )
    spec_strict = adapter.build_request(req_strict, stream=False)

    # Extract sent output schema & tool schemas
    if isinstance(adapter, OpenAIChatCompletionsAdapter):
        sent_schema = spec_strict.json_body["response_format"]["json_schema"]["schema"]
        sent_strict_tool = spec_strict.json_body["tools"][0]["function"]["parameters"]
        sent_loose_tool = spec_strict.json_body["tools"][1]["function"]["parameters"]
    else:
        sent_schema = spec_strict.json_body["text"]["format"]["schema"]
        sent_strict_tool = spec_strict.json_body["tools"][0]["parameters"]
        sent_loose_tool = spec_strict.json_body["tools"][1]["parameters"]

    assert sent_schema["additionalProperties"] is False
    assert sent_schema["$defs"]["_NestedItem"]["additionalProperties"] is False
    assert sent_strict_tool["additionalProperties"] is False
    assert sent_strict_tool["properties"]["cfg"]["additionalProperties"] is False
    assert "additionalProperties" not in sent_loose_tool

    # Original schema & tool parameters were NOT mutated
    assert fmt_strict.json_schema == orig_schema_snapshot
    assert tool_params == orig_tool_snapshot

    # strict=False leaves schema untouched
    req_non_strict = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="go"),)),),
        output_options=LLMOutputOptions(text_format=fmt_non_strict),
    )
    spec_ns = adapter.build_request(req_non_strict, stream=False)
    ns_schema = (
        spec_ns.json_body["response_format"]["json_schema"]["schema"]
        if isinstance(adapter, OpenAIChatCompletionsAdapter)
        else spec_ns.json_body["text"]["format"]["schema"]
    )
    assert "additionalProperties" not in ns_schema

    # Native provider_options schema override is NOT transformed
    raw_override_schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    opt_payload = (
        {
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "raw",
                    "strict": True,
                    "schema": raw_override_schema,
                },
            }
        }
        if isinstance(adapter, OpenAIChatCompletionsAdapter)
        else {
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "raw",
                    "strict": True,
                    "schema": raw_override_schema,
                }
            }
        }
    )
    req_override = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="go"),)),),
        provider_options=(
            LLMProviderOptions(protocol=adapter.protocol, values=opt_payload),
        ),
    )
    spec_ov = adapter.build_request(req_override, stream=False)
    ov_schema = (
        spec_ov.json_body["response_format"]["json_schema"]["schema"]
        if isinstance(adapter, OpenAIChatCompletionsAdapter)
        else spec_ov.json_body["text"]["format"]["schema"]
    )
    assert "additionalProperties" not in ov_schema


# ---------------------------------------------------------------------------
# R7: Responses unknown message content preservation & Chat assistant grouping
# ---------------------------------------------------------------------------


async def test_r7_r13_responses_preserves_unknown_message_intact_and_replays() -> None:
    adapter = OpenAIResponsesAdapter()
    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
    )

    raw_mixed_msg = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "content": [
            {"type": "output_text", "text": "A"},
            {"type": "output_audio", "transcript": "hi", "data": "QUJD"},
            {"type": "output_text", "text": "B"},
        ],
    }
    raw_unknown_msg = {
        "id": "msg_2",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "vendor_widget", "widget_id": "w_9"}],
    }
    raw_fc = {
        "id": "fc_1",
        "type": "function_call",
        "call_id": "c1",
        "name": "ping",
        "arguments": "{}",
        "vendor_trace": "trace-42",
    }

    resp = adapter.parse_response(
        {
            "id": "resp_u1",
            "model": "gpt-5",
            "status": "completed",
            "output": [raw_mixed_msg, raw_unknown_msg, raw_fc],
        },
        request=req,
        provider_id="conn-r7",
    )

    # R13: messages containing unknown content are preserved intact in original order.
    assert len(resp.output) == 3
    assert isinstance(resp.output[0], LLMProviderItem)
    assert resp.output[0].provider_type == "message"
    assert resp.output[0].native.payload == raw_mixed_msg

    assert isinstance(resp.output[1], LLMProviderItem)
    assert resp.output[1].provider_type == "message"
    assert resp.output[1].native.payload == raw_unknown_msg

    assert isinstance(resp.output[2], LLMToolCall)
    assert resp.output[2].native is not None
    assert resp.output[2].native.payload["vendor_trace"] == "trace-42"

    # Full resp.output replays losslessly on the same named connection!
    edited_tc = resp.output[2].model_copy(update={"arguments": '{"edited":true}'})
    replay_spec = adapter.build_request(
        LLMRequest(model="gpt-5", input=(resp.output[0], resp.output[1], edited_tc)),
        stream=False,
        provider_id="conn-r7",
    )
    assert replay_spec.json_body["input"][0] == raw_mixed_msg
    assert replay_spec.json_body["input"][1] == raw_unknown_msg
    assert replay_spec.json_body["input"][2]["vendor_trace"] == "trace-42"
    assert replay_spec.json_body["input"][2]["arguments"] == '{"edited":true}'

    # Streaming response.output_item.done preserves unknown message intact too.
    sse_resp = _sse(
        [
            f'event: response.output_item.done\ndata: {{"type":"response.output_item.done","output_index":0,"item":{json.dumps(raw_unknown_msg)}}}\n\n',
            f'event: response.completed\ndata: {{"type":"response.completed","response":{{"id":"resp_u2","model":"gpt-5","status":"completed","output":[{json.dumps(raw_unknown_msg)}]}}}}\n\n',
        ]
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: sse_resp)
    ) as client:
        provider = HTTPLLMProvider(
            adapter,
            base_url="https://api.openai.com/v1",
            provider_id="conn-r7",
            client=client,
        )
        chunks = [c async for c in provider.astream(req)]
    items = [c for c in chunks if isinstance(c, LLMStreamItem)]
    assert len(items) == 1
    assert isinstance(items[0].item, LLMProviderItem)
    assert items[0].item.provider_type == "message"
    assert items[0].item.native.payload == raw_unknown_msg


def test_r7_chat_flushes_consecutive_assistant_messages_but_groups_same_turn() -> None:
    adapter = OpenAIChatCompletionsAdapter()
    req = LLMRequest(
        model="gpt-5",
        input=(
            LLMMessage(role="user", content=(TextContent(text="q"),)),
            LLMMessage(role="assistant", content=(TextContent(text="first"),)),
            LLMMessage(role="assistant", content=(TextContent(text="second"),)),
            LLMReasoning(text="thought"),
            LLMMessage(role="assistant", content=(TextContent(text="third"),)),
            LLMToolCall(call_id="c1", name="fn", arguments='{"a":1}'),
            LLMToolCall(call_id="c2", name="fn", arguments='{"a":2}'),
            LLMMessage(role="assistant", content=(TextContent(text="fourth"),)),
        ),
    )

    spec = adapter.build_request(req, stream=False)
    msgs = spec.json_body["messages"]
    assert msgs == [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "first"},
        {"role": "assistant", "content": "second"},
        {
            "role": "assistant",
            "content": "third",
            "reasoning_content": "thought",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "fn", "arguments": '{"a":1}'},
                },
                {
                    "id": "c2",
                    "type": "function",
                    "function": {"name": "fn", "arguments": '{"a":2}'},
                },
            ],
        },
        {"role": "assistant", "content": "fourth"},
    ]


# ---------------------------------------------------------------------------
# R8: Case-insensitive header merging & comprehensive credential redaction
# ---------------------------------------------------------------------------


async def test_r8_case_insensitive_headers_and_credential_redaction() -> None:
    captured: list[httpx.Request] = []
    adapter = OpenAIChatCompletionsAdapter(
        headers={"authorization": "Bearer adapter-default", "x-custom": "from-adapter"}
    )

    url_secret = "url-pass-98765"
    hdr_secret = "header-secret-54321"
    client_secret = "client-token-24680"

    responses = [
        # 1. Success to verify single deduplicated headers
        httpx.Response(
            200,
            json={
                "id": "c1",
                "model": "gpt-5",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            },
        ),
        # 2. HTTP 500 echoing header & client secrets in message/code/type
        httpx.Response(
            500,
            json={
                "error": {
                    "message": f"failed {hdr_secret} {client_secret}",
                    "code": f"code_{hdr_secret}",
                    "type": f"type_{client_secret}",
                }
            },
        ),
        # 3. HTTP 500 echoing URL password secret
        httpx.Response(
            500,
            json={"error": {"message": f"upstream error for {url_secret}"}},
        ),
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        if not responses:
            raise httpx.ReadTimeout(f"timeout to {url_secret} with {hdr_secret}")
        return responses.pop(0)

    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
    )

    async with httpx.AsyncClient(
        headers={"X-API-Key": client_secret},
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(
            adapter,
            base_url="https://api.example.com/v1",
            headers={
                "Authorization": f"Bearer {hdr_secret}",
                "X-Custom": "from-connection",
            },
            client=client,
        )

        assert hdr_secret not in repr(provider)

        await provider.ainvoke(req)
        # No duplicate Authorization or X-Custom headers despite differing casing!
        assert captured[0].headers.get_list("authorization") == [f"Bearer {hdr_secret}"]
        assert captured[0].headers.get_list("x-custom") == ["from-connection"]

        # HTTP error redacts connection Authorization token and injected client X-API-Key
        with pytest.raises(ProviderAPIError) as api_err:
            await provider.ainvoke(req)
        for secret in (hdr_secret, client_secret):
            assert secret not in str(api_err.value)
            assert secret not in (api_err.value.error_code or "")
            assert secret not in (api_err.value.error_type or "")

        # URL with embedded credentials redacts password in repr, HTTP error, and timeout error
        url_provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url=f"https://svc:{url_secret}@api.example.com/v1",
            headers={"X-API-Key": hdr_secret},
            client=client,
        )
        assert url_secret not in repr(url_provider)

        with pytest.raises(ProviderAPIError) as url_api_err:
            await url_provider.ainvoke(req)
        assert url_secret not in str(url_api_err.value)

        with pytest.raises(ProviderTimeoutError) as t_err:
            await url_provider.ainvoke(req)
        assert url_secret not in str(t_err.value)
        assert hdr_secret not in str(t_err.value)


async def test_r8_redacts_secrets_in_responses_2xx_failed_payload() -> None:
    secret = "sk-responses-2xx-secret"
    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "id": "r_fail",
                    "status": "failed",
                    "error": {"code": "err", "message": f"leaked {secret}"},
                },
            )
        )
    ) as client:
        provider = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.openai.com/v1",
            api_key=secret,
            client=client,
        )
        with pytest.raises(ProviderAPIError) as err:
            await provider.ainvoke(req)
        assert secret not in str(err.value)


# ---------------------------------------------------------------------------
# R9: Chat streaming vs non-streaming consistency & malformed stream tool calls
# ---------------------------------------------------------------------------


async def test_r9_chat_streaming_and_non_streaming_equivalence_and_tool_validation() -> (
    None
):
    annotation = {"type": "url_citation", "url": "https://example.com"}
    json_payload = {
        "id": "cmpl-eq",
        "model": "gpt-5",
        "system_fingerprint": "fp_1",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "reasoning_content": "plan A",
                    "content": "Answer",
                    "annotations": [annotation],
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "search", "arguments": '{"q":"hi"}'},
                        },
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {"name": "fetch", "arguments": '{"id":2}'},
                        },
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {
            "prompt_tokens": 12,
            "completion_tokens": 8,
            "total_tokens": 20,
        },
    }

    sse_equivalent = _sse(
        [
            'data: {"id":"cmpl-eq","model":"gpt-5","system_fingerprint":"fp_1","choices":[{"index":0,"delta":{"reasoning_content":"plan "},"finish_reason":null}]}\n\n',
            'data: {"id":"cmpl-eq","model":"gpt-5","choices":[{"index":0,"delta":{"reasoning_content":"A"},"finish_reason":null}]}\n\n',
            f'data: {{"id":"cmpl-eq","model":"gpt-5","choices":[{{"index":0,"delta":{{"content":"Ans","annotations":[{json.dumps(annotation)}]}},"finish_reason":null}}]}}\n\n',
            'data: {"id":"cmpl-eq","model":"gpt-5","choices":[{"index":0,"delta":{"content":"wer"},"finish_reason":null}]}\n\n',
            'data: {"id":"cmpl-eq","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"search","arguments":"{\\"q\\":"}}]},"finish_reason":null}]}\n\n',
            'data: {"id":"cmpl-eq","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"hi\\"}"}},{"index":1,"id":"call_2","type":"function","function":{"name":"fetch","arguments":"{\\"id\\":2}"}}]},"finish_reason":null}]}\n\n',
            'data: {"id":"cmpl-eq","model":"gpt-5","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
            'data: {"id":"cmpl-eq","model":"gpt-5","choices":[],"usage":{"prompt_tokens":12,"completion_tokens":8,"total_tokens":20}}\n\n',
            "data: [DONE]\n\n",
        ],
        headers={"x-request-id": "req-eq"},
    )

    # Malformed streaming tool_calls: missing index, and missing call_id/name
    sse_missing_index = _sse(
        [
            'data: {"id":"bad1","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"id":"c1","function":{"name":"f","arguments":"{}"}}]},"finish_reason":null}]}\n\n',
            "data: [DONE]\n\n",
        ]
    )
    sse_missing_id = _sse(
        [
            'data: {"id":"bad2","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"name":"f","arguments":"{}"}}]},"finish_reason":null}]}\n\n',
            'data: {"id":"bad2","model":"gpt-5","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
            "data: [DONE]\n\n",
        ]
    )

    queue = [
        httpx.Response(200, json=json_payload, headers={"x-request-id": "req-eq"}),
        sse_equivalent,
        sse_missing_index,
        sse_missing_id,
    ]
    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="go"),)),),
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: queue.pop(0))
    ) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            provider_id="conn-eq",
            client=client,
        )

        r_sync = await provider.ainvoke(req)
        stream_chunks = [c async for c in provider.astream(req)]
        assert isinstance(stream_chunks[-1], LLMStreamCompleted)
        r_stream = stream_chunks[-1].response

        assert r_stream == r_sync
        assert isinstance(r_stream.output[1], LLMMessage)
        assert isinstance(r_stream.output[1].content[0], TextContent)
        assert r_stream.output[1].content[0].annotations == (annotation,)

        with pytest.raises(ProviderProtocolError):
            _ = [c async for c in provider.astream(req)]

        with pytest.raises(ProviderProtocolError):
            _ = [c async for c in provider.astream(req)]


# ---------------------------------------------------------------------------
# R10: Anonymous Chat plaintext reasoning replays naturally across turns
# ---------------------------------------------------------------------------


async def test_r10_anonymous_chat_plaintext_reasoning_replays_naturally() -> None:
    sent_bodies: list[dict[str, Any]] = []
    queue = [
        httpx.Response(
            200,
            json={
                "id": "cmpl-r10-1",
                "model": "deepseek-reasoner",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "reasoning_content": "step 1",
                            "content": "answer 1",
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        ),
        httpx.Response(
            200,
            json={
                "id": "cmpl-r10-2",
                "model": "deepseek-reasoner",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "answer 2"},
                        "finish_reason": "stop",
                    }
                ],
            },
        ),
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(req.content))
        return queue.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            provider_id=None,
            client=client,
        )
        turn1 = LLMRequest(
            model="deepseek-reasoner",
            input=(LLMMessage(role="user", content=(TextContent(text="q1"),)),),
        )
        r1 = await provider.ainvoke(turn1)
        assert r1.reasoning == (LLMReasoning(text="step 1"),)
        assert r1.reasoning[0].native is None

        # Multi-turn replay on anonymous provider succeeds cleanly
        turn2 = LLMRequest(
            model="deepseek-reasoner",
            input=(
                *turn1.input,
                *r1.output,
                LLMMessage(role="user", content=(TextContent(text="q2"),)),
            ),
        )
        r2 = await provider.ainvoke(turn2)
        assert r2.text == "answer 2"

    assert sent_bodies[1]["messages"][1] == {
        "role": "assistant",
        "content": "answer 1",
        "reasoning_content": "step 1",
    }


# ---------------------------------------------------------------------------
# R11: Stable streaming tool_call item_key for non-consecutive indices & id conflicts
# ---------------------------------------------------------------------------


async def test_r11_chat_streaming_tool_call_keys_and_conflicting_id() -> None:
    sse_sparse = _sse(
        [
            'data: {"id":"sp1","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c0","type":"function","function":{"name":"f0","arguments":"{\\"a\\":"}}]},"finish_reason":null}]}\n\n',
            'data: {"id":"sp1","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":2,"id":"c2","type":"function","function":{"name":"f2","arguments":"{\\"b\\":2}"}}]},"finish_reason":null}]}\n\n',
            'data: {"id":"sp1","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"1}"}}]},"finish_reason":null}]}\n\n',
            'data: {"id":"sp1","model":"gpt-5","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
            "data: [DONE]\n\n",
        ]
    )
    sse_conflict = _sse(
        [
            'data: {"id":"cf1","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c0","type":"function","function":{"name":"f0","arguments":"{"}}]},"finish_reason":null}]}\n\n',
            'data: {"id":"cf1","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c_other","function":{"arguments":"}"}}]},"finish_reason":null}]}\n\n',
            "data: [DONE]\n\n",
        ]
    )
    queue = [sse_sparse, sse_conflict]
    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="go"),)),),
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: queue.pop(0))
    ) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )
        chunks = [c async for c in provider.astream(req)]
        delta_keys = [c.item_key for c in chunks if isinstance(c, LLMStreamDelta)]
        item_keys = [c.item_key for c in chunks if isinstance(c, LLMStreamItem)]
        assert delta_keys == ["tool_call_0", "tool_call_2", "tool_call_0"]
        assert item_keys == ["tool_call_0", "tool_call_2"]

        with pytest.raises(ProviderProtocolError, match="Conflicting tool_call id"):
            _ = [c async for c in provider.astream(req)]


# ---------------------------------------------------------------------------
# R12: Chat non-function tool calls preserved as LLMProviderItem (sync & stream)
# ---------------------------------------------------------------------------


async def test_r12_chat_non_function_tool_calls_preserved_and_replayed() -> None:
    custom_tc = {
        "id": "ct_1",
        "type": "custom",
        "custom": {"name": "sql_exec", "input": "SELECT 1"},
    }
    json_resp = httpx.Response(
        200,
        json={
            "id": "c-r12",
            "model": "gpt-5",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [custom_tc],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        },
    )
    sse_resp = _sse(
        [
            'data: {"id":"c-r12","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"ct_1","type":"custom","custom":{"name":"sql_exec","input":"SELECT "}}]},"finish_reason":null}]}\n\n',
            'data: {"id":"c-r12","model":"gpt-5","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"custom":{"input":"1"}}]},"finish_reason":null}]}\n\n',
            'data: {"id":"c-r12","model":"gpt-5","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
            "data: [DONE]\n\n",
        ]
    )
    queue = [json_resp, sse_resp]
    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="query"),)),),
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: queue.pop(0))
    ) as client:
        adapter = OpenAIChatCompletionsAdapter()
        provider = HTTPLLMProvider(
            adapter,
            base_url="https://api.example.com/v1",
            provider_id="conn-r12",
            client=client,
        )
        r_sync = await provider.ainvoke(req)
        stream_chunks = [c async for c in provider.astream(req)]
        assert isinstance(stream_chunks[-1], LLMStreamCompleted)
        r_stream = stream_chunks[-1].response

    assert r_sync == r_stream
    assert r_sync.tool_calls == ()
    assert len(r_sync.output) == 1
    assert isinstance(r_sync.output[0], LLMProviderItem)
    assert r_sync.output[0].provider_type == "tool_call.custom"
    assert r_sync.output[0].native.payload == custom_tc
    assert not any(isinstance(c, LLMStreamDelta) for c in stream_chunks)

    # Replaying preserved custom tool call attaches it to assistant tool_calls
    replay_spec = adapter.build_request(
        LLMRequest(model="gpt-5", input=r_sync.output),
        stream=False,
        provider_id="conn-r12",
    )
    assert replay_spec.json_body["messages"] == [
        {"role": "assistant", "content": None, "tool_calls": [custom_tc]}
    ]


# ---------------------------------------------------------------------------
# R14: Adapter auth header redaction & conditional __cause__ preservation
# ---------------------------------------------------------------------------


async def test_r14_adapter_auth_header_redaction_and_cause_preservation() -> None:
    adapter_secret = "adapter-key-77777"
    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
    )

    # 1. Adapter-provided X-API-Key echoed in HTTP 500 is redacted
    # 2. Clean timeout (no secret in exc) preserves __cause__
    # 3. Secret-leaking timeout suppresses __cause__
    outcomes: list[Any] = [
        httpx.Response(500, json={"error": {"message": f"bad key {adapter_secret}"}}),
        httpx.ReadTimeout("plain socket timeout"),
        httpx.ReadTimeout(f"timeout leaking {adapter_secret}"),
    ]

    def handler(_: httpx.Request) -> httpx.Response:
        item = outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(headers={"X-API-Key": adapter_secret}),
            base_url="https://api.example.com/v1",
            client=client,
        )
        with pytest.raises(ProviderAPIError) as api_err:
            await provider.ainvoke(req)
        assert adapter_secret not in str(api_err.value)

        with pytest.raises(ProviderTimeoutError) as clean_err:
            await provider.ainvoke(req)
        assert isinstance(clean_err.value.__cause__, httpx.ReadTimeout)

        with pytest.raises(ProviderTimeoutError) as leaky_err:
            await provider.ainvoke(req)
        assert adapter_secret not in str(leaky_err.value)
        assert leaky_err.value.__cause__ is None


# ---------------------------------------------------------------------------
# §3 local correctness checks
# ---------------------------------------------------------------------------


async def test_section3_effective_model_fallback_audio_default_post_finish_and_bad_status() -> (
    None
):
    # 1. Missing model in response falls back to effective overridden model across all 3 adapters
    chat_req = LLMRequest(
        model="base-chat",
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
        provider_options=(
            LLMProviderOptions(
                protocol="openai.chat_completions", values={"model": "override-chat"}
            ),
        ),
    )
    resp_req = LLMRequest(
        model="base-resp",
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
        provider_options=(
            LLMProviderOptions(
                protocol="openai.responses", values={"model": "override-resp"}
            ),
        ),
    )
    emb_req = EmbeddingRequest(
        model="base-emb",
        input="hi",
        provider_options=(
            LLMProviderOptions(
                protocol="openai.embeddings", values={"model": "override-emb"}
            ),
        ),
    )

    chat_adapter = OpenAIChatCompletionsAdapter()
    r_chat = chat_adapter.parse_response(
        {
            "id": "c1",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "audio": {"id": "a1", "data": "QUJD"},
                    },
                    "finish_reason": "stop",
                }
            ],
        },
        request=chat_req,
    )
    assert r_chat.model == "override-chat"
    # Unknown audio format falls back to application/octet-stream (not audio/wav)
    assert isinstance(r_chat.media[0], AudioContent)
    assert isinstance(r_chat.media[0].source, DataSource)
    assert r_chat.media[0].source.mime_type == "application/octet-stream"

    resp_adapter = OpenAIResponsesAdapter()
    r_resp = resp_adapter.parse_response(
        {"id": "r1", "status": "completed", "output": []},
        request=resp_req,
    )
    assert r_resp.model == "override-resp"

    # Non-string unhashable status (list/dict) raises ProviderProtocolError (not TypeError)
    for bad_status in (["completed"], {"state": "completed"}):
        with pytest.raises(ProviderProtocolError):
            resp_adapter.parse_response(
                {"id": "r_bad", "status": bad_status, "output": []},
                request=resp_req,
            )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, json={"data": [{"index": 0, "embedding": [0.5]}]}
            )
        )
    ) as client:
        emb_provider = HTTPEmbeddingProvider(
            OpenAIEmbeddingsAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )
        r_emb = await emb_provider.ainvoke(emb_req)
    assert r_emb.model == "override-emb"

    # Chat stream emitting generation content AFTER finish_reason raises ProviderProtocolError
    sse_contradictory = _sse(
        [
            'data: {"id":"c2","model":"gpt-5","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n',
            'data: {"id":"c2","model":"gpt-5","choices":[{"index":0,"delta":{"content":"extra"},"finish_reason":null}]}\n\n',
            "data: [DONE]\n\n",
        ]
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: sse_contradictory)
    ) as client:
        chat_provider = HTTPLLMProvider(
            chat_adapter,
            base_url="https://api.example.com/v1",
            client=client,
        )
        with pytest.raises(ProviderProtocolError, match="after finish_reason"):
            _ = [c async for c in chat_provider.astream(chat_req)]
