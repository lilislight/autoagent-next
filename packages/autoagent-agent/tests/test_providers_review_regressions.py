"""Offline regression tests covering Phase 2 review items R1-R18 and §3 checks."""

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


def _req(text: str = "hi", *, model: str = "gpt-5", **kwargs: Any) -> LLMRequest:
    return LLMRequest(
        model=model,
        input=(LLMMessage(role="user", content=(TextContent(text=text),)),),
        **kwargs,
    )


def _chat_resp(
    content: str | None = "ok",
    *,
    id: str = "c1",
    model: str | None = "gpt-5",
    finish_reason: str | None = "stop",
    index: int = 0,
    usage: dict[str, Any] | None = None,
    extra_choices: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
    top_extra: dict[str, Any] | None = None,
    **msg_fields: Any,
) -> httpx.Response:
    choice = {
        "index": index,
        "message": {"role": "assistant", "content": content, **msg_fields},
        "finish_reason": finish_reason,
    }
    body: dict[str, Any] = {
        "id": id,
        "choices": [choice, *(extra_choices or [])],
        **(top_extra or {}),
    }
    if model is not None:
        body["model"] = model
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body, headers=headers)


def _sse(
    events: list[dict[str, Any] | tuple[str, dict[str, Any]] | str],
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    blocks: list[str] = []
    for item in events:
        if isinstance(item, str):
            blocks.append(f"data: {item}\n\n")
        elif isinstance(item, tuple):
            event_name, payload = item
            blocks.append(
                f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            )
        else:
            blocks.append(f"data: {json.dumps(item, ensure_ascii=False)}\n\n")
    return httpx.Response(
        200,
        content="".join(blocks).encode("utf-8"),
        headers={"content-type": "text/event-stream", **(headers or {})},
    )


def _mock_client(
    outcomes: list[Any],
    *,
    captured_requests: list[httpx.Request] | None = None,
    captured_bodies: list[dict[str, Any]] | None = None,
    **client_kwargs: Any,
) -> httpx.AsyncClient:
    queue = list(outcomes)

    def handler(req: httpx.Request) -> httpx.Response:
        if captured_requests is not None:
            captured_requests.append(req)
        if captured_bodies is not None:
            captured_bodies.append(json.loads(req.content))
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), **client_kwargs)


async def _collect_stream(
    provider: HTTPLLMProvider, req: LLMRequest
) -> tuple[list[LLMStreamChunk], LLMResponse]:
    chunks = [chunk async for chunk in provider.astream(req)]
    assert isinstance(chunks[-1], LLMStreamCompleted)
    return chunks, chunks[-1].response


def _chat_chunk(
    delta: dict[str, Any],
    *,
    id: str = "s1",
    model: str = "gpt-5",
    index: int = 0,
    finish_reason: str | None = None,
    extra_choices: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": id,
        "model": model,
        "choices": [
            {"index": index, "delta": delta, "finish_reason": finish_reason},
            *(extra_choices or []),
        ],
        **extra,
    }


def _tc_delta(
    index: int | None = None,
    *,
    id: str | None = None,
    type: str | None = None,
    name: str | None = None,
    arguments: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    item: dict[str, Any] = {**extra}
    if index is not None:
        item["index"] = index
    if id is not None:
        item["id"] = id
    if type is not None:
        item["type"] = type
    if name is not None or arguments is not None:
        fn: dict[str, Any] = {}
        if name is not None:
            fn["name"] = name
        if arguments is not None:
            fn["arguments"] = arguments
        item["function"] = fn
    return item


# ---------------------------------------------------------------------------
# R1: Chat Completions multi-candidate rejection
# ---------------------------------------------------------------------------


async def test_r1_chat_rejects_multi_candidate_responses_and_streams() -> None:
    sent_bodies: list[dict[str, Any]] = []
    outcomes = [
        _chat_resp(
            "A",
            id="cmpl-multi",
            extra_choices=[
                {
                    "index": 1,
                    "message": {"role": "assistant", "content": "B"},
                    "finish_reason": "stop",
                }
            ],
        ),
        _chat_resp("B", id="cmpl-idx1", index=1),
        _sse(
            [
                _chat_chunk(
                    {"content": "A"},
                    extra_choices=[
                        {"index": 1, "delta": {"content": "B"}, "finish_reason": None}
                    ],
                ),
                "[DONE]",
            ]
        ),
        _sse(
            [
                _chat_chunk(
                    {
                        "tool_calls": [
                            _tc_delta(
                                0, id="c0", type="function", name="f", arguments="{"
                            )
                        ]
                    },
                    id="s2",
                ),
                _chat_chunk(
                    {
                        "tool_calls": [
                            _tc_delta(
                                0, id="c1", type="function", name="g", arguments="}"
                            )
                        ]
                    },
                    id="s2",
                    index=1,
                ),
                "[DONE]",
            ]
        ),
    ]
    req = _req(
        provider_options=(
            LLMProviderOptions(protocol="openai.chat_completions", values={"n": 2}),
        )
    )

    async with _mock_client(outcomes, captured_bodies=sent_bodies) as client:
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
            await _collect_stream(provider, req)
        with pytest.raises(ProviderUnsupportedError):
            await _collect_stream(provider, req)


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
    async with _mock_client([httpx.Response(200, json=payload)]) as client:
        provider = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.openai.com/v1",
            client=client,
        )
        with pytest.raises(expected_error):
            await provider.ainvoke(_req())


async def test_r2_responses_stream_inconsistent_terminal_and_chat_missing_finish_reason() -> (
    None
):
    sse_cases = [
        _sse(
            [
                (
                    "response.completed",
                    {
                        "type": "response.completed",
                        "response": {"id": "r1", "status": "in_progress", "output": []},
                    },
                )
            ]
        ),
        _sse(
            [
                (
                    "response.cancelled",
                    {
                        "type": "response.cancelled",
                        "response": {"id": "r2", "status": "cancelled", "output": []},
                    },
                )
            ]
        ),
    ]
    async with _mock_client(sse_cases) as client:
        provider = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.openai.com/v1",
            client=client,
        )
        for _ in range(2):
            with pytest.raises(ProviderProtocolError):
                await _collect_stream(provider, _req())

    async with _mock_client([_chat_resp("hi", finish_reason=None)]) as client:
        chat_provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )
        with pytest.raises(ProviderProtocolError):
            await chat_provider.ainvoke(_req())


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
    for bad in (
        LLMReasoningOptions(enabled=False),
        LLMReasoningOptions(enabled=False, effort="low"),
        LLMReasoningOptions(enabled=True),
    ):
        with pytest.raises(ProviderUnsupportedError):
            adapter.build_request(
                _req("solve", model="o3", reasoning=bad), stream=False
            )

    spec_ok = adapter.build_request(
        _req(
            "solve",
            model="o3",
            reasoning=LLMReasoningOptions(enabled=True, effort="high"),
        ),
        stream=False,
    )
    if isinstance(adapter, OpenAIChatCompletionsAdapter):
        assert spec_ok.json_body["reasoning_effort"] == "high"
    else:
        assert spec_ok.json_body["reasoning"] == {"effort": "high"}

    spec_noop = adapter.build_request(
        _req("solve", model="o3", reasoning=LLMReasoningOptions()), stream=False
    )
    assert "reasoning_effort" not in spec_noop.json_body
    assert "reasoning" not in spec_noop.json_body


# ---------------------------------------------------------------------------
# R4: Audio MIME type (incl. provider_options override) & Base64 chunk joining
# ---------------------------------------------------------------------------


