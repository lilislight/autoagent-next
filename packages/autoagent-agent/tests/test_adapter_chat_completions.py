"""Unit tests for the standard OpenAI ChatCompletionsAdapter."""

import asyncio
import copy
import json
from typing import Any

import httpx
import pytest

from autoagent.agent.models import (
    AudioContent,
    ImageContent,
    LLMMessage,
    LLMReasoning,
    LLMRequest,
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
from autoagent.agent.providers import (
    HTTPLLMProvider,
    ProviderAPIError,
    ProviderProtocolError,
)
from autoagent.agent.providers.adapters import ChatCompletionsAdapter


def _sse_bytes(events: list[dict[str, Any] | str]) -> bytes:
    lines: list[str] = []
    for item in events:
        data = item if isinstance(item, str) else json.dumps(item)
        lines.append(f"data: {data}\n\n")
    return "".join(lines).encode("utf-8")


async def test_standard_non_streaming_request_and_response() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if len(captured) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "model": "gpt-4.1-mini-2025-04-14",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "It is a cat."},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 120,
                        "completion_tokens": 15,
                        "total_tokens": 135,
                        "prompt_tokens_details": {"cached_tokens": 40},
                        "completion_tokens_details": {"reasoning_tokens": 5},
                    },
                },
            )
        # Second response omits `model` and partial usage details.
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Done."},
                        "finish_reason": "length",
                    }
                ],
                "usage": {"prompt_tokens": 10},
            },
        )

    adapter = ChatCompletionsAdapter()
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        headers={"Authorization": "Bearer test-key"},
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(adapter, client=client)

        req1 = LLMRequest(
            model="gpt-4.1-mini",
            instructions="Answer concisely.",
            input=[
                LLMMessage(
                    role="developer", content=[TextContent(text="Be accurate.")]
                ),
                LLMMessage(
                    role="user",
                    content=[
                        TextContent(text="What is this?"),
                        ImageContent(data="aW1nZGF0YQ==", mime_type="image/png"),
                    ],
                ),
            ],
            temperature=0.3,
            top_p=0.9,
            max_output_tokens=200,
        )
        r1 = await provider.ainvoke(req1)

        req2 = LLMRequest(
            model="gpt-4.1-mini",
            input=[LLMMessage(role="user", content=[TextContent(text="Short")])],
            provider_options={"model": "gpt-4.1-override"},
        )
        r2 = await provider.ainvoke(req2)

    assert captured[0].method == "POST"
    assert str(captured[0].url) == "https://api.openai.com/v1/chat/completions"
    body0 = json.loads(captured[0].content)
    assert body0 == {
        "model": "gpt-4.1-mini",
        "messages": [
            {"role": "system", "content": "Answer concisely."},
            {"role": "developer", "content": "Be accurate."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is this?"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,aW1nZGF0YQ=="},
                    },
                ],
            },
        ],
        "temperature": 0.3,
        "top_p": 0.9,
        "max_completion_tokens": 200,
        "stream": False,
    }
    assert "tools" not in body0
    assert "response_format" not in body0

    assert r1.model == "gpt-4.1-mini-2025-04-14"
    assert r1.text == "It is a cat."
    assert r1.finish_reason == "stop"
    assert r1.usage == LLMUsage(
        input_tokens=120,
        output_tokens=15,
        total_tokens=135,
        reasoning_tokens=5,
        cache_read_tokens=40,
        cache_write_tokens=None,
    )
    assert r1.native is not None and r1.native["id"] == "chatcmpl-1"

    assert r2.model == "gpt-4.1-override"
    assert r2.finish_reason == "length"
    assert r2.usage == LLMUsage(input_tokens=10)


