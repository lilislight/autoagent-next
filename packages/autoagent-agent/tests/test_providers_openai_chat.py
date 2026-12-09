"""Offline MockTransport tests for OpenAIChatCompletionsAdapter and HTTPLLMProvider."""

import copy
import json
from typing import Any

import httpx
import pytest

from autoagent.agent.models import (
    AssetSource,
    AudioContent,
    DataSource,
    FileContent,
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
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    ProviderSource,
    TextContent,
    URLSource,
    VideoContent,
)
from autoagent.agent.providers import (
    HTTPLLMProvider,
    LLMProvider,
    OpenAIChatCompletionsAdapter,
    ProviderAPIError,
    ProviderProtocolError,
    ProviderUnsupportedError,
)


def _sse_response(
    blocks: list[str],
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    body = "".join(blocks).encode("utf-8")
    merged_headers = {"content-type": "text/event-stream", **(headers or {})}
    return httpx.Response(200, content=body, headers=merged_headers)


async def test_chat_completions_invoke_multiple_models_and_adapter_reuse() -> None:
    captured: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        payload = json.loads(req.content)
        return httpx.Response(
            200,
            headers={"x-request-id": f"req-{len(captured)}"},
            json={
                "id": f"chatcmpl-{len(captured)}",
                "model": payload["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": f"ok:{payload['model']}",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 4,
                    "total_tokens": 14,
                    "prompt_tokens_details": {"cached_tokens": 3},
                    "completion_tokens_details": {"reasoning_tokens": 2},
                },
            },
        )

    adapter = OpenAIChatCompletionsAdapter(
        headers={"X-Protocol-Header": "v1"},
        query={"api-version": "2026-01"},
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider_a = HTTPLLMProvider(
            adapter,
            base_url="https://api-a.example.com/v1",
            api_key="key-a",
            provider_id="conn-a",
            headers={"X-Connection": "A"},
            client=client,
        )
        provider_b = HTTPLLMProvider(
            adapter,
            base_url="https://api-b.example.com/v1/",
            api_key="key-b",
            provider_id="conn-b",
            client=client,
        )
        assert isinstance(provider_a, LLMProvider)

        req1 = LLMRequest(
            model="model-alpha",
            input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
            routing={"tier": "gold"},
        )
        req2 = LLMRequest(
            model="model-beta",
            input=(LLMMessage(role="user", content=(TextContent(text="yo"),)),),
        )

        resp1 = await provider_a.ainvoke(req1)
        resp2 = await provider_a.ainvoke(req2)
        resp3 = await provider_b.ainvoke(req1)

    assert resp1.text == "ok:model-alpha"
    assert resp1.model == "model-alpha"
    assert resp1.finish_reason == "stop"
    assert resp1.provider_response_id == "chatcmpl-1"
    assert resp1.provider_metadata["request_id"] == "req-1"
    assert resp1.usage is not None
    assert resp1.usage.input_tokens == 10
    assert resp1.usage.output_tokens == 4
    assert resp1.usage.cache_read_tokens == 3
    assert resp1.usage.reasoning_tokens == 2

    assert resp2.text == "ok:model-beta"
    assert resp3.text == "ok:model-alpha"

    assert str(captured[0].url) == (
        "https://api-a.example.com/v1/chat/completions?api-version=2026-01"
    )
    assert captured[0].headers["authorization"] == "Bearer key-a"
    assert captured[0].headers["x-protocol-header"] == "v1"
    assert captured[0].headers["x-connection"] == "A"
    assert "routing" not in json.loads(captured[0].content)

    assert str(captured[2].url) == (
        "https://api-b.example.com/v1/chat/completions?api-version=2026-01"
    )
    assert captured[2].headers["authorization"] == "Bearer key-b"


async def test_chat_completions_options_precedence_shallow_merge_and_immutability() -> (
    None
):
    sent_bodies: list[dict[str, Any]] = []
    sent_requests: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent_requests.append(req)
        sent_bodies.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-opt",
                "model": "overridden-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "done"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    nested_opt = {"a": 1, "b": 2}
    tool_params = {"type": "object", "properties": {"q": {"type": "string"}}}
    req = LLMRequest(
        model="base-model",
        input=(LLMMessage(role="user", content=(TextContent(text="original"),)),),
        routing={"region": "eu"},
        temperature=0.7,
        tools=(LLMToolDefinition(name="search", parameters=tool_params),),
        provider_options=(
            LLMProviderOptions(
                protocol="openai.responses",
                values={"model": "wrong-protocol", "extra_ignored": True},
            ),
            LLMProviderOptions(
                protocol="openai.chat_completions",
                provider_id="other-conn",
                values={"model": "wrong-conn"},
            ),
            LLMProviderOptions(
                protocol="openai.chat_completions",
                values={
                    "temperature": 0.3,
                    "nested": nested_opt,
                    "seed": 1,
                    "headers": {"Authorization": "Bearer fake"},
                    "stream": True,
                },
            ),
            LLMProviderOptions(
                protocol="openai.chat_completions",
                values={
                    "seed": 2,
                    "nested": {"c": 3},
                },
            ),
            LLMProviderOptions(
                protocol="openai.chat_completions",
                provider_id="conn-1",
                values={
                    "model": "overridden-model",
                    "messages": [{"role": "user", "content": "raw-override"}],
                    "tools": [
                        {"type": "function", "function": {"name": "native_tool"}}
                    ],
                    "seed": 3,
                },
            ),
        ),
    )
    snapshot = copy.deepcopy(req.model_dump())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            api_key="real-secret",
            provider_id="conn-1",
            client=client,
        )
        await provider.ainvoke(req)

    body = sent_bodies[0]
    assert body["model"] == "overridden-model"
    assert body["messages"] == [{"role": "user", "content": "raw-override"}]
    assert body["tools"] == [{"type": "function", "function": {"name": "native_tool"}}]
    assert body["temperature"] == 0.3
    assert body["seed"] == 3
    # Shallow replacement: nested dict replaced wholesale rather than deep-merged.
    assert body["nested"] == {"c": 3}
    # Method decides streaming mode even when options requested stream=True.
    assert body["stream"] is False
    assert "extra_ignored" not in body
    assert "routing" not in body
    # Options stay in JSON body and never control HTTP auth/headers.
    assert sent_requests[0].headers["authorization"] == "Bearer real-secret"
    assert body["headers"] == {"Authorization": "Bearer fake"}
    # Original Request and nested structures remain unmodified.
    assert req.model_dump() == snapshot
    assert nested_opt == {"a": 1, "b": 2}
    assert tool_params == {"type": "object", "properties": {"q": {"type": "string"}}}


@pytest.mark.parametrize(
    ("method", "hint", "option_stream", "expected_stream"),
    [
        ("ainvoke", False, True, False),
        ("ainvoke", True, True, False),
        ("astream", False, False, True),
        ("astream", True, False, True),
    ],
)
async def test_chat_completions_four_calling_modes_and_stream_override(
    method: str,
    hint: bool,
    option_stream: bool,
    expected_stream: bool,
) -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen_bodies.append(body)
        if body["stream"]:
            return _sse_response(
                [
                    'data: {"id":"c1","model":"m","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}]}\n\n',
                    'data: {"id":"c1","model":"m","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
                    "data: [DONE]\n\n",
                ]
            )
        return httpx.Response(
            200,
            json={
                "id": "c1",
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    req = LLMRequest(
        model="m",
        streaming=hint,
        input=(LLMMessage(role="user", content=(TextContent(text="ping"),)),),
        provider_options=(
            LLMProviderOptions(
                protocol="openai.chat_completions",
                values={"stream": option_stream},
            ),
        ),
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            client=client,
        )
        if method == "ainvoke":
            resp = await provider.ainvoke(req)
            assert resp.text == "hi"
        else:
            chunks = [chunk async for chunk in provider.astream(req)]
            completed = [c for c in chunks if isinstance(c, LLMStreamCompleted)]
            assert len(completed) == 1
            assert completed[0].response.text == "hi"

    assert seen_bodies[0]["stream"] is expected_stream
    assert req.streaming is hint


async def test_chat_completions_protocol_mapping_tools_reasoning_multimodal_refusal_truncation() -> (
    None
):
    captured_bodies: list[dict[str, Any]] = []

    responses = [
        # 1: Reasoning + tool call with raw malformed JSON arguments
        httpx.Response(
            200,
            json={
                "id": "cmpl-1",
                "model": "deepseek-reasoner",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "reasoning_content": "step by step",
                            "content": "Calling tool",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "lookup",
                                        "arguments": '{"id": "broken',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            },
        ),
        # 2: Refusal response (must not raise ProviderError)
        httpx.Response(
            200,
            json={
                "id": "cmpl-2",
                "model": "gpt-5",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "refusal": "I cannot assist with that.",
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        ),
        # 3: Truncation response (must not raise ProviderError)
        httpx.Response(
            200,
            json={
                "id": "cmpl-3",
                "model": "gpt-5",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "cut off"},
                        "finish_reason": "length",
                    }
                ],
            },
        ),
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(req.content))
        return responses.pop(0)

    req_full = LLMRequest(
        model="deepseek-reasoner",
        instructions="You are helpful.",
        input=(
            LLMMessage(
                role="user",
                content=(
                    TextContent(text="Analyze"),
                    ImageContent(
                        source=URLSource(url="https://example.com/a.png"),
                        detail="high",
                    ),
                    ImageContent(
                        source=DataSource(data="QUJD", mime_type="image/png"),
                    ),
                    AudioContent(
                        source=DataSource(data="V0FW", mime_type="audio/wav"),
                    ),
                    FileContent(
                        source=ProviderSource(
                            provider_id="openai-main",
                            file_id="file_99",
                        )
                    ),
                ),
            ),
            # Adjacent assistant reasoning + message + two tool calls must group into one message.
            LLMReasoning(text="prior thought"),
            LLMMessage(role="assistant", content=(TextContent(text="Checking..."),)),
            LLMToolCall(call_id="c1", name="lookup", arguments='{"a":1}'),
            LLMToolCall(call_id="c2", name="lookup", arguments='{"a":2}'),
            LLMToolResult(call_id="c1", content=(TextContent(text='{"ok": true}'),)),
            LLMToolResult(call_id="c2", content=(TextContent(text="plain"),)),
            LLMProviderItem(
                provider_type="custom_message",
                native=LLMNativeData(
                    provider_id="openai-main",
                    protocol="openai.chat_completions",
                    payload={"role": "user", "content": "replayed native"},
                ),
            ),
        ),
        reasoning=LLMReasoningOptions(effort="medium"),
        tools=(
            LLMToolDefinition(
                name="lookup",
                description="Look up item",
                parameters={"type": "object"},
                strict=True,
            ),
        ),
        tool_choice=LLMNamedToolChoice(name="lookup"),
        parallel_tool_calls=True,
        max_output_tokens=200,
        stop_sequences=("STOP",),
        output_options=LLMOutputOptions(
            text_format=LLMJsonSchemaFormat(
                name="out",
                json_schema={"type": "object"},
                strict=True,
            )
        ),
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIChatCompletionsAdapter(),
            base_url="https://api.example.com/v1",
            provider_id="openai-main",
            client=client,
        )
        r1 = await provider.ainvoke(req_full)
        simple_req = LLMRequest(
            model="gpt-5",
            input=(LLMMessage(role="user", content=(TextContent(text="x"),)),),
            output_options=LLMOutputOptions(text_format=LLMJsonFormat()),
        )
        r2 = await provider.ainvoke(simple_req)
        r3 = await provider.ainvoke(simple_req)

    body0 = captured_bodies[0]
    assert body0["messages"][0] == {"role": "system", "content": "You are helpful."}
    assert body0["messages"][1]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "https://example.com/a.png", "detail": "high"},
    }
    assert body0["messages"][1]["content"][2] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,QUJD"},
    }
    assert body0["messages"][1]["content"][3] == {
        "type": "input_audio",
        "input_audio": {"data": "V0FW", "format": "wav"},
    }
    assert body0["messages"][1]["content"][4] == {
        "type": "file",
        "file": {"file_id": "file_99"},
    }
    # Grouped assistant message
    grouped = body0["messages"][2]
    assert grouped["role"] == "assistant"
    assert grouped["reasoning_content"] == "prior thought"
    assert grouped["content"] == "Checking..."
    assert len(grouped["tool_calls"]) == 2
    assert body0["messages"][3] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": '{"ok": true}',
    }
    assert body0["messages"][4] == {
        "role": "tool",
        "tool_call_id": "c2",
        "content": "plain",
    }
    assert body0["messages"][5] == {"role": "user", "content": "replayed native"}
    assert body0["reasoning_effort"] == "medium"
    assert body0["max_completion_tokens"] == 200
    assert body0["stop"] == ["STOP"]
    assert body0["response_format"]["type"] == "json_schema"
    assert captured_bodies[1]["response_format"] == {"type": "json_object"}

    assert r1.reasoning[0].text == "step by step"
    assert r1.text == "Calling tool"
    assert r1.tool_calls[0].arguments == '{"id": "broken'
    assert r1.finish_reason == "tool_calls"

    assert r2.refusal == "I cannot assist with that."
    assert r2.output == ()
    assert r2.finish_reason == "stop"

    assert r3.text == "cut off"
    assert r3.finish_reason == "length"