async def test_r4_audio_mime_and_padded_streaming_base64_aggregation() -> None:
    raw_bytes = b"Hi!ab"
    c1, c2, c3 = (base64.b64encode(p).decode("ascii") for p in (b"Hi", b"!", b"ab"))
    assert "=" in c1 and "=" in c2 and "=" in c3
    full_b64 = base64.b64encode(raw_bytes).decode("ascii")
    cont_1, cont_2 = full_b64[:3], full_b64[3:]

    outcomes = [
        _chat_resp(
            None,
            id="a1",
            model="gpt-4o-audio",
            audio={"id": "aud_1", "data": full_b64, "transcript": "Hi!ab"},
        ),
        _sse(
            [
                _chat_chunk(
                    {"audio": {"id": "aud_1", "data": c1, "transcript": "Hi"}},
                    id="a1",
                    model="gpt-4o-audio",
                ),
                _chat_chunk(
                    {"audio": {"data": c2, "transcript": "!"}},
                    id="a1",
                    model="gpt-4o-audio",
                ),
                _chat_chunk(
                    {"audio": {"data": c3, "transcript": "ab"}},
                    id="a1",
                    model="gpt-4o-audio",
                ),
                _chat_chunk({}, id="a1", model="gpt-4o-audio", finish_reason="stop"),
                "[DONE]",
            ]
        ),
        _sse(
            [
                _chat_chunk(
                    {"audio": {"id": "aud_2", "data": cont_1}},
                    id="a2",
                    model="gpt-4o-audio",
                ),
                _chat_chunk({"audio": {"data": cont_2}}, id="a2", model="gpt-4o-audio"),
                _chat_chunk({}, id="a2", model="gpt-4o-audio", finish_reason="stop"),
                "[DONE]",
            ]
        ),
    ]

    async with _mock_client(outcomes) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            provider_id="conn-audio",
            client=client,
        )
        req_mp3 = _req(
            "speak",
            model="gpt-4o-audio",
            output_options=LLMOutputOptions(
                modalities=("text", "audio"),
                audio={"voice": "alloy", "format": "mp3"},
            ),
        )
        r_sync = await provider.ainvoke(req_mp3)
        _, r_stream = await _collect_stream(provider, req_mp3)

        assert isinstance(r_sync.media[0], AudioContent)
        assert isinstance(r_sync.media[0].source, DataSource)
        assert r_sync.media[0].source.mime_type == "audio/mpeg"
        assert base64.b64decode(r_sync.media[0].source.data) == raw_bytes
        assert r_stream == r_sync

        req_override = _req(
            "speak",
            model="gpt-4o-audio",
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
        _, r_pcm = await _collect_stream(provider, req_override)
        pcm_audio = r_pcm.media[0]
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
    plain = _req("hello")
    assert chat.build_request(plain, stream=False, provider_id=None).json_body
    assert responses.build_request(plain, stream=False, provider_id=None).json_body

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
    for adapter in (chat, responses):
        with pytest.raises(ProviderUnsupportedError):
            adapter.build_request(file_req, stream=False, provider_id=None)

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
        request=plain,
        provider_id=None,
    )
    for pid in (None, "openai.responses"):
        with pytest.raises(ProviderUnsupportedError):
            responses.build_request(
                LLMRequest(model="gpt-5", input=anon_resp.output),
                stream=False,
                provider_id=pid,
            )

    named_resp = responses.parse_response(
        {
            "id": "r2",
            "model": "gpt-5",
            "status": "completed",
            "output": [
                {"id": "ws_1", "type": "web_search_call", "status": "completed"}
            ],
        },
        request=plain,
        provider_id="conn-a",
    )
    named_replay = LLMRequest(model="gpt-5", input=named_resp.output)
    assert responses.build_request(named_replay, stream=False, provider_id="conn-a")
    for bad_pid in (None, "conn-b"):
        with pytest.raises(ProviderUnsupportedError):
            responses.build_request(named_replay, stream=False, provider_id=bad_pid)


# ---------------------------------------------------------------------------
# R6: OpenAI strict=True schema additionalProperties: false helper
# ---------------------------------------------------------------------------


class _NestedItem(BaseModel):
    key: str
    count: int


class _StructuredPayload(BaseModel):
    title: str
    nested: _NestedItem
    items: list[_NestedItem]
    note: str | None


@pytest.mark.parametrize(
    "adapter_cls",
    [OpenAIChatCompletionsAdapter, OpenAIResponsesAdapter],
)
def test_r6_strict_schema_adds_additional_properties_false_without_mutating_input(
    adapter_cls: type[OpenAIChatCompletionsAdapter] | type[OpenAIResponsesAdapter],
) -> None:
    adapter = adapter_cls()
    is_chat = isinstance(adapter, OpenAIChatCompletionsAdapter)
    fmt_strict = LLMJsonSchemaFormat.from_type(_StructuredPayload)
    fmt_loose = LLMJsonSchemaFormat.from_type(_StructuredPayload, strict=False)
    orig_schema = copy.deepcopy(fmt_strict.json_schema)
    assert "additionalProperties" not in orig_schema

    tool_params = {
        "type": "object",
        "properties": {
            "cfg": {
                "type": "object",
                "properties": {"flag": {"type": "boolean"}},
                "required": ["flag"],
            }
        },
        "required": ["cfg"],
    }
    orig_tool = copy.deepcopy(tool_params)

    spec_strict = adapter.build_request(
        _req(
            "go",
            tools=(
                LLMToolDefinition(name="run", parameters=tool_params, strict=True),
                LLMToolDefinition(name="loose", parameters=tool_params, strict=False),
            ),
            output_options=LLMOutputOptions(text_format=fmt_strict),
        ),
        stream=False,
    )
    sent_schema = (
        spec_strict.json_body["response_format"]["json_schema"]["schema"]
        if is_chat
        else spec_strict.json_body["text"]["format"]["schema"]
    )
    sent_strict_tool = (
        spec_strict.json_body["tools"][0]["function"]["parameters"]
        if is_chat
        else spec_strict.json_body["tools"][0]["parameters"]
    )
    sent_loose_tool = (
        spec_strict.json_body["tools"][1]["function"]["parameters"]
        if is_chat
        else spec_strict.json_body["tools"][1]["parameters"]
    )

    assert sent_schema["additionalProperties"] is False
    assert set(sent_schema["required"]) == {"title", "nested", "items", "note"}
    assert sent_schema["$defs"]["_NestedItem"]["additionalProperties"] is False
    assert sent_strict_tool["additionalProperties"] is False
    assert sent_strict_tool["properties"]["cfg"]["additionalProperties"] is False
    assert "additionalProperties" not in sent_loose_tool
    assert fmt_strict.json_schema == orig_schema
    assert tool_params == orig_tool

    # strict=False and native provider_options schemas remain untouched
    spec_loose = adapter.build_request(
        _req("go", output_options=LLMOutputOptions(text_format=fmt_loose)), stream=False
    )
    loose_schema = (
        spec_loose.json_body["response_format"]["json_schema"]["schema"]
        if is_chat
        else spec_loose.json_body["text"]["format"]["schema"]
    )
    assert "additionalProperties" not in loose_schema

    raw_schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    opt_values = (
        {
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "raw", "strict": True, "schema": raw_schema},
            }
        }
        if is_chat
        else {
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "raw",
                    "strict": True,
                    "schema": raw_schema,
                }
            }
        }
    )
    spec_ov = adapter.build_request(
        _req(
            "go",
            provider_options=(
                LLMProviderOptions(protocol=adapter.protocol, values=opt_values),
            ),
        ),
        stream=False,
    )
    ov_schema = (
        spec_ov.json_body["response_format"]["json_schema"]["schema"]
        if is_chat
        else spec_ov.json_body["text"]["format"]["schema"]
    )
    assert "additionalProperties" not in ov_schema


# ---------------------------------------------------------------------------
# R7 & R13: Responses unknown message preservation & Chat assistant grouping
# ---------------------------------------------------------------------------