def test_provider_options_override_and_verbatim_schema() -> None:
    adapter = ChatCompletionsAdapter(path="custom/chat")
    tool_schema = {
        "type": "object",
        "properties": {"q": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["q"],
    }
    output_schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
    }
    orig_tool_schema = copy.deepcopy(tool_schema)
    orig_output_schema = copy.deepcopy(output_schema)

    req = LLMRequest(
        model="gpt-4.1",
        input=[LLMMessage(role="user", content=[TextContent(text="hi")])],
        tools=[
            LLMToolDefinition(
                name="search",
                description="Search docs",
                parameters=tool_schema,
            )
        ],
        output_schema=output_schema,
        provider_options={"tool_choice": "auto", "stop": ["DONE"], "stream": True},
    )
    spec_sync = adapter.build_request(req, stream=False)
    assert spec_sync.path == "custom/chat"
    assert spec_sync.body["stream"] is False  # method wins over provider_options
    assert spec_sync.body["tool_choice"] == "auto"
    assert spec_sync.body["stop"] == ["DONE"]
    assert spec_sync.body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "search",
                "description": "Search docs",
                "parameters": orig_tool_schema,
            },
        }
    ]
    assert spec_sync.body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "response", "schema": orig_output_schema},
    }
    assert tool_schema == orig_tool_schema
    assert output_schema == orig_output_schema

    # Overriding messages/tools/response_format/stream_options skips unified encoding.
    override_req = LLMRequest(
        model="gpt-4.1",
        input=[LLMReasoning(text="would fail if messages were encoded")],
        tools=[LLMToolDefinition(name="ignored", parameters={"type": "object"})],
        output_schema={"type": "object"},
        provider_options={
            "messages": [{"role": "user", "content": "raw native"}],
            "tools": [{"type": "function", "function": {"name": "raw_tool"}}],
            "response_format": {"type": "json_object"},
            "stream_options": {"include_usage": False},
            "stream": False,
        },
    )
    spec_stream = adapter.build_request(override_req, stream=True)
    assert spec_stream.body["stream"] is True
    assert spec_stream.body["messages"] == [{"role": "user", "content": "raw native"}]
    assert spec_stream.body["tools"] == [
        {"type": "function", "function": {"name": "raw_tool"}}
    ]
    assert spec_stream.body["response_format"] == {"type": "json_object"}
    assert spec_stream.body["stream_options"] == {"include_usage": False}
    assert spec_stream.headers == {"Accept": "text/event-stream"}


async def test_multi_turn_multi_tool_calls_and_assistant_boundaries() -> None:
    captured_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content))
        if len(captured_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-tc-1",
                    "model": "gpt-4.1",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "Checking both cities.",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_weather",
                                            "arguments": '{"city":"Tokyo"}',
                                        },
                                    },
                                    {
                                        "id": "call_2",
                                        "type": "function",
                                        "function": {
                                            "name": "get_weather",
                                            "arguments": '{"city": "broken-raw',
                                        },
                                    },
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "cmpl-tc-2",
                "model": "gpt-4.1",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Tokyo is 22C."},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    adapter = ChatCompletionsAdapter()
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(adapter, client=client)

        turn1 = LLMRequest(
            model="gpt-4.1",
            input=[LLMMessage(role="user", content=[TextContent(text="Weather?")])],
        )
        r1 = await provider.ainvoke(turn1)
        assert r1.text == "Checking both cities."
        assert r1.tool_calls == [
            LLMToolCall(
                call_id="call_1", name="get_weather", arguments='{"city":"Tokyo"}'
            ),
            LLMToolCall(
                call_id="call_2", name="get_weather", arguments='{"city": "broken-raw'
            ),
        ]

        turn2 = LLMRequest(
            model="gpt-4.1",
            input=[
                *turn1.input,
                *r1.output,
                LLMToolResult(
                    call_id="call_1",
                    name="get_weather",
                    content=[TextContent(text="22C")],
                ),
                LLMToolResult(
                    call_id="call_2",
                    name="get_weather",
                    content=[TextContent(text="invalid args")],
                    is_error=True,
                ),
            ],
        )
        r2 = await provider.ainvoke(turn2)
        assert r2.text == "Tokyo is 22C."

    assert captured_bodies[1]["messages"] == [
        {"role": "user", "content": "Weather?"},
        {
            "role": "assistant",
            "content": "Checking both cities.",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "arguments": '{"city":"Tokyo"}',
                    },
                },
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "arguments": '{"city": "broken-raw',
                    },
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "22C"},
        {"role": "tool", "tool_call_id": "call_2", "content": "invalid args"},
    ]

    # Tool-call-only group uses content=None; consecutive assistant messages stay separate.
    boundary_spec = adapter.build_request(
        LLMRequest(
            model="gpt-4.1",
            input=[
                LLMToolCall(call_id="c1", name="a", arguments="{}"),
                LLMToolCall(call_id="c2", name="b", arguments="{}"),
                LLMToolResult(call_id="c1", content=[TextContent(text="1")]),
                LLMToolResult(call_id="c2", content=[TextContent(text="2")]),
                LLMMessage(role="assistant", content=[TextContent(text="first")]),
                LLMMessage(role="assistant", content=[TextContent(text="second")]),
            ],
        ),
        stream=False,
    )
    assert boundary_spec.body["messages"] == [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "a", "arguments": "{}"},
                },
                {
                    "id": "c2",
                    "type": "function",
                    "function": {"name": "b", "arguments": "{}"},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "1"},
        {"role": "tool", "tool_call_id": "c2", "content": "2"},
        {"role": "assistant", "content": "first"},
        {"role": "assistant", "content": "second"},
    ]


