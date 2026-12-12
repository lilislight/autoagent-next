"""Unit tests for the standard OpenAI ResponsesAdapter."""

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
from autoagent.agent.providers.adapters import ResponsesAdapter


def _sse(events: list[tuple[str | None, dict[str, Any]]]) -> bytes:
    chunks: list[str] = []
    for event_name, payload in events:
        if event_name is not None:
            chunks.append(f"event: {event_name}\n")
        chunks.append(f"data: {json.dumps(payload)}\n\n")
    return "".join(chunks).encode("utf-8")


async def test_standard_request_response_image_tools_schema_and_provider_options() -> (
    None
):
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if len(captured) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "resp_1",
                    "object": "response",
                    "status": "completed",
                    "model": "gpt-4.1-mini-2025-04-14",
                    "output": [
                        {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [
                                {"type": "output_text", "text": "A blue cube."}
                            ],
                        }
                    ],
                    "usage": {
                        "input_tokens": 80,
                        "output_tokens": 12,
                        "total_tokens": 92,
                        "input_tokens_details": {"cached_tokens": 30},
                        "output_tokens_details": {"reasoning_tokens": 4},
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Fallback ok"}],
                    }
                ],
                "usage": {"input_tokens": 5},
            },
        )

    tool_schema = {
        "type": "object",
        "properties": {"q": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["q"],
    }
    output_schema = {
        "type": "object",
        "properties": {"label": {"type": "string"}},
        "required": ["label"],
    }
    orig_tool_schema = copy.deepcopy(tool_schema)
    orig_output_schema = copy.deepcopy(output_schema)

    adapter = ResponsesAdapter()
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        headers={"Authorization": "Bearer test-key"},
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(adapter, client=client)

        req1 = LLMRequest(
            model="gpt-4.1-mini",
            instructions="Be concise.",
            input=[
                LLMMessage(
                    role="developer", content=[TextContent(text="Stay factual.")]
                ),
                LLMMessage(
                    role="user",
                    content=[
                        TextContent(text="Describe:"),
                        ImageContent(data="aW1nZGF0YQ==", mime_type="image/png"),
                    ],
                ),
                LLMMessage(role="assistant", content=[TextContent(text="Sure.")]),
            ],
            tools=[
                LLMToolDefinition(
                    name="search",
                    description="Search index",
                    parameters=tool_schema,
                )
            ],
            temperature=0.2,
            top_p=0.95,
            max_output_tokens=256,
            output_schema=output_schema,
            provider_options={
                "store": False,
                "include": ["reasoning.encrypted_content"],
                "stream": True,
            },
        )
        r1 = await provider.ainvoke(req1)

        req2 = LLMRequest(
            model="gpt-4.1-mini",
            input=[LLMMessage(role="user", content=[TextContent(text="Ping")])],
            provider_options={"model": "gpt-4.1-override"},
        )
        r2 = await provider.ainvoke(req2)

    assert captured[0].method == "POST"
    assert str(captured[0].url) == "https://api.openai.com/v1/responses"
    body0 = json.loads(captured[0].content)
    assert body0 == {
        "model": "gpt-4.1-mini",
        "instructions": "Be concise.",
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "Stay factual."}],
            },
            {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Describe:"},
                    {
                        "type": "input_image",
                        "image_url": "data:image/png;base64,aW1nZGF0YQ==",
                        "detail": "auto",
                    },
                ],
            },
            {"type": "message", "role": "assistant", "content": "Sure."},
        ],
        "tools": [
            {
                "type": "function",
                "name": "search",
                "description": "Search index",
                "parameters": orig_tool_schema,
                "strict": False,
            }
        ],
        "temperature": 0.2,
        "top_p": 0.95,
        "max_output_tokens": 256,
        "text": {
            "format": {
                "type": "json_schema",
                "name": "response",
                "schema": orig_output_schema,
            }
        },
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "stream": False,  # method overrides provider_options["stream"]
    }
    assert tool_schema == orig_tool_schema
    assert output_schema == orig_output_schema

    assert r1.model == "gpt-4.1-mini-2025-04-14"
    assert r1.text == "A blue cube."
    assert r1.finish_reason == "stop"
    assert r1.usage == LLMUsage(
        input_tokens=80,
        output_tokens=12,
        total_tokens=92,
        reasoning_tokens=4,
        cache_read_tokens=30,
        cache_write_tokens=None,
    )
    assert r1.native is not None and r1.native["id"] == "resp_1"
    assert r2.model == "gpt-4.1-override"
    assert r2.usage == LLMUsage(input_tokens=5)

    # Native input/tools/text overrides bypass unified encoding cleanly.
    custom_adapter = ResponsesAdapter(path="custom/responses")
    override_spec = custom_adapter.build_request(
        LLMRequest(
            model="gpt-5",
            input=[LLMReasoning(text="no native would fail if encoded")],
            tools=[LLMToolDefinition(name="ignored", parameters={"type": "object"})],
            output_schema={"type": "object"},
            provider_options={
                "input": "raw string input",
                "tools": [{"type": "web_search_preview"}],
                "text": {"format": {"type": "text"}},
                "stream": False,
            },
        ),
        stream=True,
    )
    assert override_spec.path == "custom/responses"
    assert override_spec.body["input"] == "raw string input"
    assert override_spec.body["tools"] == [{"type": "web_search_preview"}]
    assert override_spec.body["text"] == {"format": {"type": "text"}}
    assert override_spec.body["stream"] is True
    assert override_spec.headers == {"Accept": "text/event-stream"}