async def test_r7_r13_responses_preserves_unknown_message_intact_and_replays() -> None:
    adapter = OpenAIResponsesAdapter()
    raw_mixed = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "content": [
            {"type": "output_text", "text": "A"},
            {"type": "output_audio", "transcript": "hi", "data": "QUJD"},
            {"type": "output_text", "text": "B"},
        ],
    }
    raw_unknown = {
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
            "output": [raw_mixed, raw_unknown, raw_fc],
        },
        request=_req(),
        provider_id="conn-r7",
    )
    assert len(resp.output) == 3
    assert isinstance(resp.output[0], LLMProviderItem)
    assert resp.output[0].provider_type == "message"
    assert resp.output[0].native.payload == raw_mixed
    assert isinstance(resp.output[1], LLMProviderItem)
    assert resp.output[1].native.payload == raw_unknown
    assert isinstance(resp.output[2], LLMToolCall)
    assert resp.output[2].native is not None
    assert resp.output[2].native.payload["vendor_trace"] == "trace-42"

    edited_tc = resp.output[2].model_copy(update={"arguments": '{"edited":true}'})
    replay_spec = adapter.build_request(
        LLMRequest(model="gpt-5", input=(resp.output[0], resp.output[1], edited_tc)),
        stream=False,
        provider_id="conn-r7",
    )
    assert replay_spec.json_body["input"][:2] == [raw_mixed, raw_unknown]
    assert replay_spec.json_body["input"][2]["vendor_trace"] == "trace-42"
    assert replay_spec.json_body["input"][2]["arguments"] == '{"edited":true}'

    sse_resp = _sse(
        [
            (
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": raw_unknown,
                },
            ),
            (
                "response.completed",
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_u2",
                        "model": "gpt-5",
                        "status": "completed",
                        "output": [raw_unknown],
                    },
                },
            ),
        ]
    )
    async with _mock_client([sse_resp]) as client:
        provider = HTTPLLMProvider(
            adapter,
            base_url="https://api.openai.com/v1",
            provider_id="conn-r7",
            client=client,
        )
        chunks, _ = await _collect_stream(provider, _req())
    items = [c for c in chunks if isinstance(c, LLMStreamItem)]
    assert len(items) == 1
    assert isinstance(items[0].item, LLMProviderItem)
    assert items[0].item.native.payload == raw_unknown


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
    assert adapter.build_request(req, stream=False).json_body["messages"] == [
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
# R8 & R14: Case-insensitive headers, credential redaction & __cause__ policy
# ---------------------------------------------------------------------------


async def test_r8_r14_headers_redaction_and_cause_preservation() -> None:
    captured: list[httpx.Request] = []
    url_secret, hdr_secret, client_secret, adapter_secret = (
        "url-pass-98765",
        "header-secret-54321",
        "client-token-24680",
        "adapter-key-77777",
    )
    outcomes: list[Any] = [
        _chat_resp("ok"),
        httpx.Response(
            500,
            json={
                "error": {
                    "message": f"failed {hdr_secret} {client_secret} {adapter_secret}",
                    "code": f"code_{hdr_secret}",
                    "type": f"type_{client_secret}",
                }
            },
        ),
        httpx.Response(500, json={"error": {"message": f"upstream {url_secret}"}}),
        httpx.ReadTimeout("plain socket timeout"),
        httpx.ReadTimeout(f"timeout leaking {url_secret} {hdr_secret}"),
        httpx.Response(
            200,
            json={
                "id": "r_fail",
                "status": "failed",
                "error": {"code": "err", "message": f"leaked {hdr_secret}"},
            },
        ),
    ]

    async with _mock_client(
        outcomes,
        captured_requests=captured,
        headers={"X-API-Key": client_secret},
    ) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(
                headers={
                    "authorization": "Bearer adapter-default",
                    "x-custom": "from-adapter",
                    "X-Auth-Token": adapter_secret,
                }
            ),
            base_url="https://api.example.com/v1",
            headers={
                "Authorization": f"Bearer {hdr_secret}",
                "X-Custom": "from-connection",
            },
            client=client,
        )
        assert hdr_secret not in repr(provider)

        await provider.ainvoke(_req())
        assert captured[0].headers.get_list("authorization") == [f"Bearer {hdr_secret}"]
        assert captured[0].headers.get_list("x-custom") == ["from-connection"]

        with pytest.raises(ProviderAPIError) as api_err:
            await provider.ainvoke(_req())
        for secret in (hdr_secret, client_secret, adapter_secret):
            assert secret not in str(api_err.value)
            assert secret not in (api_err.value.error_code or "")
            assert secret not in (api_err.value.error_type or "")

        url_provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url=f"https://svc:{url_secret}@api.example.com/v1",
            headers={"X-API-Key": hdr_secret},
            client=client,
        )
        assert url_secret not in repr(url_provider)

        with pytest.raises(ProviderAPIError) as url_err:
            await url_provider.ainvoke(_req())
        assert url_secret not in str(url_err.value)

        # Clean timeout preserves __cause__; secret-leaking timeout suppresses __cause__.
        with pytest.raises(ProviderTimeoutError) as clean_err:
            await url_provider.ainvoke(_req())
        assert isinstance(clean_err.value.__cause__, httpx.ReadTimeout)

        with pytest.raises(ProviderTimeoutError) as leaky_err:
            await url_provider.ainvoke(_req())
        assert url_secret not in str(leaky_err.value)
        assert hdr_secret not in str(leaky_err.value)
        assert leaky_err.value.__cause__ is None

        # Responses 2xx status="failed" also redacts secrets
        resp_provider = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.openai.com/v1",
            api_key=hdr_secret,
            client=client,
        )
        with pytest.raises(ProviderAPIError) as r_err:
            await resp_provider.ainvoke(_req())
        assert hdr_secret not in str(r_err.value)


# ---------------------------------------------------------------------------
# R9: Chat streaming vs non-streaming equivalence & malformed stream tool calls
# ---------------------------------------------------------------------------


async def test_r9_chat_streaming_and_non_streaming_equivalence_and_tool_validation() -> (
    None
):
    ann = {"type": "url_citation", "url": "https://example.com"}
    usage = {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}
    outcomes = [
        _chat_resp(
            "Answer",
            id="cmpl-eq",
            finish_reason="tool_calls",
            usage=usage,
            headers={"x-request-id": "req-eq"},
            top_extra={"system_fingerprint": "fp_1"},
            reasoning_content="plan A",
            annotations=[ann],
            tool_calls=[
                _tc_delta(
                    id="call_1", type="function", name="search", arguments='{"q":"hi"}'
                ),
                _tc_delta(
                    id="call_2", type="function", name="fetch", arguments='{"id":2}'
                ),
            ],
        ),
        _sse(
            [
                _chat_chunk(
                    {"reasoning_content": "plan "},
                    id="cmpl-eq",
                    system_fingerprint="fp_1",
                ),
                _chat_chunk({"reasoning_content": "A"}, id="cmpl-eq"),
                _chat_chunk({"content": "Ans", "annotations": [ann]}, id="cmpl-eq"),
                _chat_chunk({"content": "wer"}, id="cmpl-eq"),
                _chat_chunk(
                    {
                        "tool_calls": [
                            _tc_delta(
                                0,
                                id="call_1",
                                type="function",
                                name="search",
                                arguments='{"q":',
                            )
                        ]
                    },
                    id="cmpl-eq",
                ),
                _chat_chunk(
                    {
                        "tool_calls": [
                            _tc_delta(0, arguments='"hi"}'),
                            _tc_delta(
                                1,
                                id="call_2",
                                type="function",
                                name="fetch",
                                arguments='{"id":2}',
                            ),
                        ]
                    },
                    id="cmpl-eq",
                ),
                _chat_chunk({}, id="cmpl-eq", finish_reason="tool_calls"),
                {"id": "cmpl-eq", "model": "gpt-5", "choices": [], "usage": usage},
                "[DONE]",
            ],
            headers={"x-request-id": "req-eq"},
        ),
        _sse(
            [
                _chat_chunk(
                    {"tool_calls": [_tc_delta(id="c1", name="f", arguments="{}")]},
                    id="bad1",
                ),
                "[DONE]",
            ]
        ),
        _sse(
            [
                _chat_chunk(
                    {"tool_calls": [_tc_delta(0, name="f", arguments="{}")]}, id="bad2"
                ),
                _chat_chunk({}, id="bad2", finish_reason="tool_calls"),
                "[DONE]",
            ]
        ),
    ]

    async with _mock_client(outcomes) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            provider_id="conn-eq",
            client=client,
        )
        r_sync = await provider.ainvoke(_req("go"))
        _, r_stream = await _collect_stream(provider, _req("go"))
        assert r_stream == r_sync
        assert isinstance(r_stream.output[1], LLMMessage)
        assert isinstance(r_stream.output[1].content[0], TextContent)
        assert r_stream.output[1].content[0].annotations == (ann,)

        for _ in range(2):
            with pytest.raises(ProviderProtocolError):
                await _collect_stream(provider, _req("go"))