async def test_streaming_interleaved_tool_calls_trailing_usage_and_sync_parity() -> (
    None
):
    usage_obj = {
        "prompt_tokens": 50,
        "completion_tokens": 25,
        "total_tokens": 75,
        "prompt_tokens_details": {"cached_tokens": 10},
        "completion_tokens_details": {"reasoning_tokens": 4},
    }
    sse_events: list[dict[str, Any] | str] = [
        {
            "id": "cmpl-s1",
            "model": "gpt-4.1",
            "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": "Let me "}}
            ],
        },
        {
            "id": "cmpl-s1",
            "model": "gpt-4.1",
            "choices": [{"index": 0, "delta": {"content": "check."}}],
        },
        {
            "id": "cmpl-s1",
            "model": "gpt-4.1",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_a",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": '{"id":'},
                            }
                        ]
                    },
                }
            ],
        },
        {
            "id": "cmpl-s1",
            "model": "gpt-4.1",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 1,
                                "id": "call_b",
                                "type": "function",
                                "function": {
                                    "name": "weather",
                                    "arguments": '{"city":',
                                },
                            }
                        ]
                    },
                }
            ],
        },
        {
            "id": "cmpl-s1",
            "model": "gpt-4.1",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "function": {"arguments": '"42"}'}},
                            {"index": 1, "function": {"arguments": '"NYC"}'}},
                        ]
                    },
                }
            ],
        },
        {
            "id": "cmpl-s1",
            "model": "gpt-4.1",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        },
        # Trailing usage-only chunk after finish_reason
        {"id": "cmpl-s1", "model": "gpt-4.1", "choices": [], "usage": usage_obj},
        "[DONE]",
    ]
    sync_payload = {
        "id": "cmpl-s1",
        "model": "gpt-4.1",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Let me check.",
                    "tool_calls": [
                        {
                            "id": "call_a",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": '{"id":"42"}'},
                        },
                        {
                            "id": "call_b",
                            "type": "function",
                            "function": {
                                "name": "weather",
                                "arguments": '{"city":"NYC"}',
                            },
                        },
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": usage_obj,
    }
    refusal_sse = _sse_bytes(
        [
            {
                "id": "cmpl-ref",
                "model": "gpt-4.1",
                "choices": [{"index": 0, "delta": {"refusal": "Cannot "}}],
            },
            {
                "id": "cmpl-ref",
                "model": "gpt-4.1",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"refusal": "comply."},
                        "finish_reason": "stop",
                    }
                ],
            },
            "[DONE]",
        ]
    )

    seen_bodies: list[dict[str, Any]] = []
    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        seen_bodies.append(json.loads(request.content))
        call_idx += 1
        if call_idx == 1:
            return httpx.Response(200, content=_sse_bytes(sse_events))
        if call_idx == 2:
            return httpx.Response(200, json=sync_payload)
        return httpx.Response(200, content=refusal_sse)

    adapter = ChatCompletionsAdapter()
    req = LLMRequest(
        model="gpt-4.1",
        input=[LLMMessage(role="user", content=[TextContent(text="go")])],
    )
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(adapter, client=client)
        chunks = [c async for c in provider.astream(req)]
        sync_resp = await provider.ainvoke(req)
        refusal_chunks = [c async for c in provider.astream(req)]

    assert seen_bodies[0]["stream"] is True
    assert seen_bodies[0]["stream_options"] == {"include_usage": True}

    deltas = [c for c in chunks if isinstance(c, LLMStreamDelta)]
    items = [c for c in chunks if isinstance(c, LLMStreamItem)]
    completed = [c for c in chunks if isinstance(c, LLMStreamCompleted)]

    assert [(d.item_key, d.kind, d.delta) for d in deltas] == [
        ("message", "text", "Let me "),
        ("message", "text", "check."),
        ("tool_call_0", "tool_arguments", '{"id":'),
        ("tool_call_1", "tool_arguments", '{"city":'),
        ("tool_call_0", "tool_arguments", '"42"}'),
        ("tool_call_1", "tool_arguments", '"NYC"}'),
    ]
    assert [it.item_key for it in items] == ["message", "tool_call_0", "tool_call_1"]
    assert len(completed) == 1
    assert completed[0].response == sync_resp

    # Refusal streams as visible text and preserves native["refusal"] without failing.
    ref_completed = [c for c in refusal_chunks if isinstance(c, LLMStreamCompleted)]
    assert len(ref_completed) == 1
    assert ref_completed[0].response.text == "Cannot comply."
    assert ref_completed[0].response.native == {
        "id": "cmpl-ref",
        "refusal": "Cannot comply.",
    }