async def test_ordered_items_native_replay_and_encrypted_reasoning_round_trip() -> None:
    raw_reasoning = {
        "id": "rs_001",
        "type": "reasoning",
        "summary": [],
        "encrypted_content": "gAAAA_encrypted_reasoning_blob",
    }
    captured_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content))
        if len(captured_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "resp_t1",
                    "status": "completed",
                    "model": "gpt-5",
                    "output": [
                        raw_reasoning,
                        {
                            "id": "msg_001",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "phase": "commentary",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Calling tools.",
                                    "annotations": [],
                                },
                                {
                                    "type": "output_text",
                                    "text": " See docs.",
                                    "annotations": [
                                        {
                                            "type": "url_citation",
                                            "url": "https://example.com",
                                            "title": "Docs",
                                            "start_index": 5,
                                            "end_index": 9,
                                        }
                                    ],
                                },
                                {"type": "refusal", "refusal": "Partial caveat."},
                            ],
                        },
                        {
                            "id": "fc_001",
                            "type": "function_call",
                            "status": "completed",
                            "call_id": "call_1",
                            "name": "lookup",
                            "arguments": '{"id":"1"}',
                        },
                        {
                            "id": "fc_002",
                            "type": "function_call",
                            "status": "completed",
                            "call_id": "call_2",
                            "name": "lookup",
                            "arguments": '{"id": "unparsed-raw',
                        },
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "resp_t2",
                "status": "completed",
                "model": "gpt-5",
                "output": [
                    {
                        "id": "msg_002",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "All done."}],
                    }
                ],
            },
        )

    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(ResponsesAdapter(), client=client)

        t1 = LLMRequest(
            model="gpt-5",
            input=[LLMMessage(role="user", content=[TextContent(text="Run tools")])],
            provider_options={
                "store": False,
                "include": ["reasoning.encrypted_content"],
            },
        )
        r1 = await provider.ainvoke(t1)

        assert r1.finish_reason == "tool_calls"
        assert [type(item) for item in r1.output] == [
            LLMReasoning,
            LLMMessage,
            LLMToolCall,
            LLMToolCall,
        ]
        assert r1.reasoning[0].text is None
        assert r1.reasoning[0].native == {
            "protocol": "openai.responses",
            "data": raw_reasoning,
        }
        assert r1.text == "Calling tools. See docs.Partial caveat."
        assert isinstance(r1.output[1], LLMMessage)
        assert r1.output[1].content[0].native is None
        assert r1.output[1].content[1].native == {
            "protocol": "openai.responses",
            "annotations": [
                {
                    "type": "url_citation",
                    "url": "https://example.com",
                    "title": "Docs",
                    "start_index": 5,
                    "end_index": 9,
                }
            ],
        }
        assert r1.tool_calls[0].call_id == "call_1"
        assert r1.tool_calls[0].native == {
            "protocol": "openai.responses",
            "id": "fc_001",
            "status": "completed",
        }
        assert r1.tool_calls[1].arguments == '{"id": "unparsed-raw'

        # Replay exact ordered output + tool results into Turn 2.
        t2 = LLMRequest(
            model="gpt-5",
            input=[
                *t1.input,
                *r1.output,
                LLMToolResult(
                    call_id="call_1",
                    name="lookup",
                    content=[TextContent(text="row-1")],
                ),
                LLMToolResult(
                    call_id="call_2",
                    name="lookup",
                    content=[TextContent(text="bad args")],
                    is_error=True,
                ),
            ],
            provider_options={
                "store": False,
                "include": ["reasoning.encrypted_content"],
            },
        )
        r2 = await provider.ainvoke(t2)
        assert r2.text == "All done."

    assert captured_bodies[1]["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Run tools"}],
        },
        raw_reasoning,
        {
            "type": "message",
            "role": "assistant",
            "id": "msg_001",
            "status": "completed",
            "phase": "commentary",
            "content": [
                {"type": "output_text", "text": "Calling tools.", "annotations": []},
                {
                    "type": "output_text",
                    "text": " See docs.",
                    "annotations": [
                        {
                            "type": "url_citation",
                            "url": "https://example.com",
                            "title": "Docs",
                            "start_index": 5,
                            "end_index": 9,
                        }
                    ],
                },
                {"type": "refusal", "refusal": "Partial caveat."},
            ],
        },
        {
            "type": "function_call",
            "id": "fc_001",
            "status": "completed",
            "call_id": "call_1",
            "name": "lookup",
            "arguments": '{"id":"1"}',
        },
        {
            "type": "function_call",
            "id": "fc_002",
            "status": "completed",
            "call_id": "call_2",
            "name": "lookup",
            "arguments": '{"id": "unparsed-raw',
        },
        {"type": "function_call_output", "call_id": "call_1", "output": "row-1"},
        {"type": "function_call_output", "call_id": "call_2", "output": "bad args"},
    ]