# ---------------------------------------------------------------------------
# R10 & R15: Anonymous plaintext reasoning & explicit native reasoning field map
# ---------------------------------------------------------------------------


async def test_r10_r15_reasoning_anonymous_replay_and_explicit_native_field() -> None:
    sent_bodies: list[dict[str, Any]] = []
    outcomes = [
        _chat_resp(
            "answer 1",
            id="r10-1",
            model="deepseek-reasoner",
            reasoning_content="step 1",
        ),
        _chat_resp("answer 2", id="r10-2", model="deepseek-reasoner"),
    ]
    async with _mock_client(outcomes, captured_bodies=sent_bodies) as client:
        adapter = OpenAIChatCompletionsAdapter()
        anon_provider = HTTPLLMProvider(
            adapter,
            base_url="https://api.example.com/v1",
            provider_id=None,
            client=client,
        )
        turn1 = _req("q1", model="deepseek-reasoner")
        r1 = await anon_provider.ainvoke(turn1)
        assert r1.reasoning == (LLMReasoning(text="step 1"),)
        assert r1.reasoning[0].native is None

        turn2 = LLMRequest(
            model="deepseek-reasoner",
            input=(
                *turn1.input,
                *r1.output,
                LLMMessage(role="user", content=(TextContent(text="q2"),)),
            ),
        )
        assert (await anon_provider.ainvoke(turn2)).text == "answer 2"

    assert sent_bodies[1]["messages"][1] == {
        "role": "assistant",
        "content": "answer 1",
        "reasoning_content": "step 1",
    }

    # R15: explicit native payload with `reasoning` key preserves `reasoning` field name
    explicit_reasoning = LLMReasoning(
        text="vendor thought",
        native=LLMNativeData(
            provider_id="conn-a",
            protocol="openai.chat_completions",
            payload={"reasoning": "vendor thought"},
        ),
    )
    spec_r = adapter.build_request(
        LLMRequest(model="m", input=(explicit_reasoning,)),
        stream=False,
        provider_id="conn-a",
    )
    assert spec_r.json_body["messages"] == [
        {"role": "assistant", "content": None, "reasoning": "vendor thought"}
    ]

    explicit_rc = LLMReasoning(
        text="rc thought",
        native=LLMNativeData(
            provider_id="conn-a",
            protocol="openai.chat_completions",
            payload={"reasoning_content": "rc thought"},
        ),
    )
    spec_rc = adapter.build_request(
        LLMRequest(model="m", input=(explicit_rc,)),
        stream=False,
        provider_id="conn-a",
    )
    assert spec_rc.json_body["messages"] == [
        {"role": "assistant", "content": None, "reasoning_content": "rc thought"}
    ]


@pytest.mark.parametrize("field_name", ["reasoning", "reasoning_content"])
async def test_r18_named_connection_preserves_reasoning_field_on_sync_and_stream_replay(
    field_name: str,
) -> None:
    sent_bodies: list[dict[str, Any]] = []
    outcomes = [
        # 1. Named connection non-streaming turn 1
        _chat_resp("ans 1", id="r18-sync", **{field_name: "step 1"}),
        # 2. Named connection non-streaming turn 2 (replay of turn 1)
        _chat_resp("ans 2", id="r18-sync-2"),
        # 3. Named connection streaming turn 1
        _sse(
            [
                _chat_chunk({field_name: "step "}, id="r18-stream"),
                _chat_chunk({field_name: "1"}, id="r18-stream"),
                _chat_chunk({"content": "ans 1"}, id="r18-stream"),
                _chat_chunk({}, id="r18-stream", finish_reason="stop"),
                "[DONE]",
            ]
        ),
        # 4. Named connection turn 2 (replay of streaming turn 1)
        _chat_resp("ans 3", id="r18-stream-2"),
        # 5. Anonymous connection streaming turn 1 (must still drop native & replay cleanly)
        _sse(
            [
                _chat_chunk({field_name: "anon step"}, id="r18-anon"),
                _chat_chunk({"content": "anon ans"}, id="r18-anon"),
                _chat_chunk({}, id="r18-anon", finish_reason="stop"),
                "[DONE]",
            ]
        ),
        # 6. Anonymous connection turn 2
        _chat_resp("anon ok", id="r18-anon-2"),
    ]

    async with _mock_client(outcomes, captured_bodies=sent_bodies) as client:
        adapter = OpenAIChatCompletionsAdapter()
        named = HTTPLLMProvider(
            adapter,
            base_url="https://api.example.com/v1",
            provider_id="conn-r18",
            client=client,
        )
        anon = HTTPLLMProvider(
            adapter,
            base_url="https://api.example.com/v1",
            provider_id=None,
            client=client,
        )

        turn1 = _req("q1")
        r_sync = await named.ainvoke(turn1)
        assert r_sync.reasoning[0].text == "step 1"
        assert r_sync.reasoning[0].native == LLMNativeData(
            provider_id="conn-r18",
            protocol="openai.chat_completions",
            payload={field_name: "step 1"},
        )
        await named.ainvoke(
            LLMRequest(
                model="gpt-5",
                input=(
                    *turn1.input,
                    *r_sync.output,
                    LLMMessage(role="user", content=(TextContent(text="q2"),)),
                ),
            )
        )

        _, r_stream = await _collect_stream(named, turn1)
        assert r_stream.reasoning == r_sync.reasoning
        await named.ainvoke(
            LLMRequest(
                model="gpt-5",
                input=(
                    *turn1.input,
                    *r_stream.output,
                    LLMMessage(role="user", content=(TextContent(text="q3"),)),
                ),
            )
        )

        _, r_anon = await _collect_stream(anon, turn1)
        assert r_anon.reasoning == (LLMReasoning(text="anon step"),)
        assert r_anon.reasoning[0].native is None
        await anon.ainvoke(
            LLMRequest(
                model="gpt-5",
                input=(
                    *turn1.input,
                    *r_anon.output,
                    LLMMessage(role="user", content=(TextContent(text="q4"),)),
                ),
            )
        )

    expected_replayed = {"role": "assistant", "content": "ans 1", field_name: "step 1"}
    assert sent_bodies[1]["messages"][1] == expected_replayed
    assert sent_bodies[3]["messages"][1] == expected_replayed
    assert sent_bodies[5]["messages"][1] == {
        "role": "assistant",
        "content": "anon ans",
        "reasoning_content": "anon step",
    }


# ---------------------------------------------------------------------------
# R11, R12, R17: Streaming tool_call keys, conflicts, custom tools & no guessing
# ---------------------------------------------------------------------------