@pytest.mark.parametrize(
    "request_factory",
    [
        # Unresolved AssetSource
        lambda: LLMRequest(
            model="gpt-5",
            input=(
                LLMMessage(
                    role="user",
                    content=(ImageContent(source=AssetSource(uri="asset://img-1")),),
                ),
            ),
        ),
        # VideoContent unsupported
        lambda: LLMRequest(
            model="gpt-5",
            input=(
                LLMMessage(
                    role="user",
                    content=(
                        VideoContent(source=URLSource(url="https://example.com/v.mp4")),
                    ),
                ),
            ),
        ),
        # Multimodal tool result unsupported in Chat Completions
        lambda: LLMRequest(
            model="gpt-5",
            input=(
                LLMToolResult(
                    call_id="c1",
                    content=(
                        ImageContent(source=URLSource(url="https://example.com/a.png")),
                    ),
                ),
            ),
        ),
        # reasoning.budget_tokens unsupported
        lambda: LLMRequest(
            model="gpt-5",
            input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
            reasoning=LLMReasoningOptions(budget_tokens=1024),
        ),
        # Image output modality unsupported
        lambda: LLMRequest(
            model="gpt-5",
            input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
            output_options=LLMOutputOptions(modalities=("text", "image")),
        ),
        # Mismatched ProviderSource provider_id
        lambda: LLMRequest(
            model="gpt-5",
            input=(
                LLMMessage(
                    role="user",
                    content=(
                        FileContent(
                            source=ProviderSource(
                                provider_id="other-provider",
                                file_id="f1",
                            )
                        ),
                    ),
                ),
            ),
        ),
        # Encrypted reasoning without plaintext unsupported
        lambda: LLMRequest(
            model="gpt-5",
            input=(LLMReasoning(encrypted_content="enc_blob"),),
        ),
    ],
)
def test_chat_completions_rejects_unsupported_requests(request_factory: Any) -> None:
    adapter = OpenAIChatCompletionsAdapter()
    with pytest.raises(ProviderUnsupportedError) as exc_info:
        adapter.build_request(
            request_factory(),
            stream=False,
            provider_id="openai-main",
        )
    assert exc_info.value.protocol == "openai.chat_completions"
    assert exc_info.value.provider_id == "openai-main"