async def test_streaming_deltas_item_done_backfill_and_authoritative_completed() -> (
    None
):
    final_reasoning = {
        "id": "rs_1",
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": "Step 1"}],
        "encrypted_content": "gAAAA_final_encrypted",
    }
    final_msg = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [
            {"type": "output_text", "text": "Checking."},
            {"type": "refusal", "refusal": "Note."},
        ],
    }
    final_fc = {
        "id": "fc_1",
        "type": "function_call",
        "status": "completed",
        "call_id": "call_a",
        "name": "get_weather",
        "arguments": '{"city":"Tokyo"}',
    }
    final_payload = {
        "id": "resp_stream_1",
        "status": "completed",
        "model": "gpt-5",
        "output": [final_reasoning, final_msg, final_fc],
        "usage": {
            "input_tokens": 40,
            "output_tokens": 20,
            "total_tokens": 60,
            "input_tokens_details": {"cached_tokens": 10},
            "output_tokens_details": {"reasoning_tokens": 8},
        },
    }

    # No [DONE] sentinel; fc_1 intentionally omits output_item.done to verify backfill.
    sse_payload = _sse(
        [
            (
                "response.created",
                {
                    "type": "response.created",
                    "response": {"id": "resp_stream_1", "status": "in_progress"},
                },
            ),
            (
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {"id": "rs_1", "type": "reasoning", "summary": []},
                },
            ),
            (
                "response.reasoning_summary_text.delta",
                {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs_1",
                    "summary_index": 0,
                    "delta": "Step ",
                },
            ),
            (
                "response.reasoning_summary_text.delta",
                {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": "rs_1",
                    "summary_index": 0,
                    "delta": "1",
                },
            ),
            # Partial reasoning item on output_item.done (no encrypted_content yet); final response is authoritative.
            (
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "rs_1",
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "Step 1"}],
                    },
                },
            ),
            (
                "response.output_text.delta",
                {
                    "type": "response.output_text.delta",
                    "item_id": "msg_1",
                    "content_index": 0,
                    "delta": "Checking.",
                },
            ),
            (
                "response.refusal.delta",
                {
                    "type": "response.refusal.delta",
                    "item_id": "msg_1",
                    "content_index": 1,
                    "delta": "Note.",
                },
            ),
            (
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": final_msg,
                },
            ),
            (
                "response.function_call_arguments.delta",
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "fc_1",
                    "delta": '{"city":',
                },
            ),
            (
                "response.function_call_arguments.delta",
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "fc_1",
                    "delta": '"Tokyo"}',
                },
            ),
            (
                "response.completed",
                {"type": "response.completed", "response": final_payload},
            ),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_payload)

    adapter = ResponsesAdapter()
    req = LLMRequest(
        model="gpt-5",
        input=[LLMMessage(role="user", content=[TextContent(text="Weather?")])],
    )
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(adapter, client=client)
        chunks = [c async for c in provider.astream(req)]

    deltas = [c for c in chunks if isinstance(c, LLMStreamDelta)]
    items = [c for c in chunks if isinstance(c, LLMStreamItem)]
    completed = [c for c in chunks if isinstance(c, LLMStreamCompleted)]

    assert [(d.item_key, d.kind, d.delta, d.content_index) for d in deltas] == [
        ("rs_1", "reasoning", "Step ", 0),
        ("rs_1", "reasoning", "1", 0),
        ("msg_1", "text", "Checking.", 0),
        ("msg_1", "text", "Note.", 1),
        ("fc_1", "tool_arguments", '{"city":', None),
        ("fc_1", "tool_arguments", '"Tokyo"}', None),
    ]
    # rs_1 and msg_1 emitted via output_item.done, fc_1 backfilled once from response.completed.
    assert [it.item_key for it in items] == ["rs_1", "msg_1", "fc_1"]
    assert len(completed) == 1
    assert completed[0].response == adapter.parse_response(final_payload, request=req)
    assert completed[0].response.reasoning[0].native == {
        "protocol": "openai.responses",
        "data": final_reasoning,
    }