async def test_r11_r12_r17_streaming_tool_calls_keys_custom_and_unknown_fields() -> (
    None
):
    custom_tc = {
        "id": "ct_1",
        "type": "custom",
        "custom": {"name": "sql_exec", "input": "SELECT 1"},
    }
    outcomes = [
        # 1. R11: sparse interleaved indices 0 and 2
        _sse(
            [
                _chat_chunk(
                    {
                        "tool_calls": [
                            _tc_delta(
                                0,
                                id="c0",
                                type="function",
                                name="f0",
                                arguments='{"a":',
                            )
                        ]
                    },
                    id="sp1",
                ),
                _chat_chunk(
                    {
                        "tool_calls": [
                            _tc_delta(
                                2,
                                id="c2",
                                type="function",
                                name="f2",
                                arguments='{"b":2}',
                            )
                        ]
                    },
                    id="sp1",
                ),
                _chat_chunk({"tool_calls": [_tc_delta(0, arguments="1}")]}, id="sp1"),
                _chat_chunk({}, id="sp1", finish_reason="tool_calls"),
                "[DONE]",
            ]
        ),
        # 2. R11: conflicting call_id on same index
        _sse(
            [
                _chat_chunk(
                    {
                        "tool_calls": [
                            _tc_delta(
                                0, id="c0", type="function", name="f0", arguments="{"
                            )
                        ]
                    }
                ),
                _chat_chunk(
                    {"tool_calls": [_tc_delta(0, id="c_other", arguments="}")]}
                ),
                "[DONE]",
            ]
        ),
        # 3 & 4. R12: non-function custom tool call (sync & stream)
        _chat_resp(
            None, id="c-r12", finish_reason="tool_calls", tool_calls=[custom_tc]
        ),
        _sse(
            [
                _chat_chunk(
                    {
                        "tool_calls": [
                            _tc_delta(
                                0,
                                id="ct_1",
                                type="custom",
                                custom={"name": "sql_exec", "input": "SELECT "},
                            )
                        ]
                    },
                    id="c-r12",
                ),
                _chat_chunk(
                    {"tool_calls": [_tc_delta(0, custom={"input": "1"})]}, id="c-r12"
                ),
                _chat_chunk({}, id="c-r12", finish_reason="tool_calls"),
                "[DONE]",
            ]
        ),
        # 5. R17: unknown string fields are NOT recursively concatenated across chunks
        _sse(
            [
                _chat_chunk(
                    {
                        "tool_calls": [
                            _tc_delta(
                                0,
                                id="c9",
                                type="function",
                                name="run",
                                arguments='{"x":',
                                status="in_progress",
                                meta={"stage": "init"},
                            )
                        ]
                    },
                    id="r17",
                ),
                _chat_chunk(
                    {
                        "tool_calls": [
                            _tc_delta(
                                0,
                                arguments="1}",
                                status="completed",
                                meta={"stage": "done"},
                            )
                        ]
                    },
                    id="r17",
                ),
                _chat_chunk({}, id="r17", finish_reason="tool_calls"),
                "[DONE]",
            ]
        ),
    ]

    async with _mock_client(outcomes) as client:
        adapter = OpenAIChatCompletionsAdapter()
        provider = HTTPLLMProvider(
            adapter,
            base_url="https://api.example.com/v1",
            provider_id="conn-tc",
            client=client,
        )
        chunks_sp, _ = await _collect_stream(provider, _req("go"))
        assert [c.item_key for c in chunks_sp if isinstance(c, LLMStreamDelta)] == [
            "tool_call_0",
            "tool_call_2",
            "tool_call_0",
        ]
        assert [c.item_key for c in chunks_sp if isinstance(c, LLMStreamItem)] == [
            "tool_call_0",
            "tool_call_2",
        ]

        with pytest.raises(ProviderProtocolError, match="Conflicting tool_call id"):
            await _collect_stream(provider, _req("go"))

        r_sync = await provider.ainvoke(_req("query"))
        chunks_custom, r_stream = await _collect_stream(provider, _req("query"))
        assert r_sync == r_stream
        assert r_sync.tool_calls == ()
        assert isinstance(r_sync.output[0], LLMProviderItem)
        assert r_sync.output[0].provider_type == "tool_call.custom"
        assert r_sync.output[0].native.payload == custom_tc
        assert not any(isinstance(c, LLMStreamDelta) for c in chunks_custom)

        replay_spec = adapter.build_request(
            LLMRequest(model="gpt-5", input=r_sync.output),
            stream=False,
            provider_id="conn-tc",
        )
        assert replay_spec.json_body["messages"] == [
            {"role": "assistant", "content": None, "tool_calls": [custom_tc]}
        ]

        # R17 check: unknown fields took latest value, NOT concatenated!
        _, r_r17 = await _collect_stream(provider, _req("go"))
        tc = r_r17.tool_calls[0]
        assert tc.arguments == '{"x":1}'
        assert tc.native is not None
        assert tc.native.payload["status"] == "completed"
        assert tc.native.payload["meta"] == {"stage": "done"}


# ---------------------------------------------------------------------------
# R16 & §3: Post-finish_reason guard, model fallback, audio default, bad status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "follow_up_finish",
    [None, "stop"],
)
async def test_r16_chat_rejects_generation_after_finish_reason(
    follow_up_finish: str | None,
) -> None:
    sse_bad = _sse(
        [
            _chat_chunk({"content": "ok"}, finish_reason="stop"),
            _chat_chunk({"content": "extra"}, finish_reason=follow_up_finish),
            "[DONE]",
        ]
    )
    async with _mock_client([sse_bad]) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )
        with pytest.raises(ProviderProtocolError, match="after finish_reason"):
            await _collect_stream(provider, _req())


async def test_r16_and_section3_valid_post_finish_model_fallback_audio_and_bad_status() -> (
    None
):
    chat_req = _req(
        model="base-chat",
        provider_options=(
            LLMProviderOptions(
                protocol="openai.chat_completions", values={"model": "override-chat"}
            ),
        ),
    )
    resp_req = _req(
        model="base-resp",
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

    # Chat: missing model falls back to override, unknown audio format -> application/octet-stream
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
    assert isinstance(r_chat.media[0], AudioContent)
    assert isinstance(r_chat.media[0].source, DataSource)
    assert r_chat.media[0].source.mime_type == "application/octet-stream"

    # Chat: empty delta + repeated finish_reason + late usage remain legal
    sse_valid_post = _sse(
        [
            _chat_chunk({"content": "ok"}, finish_reason="stop"),
            _chat_chunk({}, finish_reason="stop"),
            {
                "id": "s1",
                "model": "gpt-5",
                "choices": [],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 1,
                    "total_tokens": 4,
                },
            },
            "[DONE]",
        ]
    )
    async with _mock_client([sse_valid_post]) as client:
        provider = HTTPLLMProvider(
            chat_adapter, base_url="https://api.example.com/v1", client=client
        )
        _, r_post = await _collect_stream(provider, _req())
    assert r_post.text == "ok"
    assert r_post.usage is not None and r_post.usage.total_tokens == 4

    # Responses: model fallback & unhashable non-string status -> ProviderProtocolError
    resp_adapter = OpenAIResponsesAdapter()
    assert (
        resp_adapter.parse_response(
            {"id": "r1", "status": "completed", "output": []}, request=resp_req
        ).model
        == "override-resp"
    )
    for bad_status in (["completed"], {"state": "completed"}):
        with pytest.raises(ProviderProtocolError):
            resp_adapter.parse_response(
                {"id": "r_bad", "status": bad_status, "output": []}, request=resp_req
            )

    # Embeddings: model fallback
    async with _mock_client(
        [httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.5]}]})]
    ) as client:
        emb_provider = HTTPEmbeddingProvider(
            OpenAIEmbeddingsAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )
        assert (await emb_provider.ainvoke(emb_req)).model == "override-emb"


# ---------------------------------------------------------------------------
# Phase 3 Round-4 regressions: R18, R19, R20, R21, R22
# ---------------------------------------------------------------------------