async def test_external_errors_and_unsupported_boundaries() -> None:
    adapter = ChatCompletionsAdapter()
    base_req = LLMRequest(
        model="gpt-4.1",
        input=[LLMMessage(role="user", content=[TextContent(text="hi")])],
    )

    # Unsupported request inputs raise ProviderProtocolError explicitly.
    unsupported_inputs = [
        LLMRequest(model="gpt-4.1", input=[LLMReasoning(text="thought")]),
        LLMRequest(
            model="gpt-4.1",
            input=[
                LLMMessage(
                    role="user",
                    content=[AudioContent(data="AA==", mime_type="audio/wav")],
                )
            ],
        ),
        LLMRequest(
            model="gpt-4.1",
            input=[
                LLMMessage(
                    role="user",
                    content=[VideoContent(data="AA==", mime_type="video/mp4")],
                )
            ],
        ),
        LLMRequest(
            model="gpt-4.1",
            input=[
                LLMMessage(
                    role="assistant",
                    content=[ImageContent(data="AA==", mime_type="image/png")],
                )
            ],
        ),
    ]
    for bad_req in unsupported_inputs:
        with pytest.raises(ProviderProtocolError):
            adapter.build_request(bad_req, stream=False)

    # Multi-choice and non-function tool calls rejected on non-streaming parse.
    with pytest.raises(ProviderProtocolError, match="multiple choices"):
        adapter.parse_response(
            {
                "choices": [
                    {"message": {"role": "assistant", "content": "a"}},
                    {"message": {"role": "assistant", "content": "b"}},
                ]
            },
            request=base_req,
        )
    with pytest.raises(ProviderProtocolError, match="function tool calls"):
        adapter.parse_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {"id": "c1", "type": "custom", "custom": {}}
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
            request=base_req,
        )

    # Streaming protocol & remote error cases via MockTransport.
    stream_cases: list[tuple[bytes, type[Exception]]] = [
        (b"data: {not-json}\n\n", ProviderProtocolError),
        (
            _sse_bytes(
                [
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "hi"},
                                "finish_reason": "stop",
                            }
                        ]
                    }
                ]
            ),
            ProviderProtocolError,  # missing [DONE]
        ),
        (
            _sse_bytes(
                [{"choices": [{"index": 0, "delta": {"content": "hi"}}]}, "[DONE]"]
            ),
            ProviderProtocolError,  # missing finish_reason
        ),
        (
            _sse_bytes(
                [
                    {
                        "choices": [
                            {"index": 0, "delta": {"content": "a"}},
                            {"index": 1, "delta": {"content": "b"}},
                        ]
                    },
                    "[DONE]",
                ]
            ),
            ProviderProtocolError,  # multi-choice stream
        ),
        (
            _sse_bytes([{"error": {"message": "secret-internal-detail"}}]),
            ProviderAPIError,
        ),
    ]
    queue = iter(stream_cases)

    def handler(request: httpx.Request) -> httpx.Response:
        raw, _ = next(queue)
        return httpx.Response(200, content=raw)

    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(adapter, client=client)
        for _, expected_exc in stream_cases:
            with pytest.raises(expected_exc) as exc_info:
                _ = [c async for c in provider.astream(base_req)]
            assert "secret-internal-detail" not in str(exc_info.value)