async def test_statuses_incomplete_errors_and_unsupported_boundaries() -> None:
    adapter = ResponsesAdapter()
    base_req = LLMRequest(
        model="gpt-5",
        input=[LLMMessage(role="user", content=[TextContent(text="hi")])],
    )

    # Incomplete responses preserve partial outputs and map reasons without treating as tool_calls.
    incomplete_cases = [
        ({"reason": "max_output_tokens"}, "length"),
        ({"reason": "content_filter"}, "content_filter"),
        ({"reason": "custom_limit"}, "custom_limit"),
        (None, "incomplete"),
    ]
    for details, expected_reason in incomplete_cases:
        resp = adapter.parse_response(
            {
                "id": "resp_inc",
                "status": "incomplete",
                "model": "gpt-5",
                "incomplete_details": details,
                "output": [
                    {
                        "id": "msg_p",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "partial"}],
                    },
                    {
                        "id": "fc_p",
                        "type": "function_call",
                        "call_id": "c1",
                        "name": "run",
                        "arguments": '{"x":',
                    },
                ],
            },
            request=base_req,
        )
        assert resp.finish_reason == expected_reason
        assert resp.text == "partial"
        assert len(resp.tool_calls) == 1

    # Failed / cancelled / non-terminal / unsupported output item
    with pytest.raises(ProviderAPIError):
        adapter.parse_response(
            {"status": "failed", "error": {"message": "secret-upstream-detail"}},
            request=base_req,
        )
    with pytest.raises(ProviderAPIError):
        adapter.parse_response({"status": "cancelled"}, request=base_req)
    for non_terminal in ("queued", "in_progress"):
        with pytest.raises(ProviderProtocolError):
            adapter.parse_response(
                {"status": non_terminal, "output": []}, request=base_req
            )
    with pytest.raises(ProviderProtocolError, match="web_search_call"):
        adapter.parse_response(
            {
                "status": "completed",
                "output": [{"id": "ws_1", "type": "web_search_call"}],
            },
            request=base_req,
        )

    # Unsupported request inputs
    unsupported_reqs = [
        LLMRequest(model="gpt-5", input=[LLMReasoning(text="plain only")]),
        LLMRequest(
            model="gpt-5",
            input=[
                LLMMessage(
                    role="user",
                    content=[AudioContent(data="AA==", mime_type="audio/wav")],
                )
            ],
        ),
        LLMRequest(
            model="gpt-5",
            input=[
                LLMMessage(
                    role="user",
                    content=[VideoContent(data="AA==", mime_type="video/mp4")],
                )
            ],
        ),
        LLMRequest(
            model="gpt-5",
            input=[
                LLMMessage(
                    role="assistant",
                    content=[ImageContent(data="AA==", mime_type="image/png")],
                )
            ],
        ),
        LLMRequest(
            model="gpt-5",
            input=[
                LLMToolResult(
                    call_id="c1",
                    content=[AudioContent(data="AA==", mime_type="audio/wav")],
                )
            ],
        ),
        LLMRequest(
            model="gpt-5",
            input=[
                LLMToolResult(
                    call_id="c2",
                    content=[VideoContent(data="AA==", mime_type="video/mp4")],
                )
            ],
        ),
    ]
    for bad in unsupported_reqs:
        with pytest.raises(ProviderProtocolError):
            adapter.build_request(bad, stream=False)

    # Streaming incomplete (valid), failed, error, invalid JSON, and EOF without terminal event.
    stream_outcomes: list[tuple[bytes, type[Exception] | None]] = [
        (
            _sse(
                [
                    (
                        "response.incomplete",
                        {
                            "type": "response.incomplete",
                            "response": {
                                "id": "resp_inc_s",
                                "status": "incomplete",
                                "model": "gpt-5",
                                "incomplete_details": {"reason": "max_output_tokens"},
                                "output": [
                                    {
                                        "id": "m1",
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [
                                            {"type": "output_text", "text": "cut"}
                                        ],
                                    }
                                ],
                            },
                        },
                    )
                ]
            ),
            None,
        ),
        (
            _sse(
                [
                    (
                        "response.failed",
                        {
                            "type": "response.failed",
                            "response": {
                                "status": "failed",
                                "error": {"message": "secret-stream-err"},
                            },
                        },
                    )
                ]
            ),
            ProviderAPIError,
        ),
        (
            _sse([("error", {"type": "error", "message": "secret-stream-err"})]),
            ProviderAPIError,
        ),
        (b"data: {not-json}\n\n", ProviderProtocolError),
        (
            _sse(
                [
                    (
                        "response.output_text.delta",
                        {
                            "type": "response.output_text.delta",
                            "item_id": "m1",
                            "content_index": 0,
                            "delta": "orphan",
                        },
                    )
                ]
            ),
            ProviderProtocolError,
        ),
    ]
    queue = iter(stream_outcomes)

    def handler(request: httpx.Request) -> httpx.Response:
        raw, _ = next(queue)
        return httpx.Response(200, content=raw)

    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(adapter, client=client)

        inc_chunks = [c async for c in provider.astream(base_req)]
        inc_completed = [c for c in inc_chunks if isinstance(c, LLMStreamCompleted)]
        assert len(inc_completed) == 1
        assert inc_completed[0].response.finish_reason == "length"
        assert inc_completed[0].response.text == "cut"

        for _, expected_exc in stream_outcomes[1:]:
            assert expected_exc is not None
            with pytest.raises(expected_exc) as exc_info:
                _ = [c async for c in provider.astream(base_req)]
            assert "secret-stream-err" not in str(exc_info.value)