async def test_r18_responses_anonymous_reasoning_replay_normal_and_streaming() -> None:
    """R18: Ordinary Responses reasoning replays on anonymous connections (normal & streaming);
    encrypted/vendor reasoning and cross-connection native payloads still require explicit provider_id.
    """
    sent_bodies: list[dict[str, Any]] = []
    plain_reasoning = {
        "id": "rs_plain",
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": "Step 1"}],
        "content": [{"type": "reasoning_text", "text": "Detailed thought"}],
    }
    plain_resp_payload = {
        "id": "resp_1",
        "model": "gpt-5",
        "status": "completed",
        "output": [
            plain_reasoning,
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Answer"}],
            },
        ],
    }
    sse_plain = _sse(
        [
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": plain_reasoning,
            },
            {"type": "response.completed", "response": plain_resp_payload},
        ]
    )
    encrypted_resp = {
        "id": "resp_enc",
        "model": "gpt-5",
        "status": "completed",
        "output": [
            {
                "id": "rs_enc",
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "Hidden"}],
                "encrypted_content": "gAAAA_opaque",
            }
        ],
    }
    vendor_resp = {
        "id": "resp_vendor",
        "model": "gpt-5",
        "status": "completed",
        "output": [
            {
                "id": "rs_vendor",
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "Custom"}],
                "vendor_token": "tok_123",
            }
        ],
    }

    responses = [
        httpx.Response(200, json=plain_resp_payload),  # 1. anon normal
        httpx.Response(200, json=plain_resp_payload),  # 2. anon normal replay
        sse_plain,  # 3. anon streaming
        httpx.Response(200, json=plain_resp_payload),  # 4. anon streaming replay
        httpx.Response(200, json=encrypted_resp),  # 5. anon encrypted decode
        httpx.Response(200, json=vendor_resp),  # 6. anon vendor-ext decode
        httpx.Response(200, json=plain_resp_payload),  # 7. identified decode
        httpx.Response(200, json=plain_resp_payload),  # 8. identified replay
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(request.content))
        return responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anon = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.example.com/v1",
            provider_id=None,
            client=client,
        )
        # 1 & 2: Anonymous normal response -> replay succeeds!
        r1 = await anon.ainvoke(_req("hi"))
        assert isinstance(r1.output[0], LLMReasoning)
        assert r1.output[0].native is None
        assert r1.output[0].summary == ("Step 1",)
        assert r1.output[0].text == "Detailed thought"
        await anon.ainvoke(
            LLMRequest(
                model="gpt-5",
                input=(
                    *r1.output,
                    LLMMessage(role="user", content=(TextContent(text="next"),)),
                ),
            )
        )
        assert sent_bodies[1]["input"][0] == {
            "type": "reasoning",
            "id": "rs_plain",
            "summary": [{"type": "summary_text", "text": "Step 1"}],
            "content": [{"type": "reasoning_text", "text": "Detailed thought"}],
        }

        # 3 & 4: Anonymous streaming response -> replay succeeds!
        _, r_stream = await _collect_stream(anon, _req("hi"))
        assert isinstance(r_stream.output[0], LLMReasoning)
        assert r_stream.output[0].native is None
        await anon.ainvoke(
            LLMRequest(
                model="gpt-5",
                input=(
                    *r_stream.output,
                    LLMMessage(role="user", content=(TextContent(text="next"),)),
                ),
            )
        )
        assert sent_bodies[3]["input"][0]["type"] == "reasoning"

        # 5: Encrypted reasoning on anonymous connection keeps native & rejects anonymous replay.
        r_enc = await anon.ainvoke(_req("enc"))
        assert isinstance(r_enc.output[0], LLMReasoning)
        assert r_enc.output[0].native is not None
        with pytest.raises(ProviderUnsupportedError):
            await anon.ainvoke(LLMRequest(model="gpt-5", input=r_enc.output))

        # 6: Vendor-extended reasoning on anonymous connection keeps native & rejects anonymous replay.
        r_vendor = await anon.ainvoke(_req("vendor"))
        assert isinstance(r_vendor.output[0], LLMReasoning)
        assert r_vendor.output[0].native is not None
        with pytest.raises(ProviderUnsupportedError):
            await anon.ainvoke(LLMRequest(model="gpt-5", input=r_vendor.output))

        # 7 & 8: Identified connection retains verbatim native & still blocks cross-connection replay.
        identified = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.example.com/v1",
            provider_id="openai-main",
            client=client,
        )
        other = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.example.com/v1",
            provider_id="openai-other",
            client=client,
        )
        r_id = await identified.ainvoke(_req("id"))
        assert isinstance(r_id.output[0], LLMReasoning)
        assert r_id.output[0].native is not None
        assert r_id.output[0].native.provider_id == "openai-main"
        await identified.ainvoke(LLMRequest(model="gpt-5", input=r_id.output))
        with pytest.raises(ProviderUnsupportedError):
            await other.ainvoke(LLMRequest(model="gpt-5", input=r_id.output))

    # Chat Completions anonymous AudioContent without server id has native=None,
    # while AudioContent with server id retains native and blocks anonymous replay.
    chat_adapter = OpenAIChatCompletionsAdapter()
    portable_audio_resp = chat_adapter.parse_response(
        _chat_resp(
            content=None, audio={"data": "V0FW", "transcript": "hi", "format": "wav"}
        ).json(),
        request=_req("hi"),
        provider_id=None,
    )
    server_audio_resp = chat_adapter.parse_response(
        _chat_resp(
            content=None, audio={"id": "aud_1", "data": "V0FW", "transcript": "hi"}
        ).json(),
        request=_req("hi"),
        provider_id=None,
    )
    assert isinstance(portable_audio_resp.output[0], LLMMessage)
    assert isinstance(portable_audio_resp.output[0].content[0], AudioContent)
    assert portable_audio_resp.output[0].content[0].native is None
    assert isinstance(server_audio_resp.output[0], LLMMessage)
    assert isinstance(server_audio_resp.output[0].content[0], AudioContent)
    assert server_audio_resp.output[0].content[0].native is not None
    with pytest.raises(ProviderUnsupportedError):
        chat_adapter.build_request(
            LLMRequest(model="gpt-5", input=server_audio_resp.output),
            stream=False,
            provider_id=None,
        )