async def test_streaming_separate_choice_indices_rejected() -> None:
    """Multi-choice streams delivering different choice indices in separate chunks are rejected."""
    cases = [
        _sse_bytes(
            [
                {"choices": [{"index": 0, "delta": {"content": "from-0"}}]},
                {
                    "choices": [
                        {
                            "index": 1,
                            "delta": {"content": "from-1"},
                            "finish_reason": "stop",
                        }
                    ]
                },
                "[DONE]",
            ]
        ),
        _sse_bytes(
            [
                {
                    "choices": [
                        {
                            "index": 1,
                            "delta": {"content": "from-1-first"},
                            "finish_reason": "stop",
                        }
                    ]
                },
                "[DONE]",
            ]
        ),
    ]
    queue = iter(cases)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=next(queue))

    req = LLMRequest(
        model="gpt-4.1",
        input=[LLMMessage(role="user", content=[TextContent(text="hi")])],
    )
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=client)
        for _ in cases:
            with pytest.raises(ProviderProtocolError, match="multiple choices"):
                _ = [c async for c in provider.astream(req)]


async def test_concurrent_requests_share_adapter_without_state_crosstalk() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        tag = body["messages"][0]["content"]
        if body["stream"]:
            return httpx.Response(
                200,
                content=_sse_bytes(
                    [
                        {
                            "id": f"id-{tag}",
                            "model": body["model"],
                            "choices": [{"index": 0, "delta": {"content": f"{tag}-1"}}],
                        },
                        {
                            "id": f"id-{tag}",
                            "model": body["model"],
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": "-2"},
                                    "finish_reason": "stop",
                                }
                            ],
                        },
                        "[DONE]",
                    ]
                ),
            )
        return httpx.Response(
            200,
            json={
                "id": f"id-{tag}",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": f"sync-{tag}"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    adapter = ChatCompletionsAdapter()
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(adapter, client=client)

        async def run_stream(tag: str) -> str:
            req = LLMRequest(
                model="gpt-4.1",
                input=[LLMMessage(role="user", content=[TextContent(text=tag)])],
            )
            final = ""
            async for chunk in provider.astream(req):
                if isinstance(chunk, LLMStreamCompleted):
                    final = chunk.response.text
            return final

        async def run_sync(tag: str) -> str:
            req = LLMRequest(
                model="gpt-4.1",
                input=[LLMMessage(role="user", content=[TextContent(text=tag)])],
            )
            return (await provider.ainvoke(req)).text

        results = await asyncio.gather(
            run_sync("a"),
            run_sync("b"),
            run_stream("c"),
            run_stream("d"),
        )
    assert results == ["sync-a", "sync-b", "c-1-2", "d-1-2"]


def test_multimodal_tool_results_degrade_to_text_error_without_mutation() -> None:
    adapter = ChatCompletionsAdapter()
    img_b64 = "iVBORw0KGgoAAAANSUhEUg=="
    mixed_res = LLMToolResult(
        call_id="call_img_1",
        name="read_file",
        content=[
            TextContent(text="File: screenshot.png (image/png, 16 bytes)"),
            ImageContent(data=img_b64, mime_type="image/png"),
        ],
        is_error=False,
    )
    pure_img_res = LLMToolResult(
        call_id="call_img_2",
        name="snapshot",
        content=[ImageContent(data=img_b64, mime_type="image/png")],
        is_error=False,
    )
    multi_media_res = LLMToolResult(
        call_id="call_av",
        name="capture",
        content=[
            TextContent(text="Clip: "),
            AudioContent(data="AA==", mime_type="audio/wav"),
            TextContent(text="ready"),
            VideoContent(data="BB==", mime_type="video/mp4"),
        ],
        is_error=False,
    )
    plain_empty = LLMToolResult(call_id="call_empty", name="noop", content=[])

    orig_mixed = copy.deepcopy(mixed_res)
    orig_pure = copy.deepcopy(pure_img_res)
    orig_multi = copy.deepcopy(multi_media_res)

    spec = adapter.build_request(
        LLMRequest(
            model="gpt-4.1",
            input=[
                LLMToolCall(call_id="call_img_1", name="read_file", arguments="{}"),
                LLMToolCall(call_id="call_img_2", name="snapshot", arguments="{}"),
                LLMToolCall(call_id="call_av", name="capture", arguments="{}"),
                LLMToolCall(call_id="call_empty", name="noop", arguments="{}"),
                mixed_res,
                pure_img_res,
                multi_media_res,
                plain_empty,
            ],
        ),
        stream=False,
    )

    msgs = spec.body["messages"]
    assert isinstance(msgs, list)
    # No synthetic user messages injected; 1 assistant message + 4 role="tool" messages.
    assert [m["role"] for m in msgs] == ["assistant", "tool", "tool", "tool", "tool"]

    assert msgs[1] == {
        "role": "tool",
        "tool_call_id": "call_img_1",
        "content": (
            "File: screenshot.png (image/png, 16 bytes)\n"
            "[Error: Image tool results are not supported by the Chat Completions protocol. "
            "The image could not be delivered to the model.]"
        ),
    }
    assert img_b64 not in msgs[1]["content"]

    assert msgs[2] == {
        "role": "tool",
        "tool_call_id": "call_img_2",
        "content": (
            "[Error: Image tool results are not supported by the Chat Completions protocol. "
            "The image could not be delivered to the model.]"
        ),
    }
    assert img_b64 not in msgs[2]["content"]

    assert msgs[3] == {
        "role": "tool",
        "tool_call_id": "call_av",
        "content": (
            "Clip: ready\n"
            "[Error: Non-text tool results (audio, video) are not supported by the Chat Completions protocol. "
            "The audio, video content could not be delivered to the model.]"
        ),
    }
    assert msgs[4] == {"role": "tool", "tool_call_id": "call_empty", "content": ""}

    # Original DTOs and is_error flags remain untouched.
    assert mixed_res == orig_mixed and mixed_res.is_error is False
    assert pure_img_res == orig_pure and pure_img_res.is_error is False
    assert multi_media_res == orig_multi and multi_media_res.is_error is False