async def test_concurrent_requests_share_adapter_without_state_crosstalk() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        tag = body["input"][0]["content"][0]["text"]
        final = {
            "id": f"resp-{tag}",
            "status": "completed",
            "model": body["model"],
            "output": [
                {
                    "id": f"msg-{tag}",
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": f"out-{tag}"}],
                }
            ],
        }
        if body["stream"]:
            return httpx.Response(
                200,
                content=_sse(
                    [
                        (
                            "response.output_text.delta",
                            {
                                "type": "response.output_text.delta",
                                "item_id": f"msg-{tag}",
                                "content_index": 0,
                                "delta": f"out-{tag}",
                            },
                        ),
                        (
                            "response.completed",
                            {"type": "response.completed", "response": final},
                        ),
                    ]
                ),
            )
        return httpx.Response(200, json=final)

    adapter = ResponsesAdapter()
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(adapter, client=client)

        async def run_sync(tag: str) -> str:
            req = LLMRequest(
                model="gpt-5",
                input=[LLMMessage(role="user", content=[TextContent(text=tag)])],
            )
            return (await provider.ainvoke(req)).text

        async def run_stream(tag: str) -> str:
            req = LLMRequest(
                model="gpt-5",
                input=[LLMMessage(role="user", content=[TextContent(text=tag)])],
            )
            final = ""
            async for chunk in provider.astream(req):
                if isinstance(chunk, LLMStreamCompleted):
                    final = chunk.response.text
            return final

        results = await asyncio.gather(
            run_sync("a"),
            run_sync("b"),
            run_stream("c"),
            run_stream("d"),
        )
    assert results == ["out-a", "out-b", "out-c", "out-d"]