@pytest.mark.parametrize(
    "adapter_cls",
    [OpenAIChatCompletionsAdapter, OpenAIResponsesAdapter],
)
def test_r19_r25_openai_strict_schema_conservative_boundary(
    adapter_cls: type[OpenAIChatCompletionsAdapter] | type[OpenAIResponsesAdapter],
) -> None:
    """R19/R25: OpenAI strict=True only injects additionalProperties:false and rejects optional/nullable/default_factory fields not in required."""
    from pydantic import Field

    from autoagent.agent.tools import FunctionTool

    adapter = adapter_cls()
    is_chat = isinstance(adapter, OpenAIChatCompletionsAdapter)

    class _WithDefault(BaseModel):
        title: str
        count: int = 1

    class _WithOptionalNull(BaseModel):
        title: str
        note: str | None = None

    class _WithDefaultFactory(BaseModel):
        title: str
        tags: list[str] | None = Field(default_factory=lambda: ["fallback"])

    class _WithDict(BaseModel):
        meta: dict[str, int]

    class _NestedStrict(BaseModel):
        label: str
        note: str | None

    class _OuterStrict(BaseModel):
        item: _NestedStrict
        items: list[_NestedStrict]

    def fn_with_default(query: str, limit: int = 5) -> str:
        return f"{query}:{limit}"

    def fn_with_optional_null(query: str, note: str | None = None) -> str:
        return f"{query}:{note}"

    def fn_with_typed_kwargs(base: int, **weights: int) -> dict[str, int]:
        return {"base": base, **weights}

    def fn_strict_ok(query: str, note: str | None) -> str:
        return f"{query}:{note}"

    # 1. Required nullable fields & nested required schemas succeed without mutating inputs.
    ok_tool = FunctionTool(fn_strict_ok, strict=True)
    orig_ok_params = copy.deepcopy(ok_tool.definition.parameters)
    fmt_nested = LLMJsonSchemaFormat.from_type(_OuterStrict, strict=True)
    orig_nested = copy.deepcopy(fmt_nested.json_schema)

    spec_ok = adapter.build_request(
        _req(
            "go",
            tools=(
                ok_tool.definition,
                LLMToolDefinition(
                    name="empty",
                    parameters={"type": "object", "properties": {}},
                    strict=True,
                ),
            ),
            output_options=LLMOutputOptions(text_format=fmt_nested),
        ),
        stream=False,
    )
    sent_ok = (
        spec_ok.json_body["tools"][0]["function"]["parameters"]
        if is_chat
        else spec_ok.json_body["tools"][0]["parameters"]
    )
    sent_empty = (
        spec_ok.json_body["tools"][1]["function"]["parameters"]
        if is_chat
        else spec_ok.json_body["tools"][1]["parameters"]
    )
    sent_nested = (
        spec_ok.json_body["response_format"]["json_schema"]["schema"]
        if is_chat
        else spec_ok.json_body["text"]["format"]["schema"]
    )
    assert sent_ok["additionalProperties"] is False
    assert set(sent_ok["required"]) == {"query", "note"}
    assert sent_empty["additionalProperties"] is False
    assert sent_nested["additionalProperties"] is False
    assert sent_nested["$defs"]["_NestedStrict"]["additionalProperties"] is False
    assert ok_tool.definition.parameters == orig_ok_params
    assert fmt_nested.json_schema == orig_nested

    # 2. Incompatible schemas (including optional nullable & default_factory) MUST raise under strict=True.
    incompatible_schemas = [
        LLMJsonSchemaFormat.from_type(_WithDefault, strict=True).json_schema,
        LLMJsonSchemaFormat.from_type(_WithOptionalNull, strict=True).json_schema,
        LLMJsonSchemaFormat.from_type(_WithDefaultFactory, strict=True).json_schema,
        LLMJsonSchemaFormat.from_type(_WithDict, strict=True).json_schema,
        FunctionTool(fn_with_default, strict=True).definition.parameters,
        FunctionTool(fn_with_optional_null, strict=True).definition.parameters,
        FunctionTool(fn_with_typed_kwargs, strict=True).definition.parameters,
        {"type": "object", "properties": {"opt": {"type": "string"}}},
        {
            "$defs": {"OptStr": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
            "type": "object",
            "properties": {"tag": {"$ref": "#/$defs/OptStr"}},
        },
        {
            "type": "object",
            "properties": {
                "child": {"type": "object", "properties": {"x": {"type": "integer"}}}
            },
            "required": ["child"],
        },
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a"],
            "additionalProperties": True,
        },
        {"type": "array", "items": {"type": "string"}},
        {"type": ["object", "null"], "properties": {}},
    ]
    for bad_schema in incompatible_schemas:
        with pytest.raises(ProviderUnsupportedError):
            adapter.build_request(
                _req(
                    "go",
                    tools=(
                        LLMToolDefinition(
                            name="bad", parameters=bad_schema, strict=True
                        ),
                    ),
                ),
                stream=False,
            )
        with pytest.raises(ProviderUnsupportedError):
            adapter.build_request(
                _req(
                    "go",
                    output_options=LLMOutputOptions(
                        text_format=LLMJsonSchemaFormat(
                            name="bad", json_schema=bad_schema, strict=True
                        )
                    ),
                ),
                stream=False,
            )
        # Same schema succeeds when strict=False.
        adapter.build_request(
            _req(
                "go",
                tools=(
                    LLMToolDefinition(
                        name="loose", parameters=bad_schema, strict=False
                    ),
                ),
                output_options=LLMOutputOptions(
                    text_format=LLMJsonSchemaFormat(
                        name="loose", json_schema=bad_schema, strict=False
                    )
                ),
            ),
            stream=False,
        )


@pytest.mark.parametrize(
    "adapter_cls",
    [OpenAIChatCompletionsAdapter, OpenAIResponsesAdapter],
)
def test_r23_provider_options_override_bypasses_strict_schema_validation(
    adapter_cls: type[OpenAIChatCompletionsAdapter] | type[OpenAIResponsesAdapter],
) -> None:
    """R23: Fields replaced by provider_options skip strict schema conversion/validation and honor priority."""
    adapter = adapter_cls()
    is_chat = isinstance(adapter, OpenAIChatCompletionsAdapter)
    fmt_key = "response_format" if is_chat else "text"

    incompatible_schema = {
        "type": "object",
        "properties": {"opt": {"type": "string"}},
    }
    bad_tool = LLMToolDefinition(
        name="bad_tool", parameters=incompatible_schema, strict=True
    )
    bad_fmt = LLMJsonSchemaFormat(
        name="bad_fmt", json_schema=incompatible_schema, strict=True
    )

    proto_tools = [
        {
            "type": "function",
            "function": {
                "name": "proto_native",
                "strict": True,
                "parameters": {"type": "object", "additionalProperties": True},
            },
        }
        if is_chat
        else {"type": "web_search_preview"}
    ]
    conn_tools = [
        {
            "type": "function",
            "function": {
                "name": "conn_native",
                "strict": True,
                "parameters": {
                    "type": "object",
                    "properties": {"x": {"type": "string"}},
                },
            },
        }
        if is_chat
        else {
            "type": "function",
            "name": "conn_native",
            "strict": True,
            "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
        }
    ]
    proto_fmt = (
        {
            "type": "json_schema",
            "json_schema": {
                "name": "proto_raw",
                "strict": True,
                "schema": {"type": "object", "additionalProperties": True},
            },
        }
        if is_chat
        else {
            "format": {
                "type": "json_schema",
                "name": "proto_raw",
                "strict": True,
                "schema": {"type": "object", "additionalProperties": True},
            }
        }
    )
    conn_fmt = (
        {"type": "json_object"} if is_chat else {"format": {"type": "json_object"}}
    )

    # 1. Protocol-level and connection-level overrides skip strict validation & follow priority.
    req_override = _req(
        "go",
        tools=(bad_tool,),
        output_options=LLMOutputOptions(text_format=bad_fmt),
        provider_options=(
            LLMProviderOptions(
                protocol=adapter.protocol,
                values={"tools": proto_tools, fmt_key: proto_fmt},
            ),
            LLMProviderOptions(
                protocol=adapter.protocol,
                provider_id="conn-a",
                values={"tools": conn_tools, fmt_key: conn_fmt},
            ),
        ),
    )
    spec_conn = adapter.build_request(req_override, stream=False, provider_id="conn-a")
    assert spec_conn.json_body["tools"] == conn_tools
    assert spec_conn.json_body[fmt_key] == conn_fmt

    spec_other = adapter.build_request(
        req_override, stream=False, provider_id="conn-other"
    )
    assert spec_other.json_body["tools"] == proto_tools
    assert spec_other.json_body[fmt_key] == proto_fmt

    # 2. Non-matching protocol/provider_id does NOT bypass validation.
    req_wrong_scope = _req(
        "go",
        tools=(bad_tool,),
        provider_options=(
            LLMProviderOptions(
                protocol="other.protocol",
                values={"tools": proto_tools},
            ),
            LLMProviderOptions(
                protocol=adapter.protocol,
                provider_id="conn-only",
                values={"tools": conn_tools},
            ),
        ),
    )
    with pytest.raises(ProviderUnsupportedError):
        adapter.build_request(req_wrong_scope, stream=False, provider_id="conn-other")

    # 3. Partial override: overriding tools only still validates text_format, and vice versa.
    with pytest.raises(ProviderUnsupportedError):
        adapter.build_request(
            _req(
                "go",
                tools=(bad_tool,),
                output_options=LLMOutputOptions(text_format=bad_fmt),
                provider_options=(
                    LLMProviderOptions(
                        protocol=adapter.protocol, values={"tools": proto_tools}
                    ),
                ),
            ),
            stream=False,
        )
    with pytest.raises(ProviderUnsupportedError):
        adapter.build_request(
            _req(
                "go",
                tools=(bad_tool,),
                output_options=LLMOutputOptions(text_format=bad_fmt),
                provider_options=(
                    LLMProviderOptions(
                        protocol=adapter.protocol, values={fmt_key: proto_fmt}
                    ),
                ),
            ),
            stream=False,
        )