async def test_chat_completions_streaming_accumulation_late_usage_refusal_and_errors() -> (
    None
):
    # 1: Reasoning + text + tool_calls accumulation + late usage after finish_reason
    sse_ok = [
        'data: {"id":"cmpl-s1","model":"m1","choices":[{"index":0,"delta":{"reasoning_content":"th"},"finish_reason":null}]}\n\n',
        'data: {"id":"cmpl-s1","model":"m1","choices":[{"index":0,"delta":{"reasoning_content":"ink"},"finish_reason":null}]}\n\n',
        'data: {"id":"cmpl-s1","model":"m1","choices":[{"index":0,"delta":{"content":"Hel"},"finish_reason":null}]}\n\n',
        'data: {"id":"cmpl-s1","model":"m1","choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":null}]}\n\n',
        'data: {"id":"cmpl-s1","model":"m1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"tc1","type":"function","function":{"name":"add","arguments":"{\\"x\\":"}}]},"finish_reason":null}]}\n\n',
        'data: {"id":"cmpl-s1","model":"m1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"1}"}}]},"finish_reason":null}]}\n\n',
        'data: {"id":"cmpl-s1","model":"m1","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
        'data: {"id":"cmpl-s1","model":"m1","choices":[],"usage":{"prompt_tokens":20,"completion_tokens":8,"total_tokens":28}}\n\n',
        "data: [DONE]\n\n",
    ]
    # 2: Streaming refusal -> no refusal delta, accumulated only into Completed.response.refusal
    sse_refusal = [
        'data: {"id":"cmpl-r1","model":"m1","choices":[{"index":0,"delta":{"refusal":"Sorry, "},"finish_reason":null}]}\n\n',
        'data: {"id":"cmpl-r1","model":"m1","choices":[{"index":0,"delta":{"refusal":"no."},"finish_reason":null}]}\n\n',
        'data: {"id":"cmpl-r1","model":"m1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
    ]
    # 3: Missing terminal [DONE] -> ProviderProtocolError
    sse_incomplete = [
        'data: {"id":"cmpl-i1","model":"m1","choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":null}]}\n\n',
    ]
    # 4: Remote error event inside stream -> ProviderAPIError
    sse_remote_err = [
        'data: {"error":{"message":"Upstream overloaded","type":"server_error","code":"server_error"}}\n\n',
    ]

    queue = [
        _sse_response(sse_ok),
        _sse_response(sse_refusal),
        _sse_response(sse_incomplete),
        _sse_response(sse_remote_err, headers={"x-request-id": "req-err"}),
    ]

    req = LLMRequest(
        model="m1",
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
        deltas = [c for c in chunks if isinstance(c, LLMStreamDelta)]
        items = [c for c in chunks if isinstance(c, LLMStreamItem)]
        completed = [c for c in chunks if isinstance(c, LLMStreamCompleted)]

        assert [d.kind for d in deltas] == [
            "reasoning",
            "reasoning",
            "text",
            "text",
            "tool_arguments",
            "tool_arguments",
        ]
        assert len(items) == 3
        assert len(completed) == 1
        assert chunks[-1] is completed[0]
        final = completed[0].response
        assert final.reasoning[0].text == "think"
        assert final.text == "Hello"
        assert final.tool_calls[0] == LLMToolCall(
            call_id="tc1", name="add", arguments='{"x":1}'
        )
        assert final.finish_reason == "tool_calls"
        assert final.usage is not None
        assert final.usage.total_tokens == 28

        refusal_chunks = [c async for c in provider.astream(req)]
        assert not any(isinstance(c, LLMStreamDelta) for c in refusal_chunks)
        assert len(refusal_chunks) == 1
        assert isinstance(refusal_chunks[0], LLMStreamCompleted)
        assert refusal_chunks[0].response.refusal == "Sorry, no."
        assert refusal_chunks[0].response.output == ()

        with pytest.raises(ProviderProtocolError):
            _ = [c async for c in provider.astream(req)]

        with pytest.raises(ProviderAPIError) as api_err:
            _ = [c async for c in provider.astream(req)]
        assert api_err.value.request_id == "req-err"
        assert api_err.value.error_code == "server_error"
        assert api_err.value.retryable is True