def test_multimodal_image_tool_results_and_text_preservation() -> None:
    adapter = ResponsesAdapter()
    img_b64 = "iVBORw0KGgoAAAANSUhEUg=="
    text_only = LLMToolResult(
        call_id="c_txt", name="read_file", content=[TextContent(text="hello")]
    )
    empty_res = LLMToolResult(call_id="c_empty", name="noop", content=[])
    mixed = LLMToolResult(
        call_id="c_mix",
        name="read_file",
        content=[
            TextContent(text="File: shot.png (image/png, 16 bytes)"),
            ImageContent(data=img_b64, mime_type="image/png"),
        ],
    )
    pure_img = LLMToolResult(
        call_id="c_img",
        name="capture",
        content=[ImageContent(data=img_b64, mime_type="image/webp")],
    )
    orig_mixed = copy.deepcopy(mixed)

    spec = adapter.build_request(
        LLMRequest(
            model="gpt-5",
            input=[text_only, empty_res, mixed, pure_img],
        ),
        stream=False,
    )
    assert spec.body["input"] == [
        {"type": "function_call_output", "call_id": "c_txt", "output": "hello"},
        {"type": "function_call_output", "call_id": "c_empty", "output": ""},
        {
            "type": "function_call_output",
            "call_id": "c_mix",
            "output": [
                {"type": "input_text", "text": "File: shot.png (image/png, 16 bytes)"},
                {
                    "type": "input_image",
                    "image_url": f"data:image/png;base64,{img_b64}",
                    "detail": "auto",
                },
            ],
        },
        {
            "type": "function_call_output",
            "call_id": "c_img",
            "output": [
                {
                    "type": "input_image",
                    "image_url": f"data:image/webp;base64,{img_b64}",
                    "detail": "auto",
                }
            ],
        },
    ]
    assert mixed == orig_mixed