async def test_r24_http_url_joining_preserves_percent_encoding() -> None:
    """R24: HTTP URL path joining uses HTTPX raw_path and preserves percent-encoding like %2F."""
    captured: list[tuple[str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((str(request.url), request.url.raw_path))
        return _chat_resp(content="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # 1. Base URL with %2F + query, relative path with %2F + request query override
        p1 = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(
                path="foo%2Fbar", query={"tier": "req", "x": "1"}
            ),
            base_url="https://api.example.com/v1/a%2Fb?api-version=2025-01&tier=base",
            client=client,
        )
        await p1.ainvoke(_req("hi"))

        # 2. Leading-slash path with %2F and inline query + query override
        p2 = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(
                path="/foo%2Fbar?tier=path&p=2", query={"p": "override"}
            ),
            base_url="https://api.example.com/v1/a%2Fb/?api-version=2025-01&tier=base",
            client=client,
        )
        await p2.ainvoke(_req("hi"))

        # 3. Empty path preserves encoded base path and query
        p3 = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(path=""),
            base_url="https://api.example.com/v1/a%2Fb?api-version=2025-01",
            client=client,
        )
        await p3.ainvoke(_req("hi"))

        # 4. Absolute URL path preserves %2F and %25 and merges query
        p4 = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(
                path="https://other.example.com/v2/c%2Fd/e%25f?a=1&b=2",
                query={"b": "3"},
            ),
            base_url="https://ignored.example.com/v1/x%2Fy",
            client=client,
        )
        await p4.ainvoke(_req("hi"))

    # 5. External client with encoded base_url and client params
    async with httpx.AsyncClient(
        base_url="https://api.example.com/v1/a%2Fb",
        params={"k": "client", "keep": "1"},
        transport=httpx.MockTransport(handler),
    ) as ext_client:
        p5 = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(path="/foo%2Fbar", query={"k": "req"}),
            client=ext_client,
        )
        await p5.ainvoke(_req("hi"))

    assert captured == [
        (
            "https://api.example.com/v1/a%2Fb/foo%2Fbar?api-version=2025-01&tier=req&x=1",
            b"/v1/a%2Fb/foo%2Fbar?api-version=2025-01&tier=req&x=1",
        ),
        (
            "https://api.example.com/v1/a%2Fb/foo%2Fbar?api-version=2025-01&tier=path&p=override",
            b"/v1/a%2Fb/foo%2Fbar?api-version=2025-01&tier=path&p=override",
        ),
        (
            "https://api.example.com/v1/a%2Fb?api-version=2025-01",
            b"/v1/a%2Fb?api-version=2025-01",
        ),
        (
            "https://other.example.com/v2/c%2Fd/e%25f?a=1&b=3",
            b"/v2/c%2Fd/e%25f?a=1&b=3",
        ),
        (
            "https://api.example.com/v1/a%2Fb/foo%2Fbar?k=req&keep=1",
            b"/v1/a%2Fb/foo%2Fbar?k=req&keep=1",
        ),
    ]


async def test_r20_http_base_url_query_merging_and_validation() -> None:
    """R20: Base URL query strings join path properly, merge/override with request query, and reject blank base_url."""
    for bad_url in ("", "   ", "not-a-url", "ftp://example.com/v1"):
        with pytest.raises(ValueError):
            HTTPLLMProvider(OpenAIChatCompletionsAdapter(), base_url=bad_url)

    captured_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        return _chat_resp(content="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(
                path="/chat/completions", query={"tier": "override", "extra": "1"}
            ),
            base_url="https://api.example.com/openai/deployments/gpt-5?api-version=2025-01&tier=base",
            client=client,
        )
        await provider.ainvoke(_req("hi"))

    async with httpx.AsyncClient(
        base_url="https://api.example.com/v1",
        params={"api-version": "2025-01", "tier": "client"},
        transport=httpx.MockTransport(handler),
    ) as client_with_base:
        provider_ext = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(query={"tier": "override", "trace": "on"}),
            client=client_with_base,
        )
        await provider_ext.ainvoke(_req("hi"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider_abs = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(
                path="https://custom.example.com/v2/chat?a=1&b=2",
                query={"b": "override", "c": "3"},
            ),
            base_url="https://ignored.example.com/v1",
            client=client,
        )
        await provider_abs.ainvoke(_req("hi"))

    assert captured_urls == [
        "https://api.example.com/openai/deployments/gpt-5/chat/completions?api-version=2025-01&tier=override&extra=1",
        "https://api.example.com/v1/chat/completions?api-version=2025-01&tier=override&trace=on",
        "https://custom.example.com/v2/chat?a=1&b=override&c=3",
    ]


async def test_r21_responses_stream_content_index_rejects_bool() -> None:
    """R21: Responses parse_stream ignores bool content_index / summary_index while keeping int indexes."""
    sse_resp = _sse(
        [
            {
                "type": "response.output_text.delta",
                "item_id": "msg_1",
                "content_index": True,
                "delta": "A",
            },
            {
                "type": "response.reasoning_summary_text.delta",
                "item_id": "rs_1",
                "summary_index": False,
                "delta": "B",
            },
            {
                "type": "response.output_text.delta",
                "item_id": "msg_1",
                "content_index": 0,
                "delta": "C",
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "model": "gpt-5",
                    "status": "completed",
                    "output": [
                        {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "AC"}],
                        }
                    ],
                },
            },
        ]
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        return sse_resp

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )
        chunks, _ = await _collect_stream(provider, _req("hi"))

    deltas = [c for c in chunks if isinstance(c, LLMStreamDelta)]
    assert [(d.delta, d.content_index) for d in deltas] == [
        ("A", None),
        ("B", None),
        ("C", 0),
    ]


def test_r22_empty_tuple_instructions_consistent_between_chat_and_responses() -> None:
    """R22: Empty tuple instructions=() is omitted in both Responses and Chat; '' and text remain intact."""
    chat = OpenAIChatCompletionsAdapter()
    responses = OpenAIResponsesAdapter()

    for omitted in (None, ()):
        req = _req("hi", instructions=omitted)
        chat_body = chat.build_request(req, stream=False).json_body
        resp_body = responses.build_request(req, stream=False).json_body
        assert chat_body is not None and resp_body is not None
        assert all(m["role"] != "system" for m in chat_body["messages"])
        assert "instructions" not in resp_body

    req_empty_str = _req("hi", instructions="")
    chat_empty = chat.build_request(req_empty_str, stream=False).json_body
    resp_empty = responses.build_request(req_empty_str, stream=False).json_body
    assert chat_empty is not None and resp_empty is not None
    assert chat_empty["messages"][0] == {"role": "system", "content": ""}
    assert resp_empty["instructions"] == ""

    req_tuple = _req(
        "hi", instructions=(TextContent(text="Be "), TextContent(text="brief."))
    )
    resp_tuple = responses.build_request(req_tuple, stream=False).json_body
    assert resp_tuple is not None and resp_tuple["instructions"] == "Be brief."
