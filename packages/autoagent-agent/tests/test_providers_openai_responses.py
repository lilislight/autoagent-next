"""Offline MockTransport tests for OpenAIResponsesAdapter and HTTPLLMProvider."""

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
    LLMToolDefinition,
    LLMToolResult,
    ProviderSource,
    TextContent,
    URLSource,
)
from autoagent.agent.providers import (
    HTTPLLMProvider,
    OpenAIResponsesAdapter,
    ProviderAPIError,
    ProviderProtocolError,
    ProviderUnsupportedError,
)


def _sse_response(blocks: list[str]) -> httpx.Response:
    return httpx.Response(
        200,
        content="".join(blocks).encode("utf-8"),
        headers={"content-type": "text/event-stream", "x-request-id": "req-resp-s"},
    )


async def test_responses_invoke_flat_items_replay_refusal_truncation_and_failed() -> (
    None
):
    sent_bodies: list[dict[str, Any]] = []

    raw_reasoning_out = {
        "id": "rs_1",
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": "Plan step 1"}],
        "encrypted_content": "gAAAA_encrypted_blob",
    }
    raw_hosted_out = {
        "id": "ws_1",
        "type": "web_search_call",
        "status": "completed",
        "action": {"type": "search", "query": "autoagent"},
    }

    responses = [
        # 1: Mixed ordered output (reasoning + hosted item + message + tool call)
        httpx.Response(
            200,
            headers={"x-request-id": "req-r1"},
            json={
                "id": "resp_1",
                "model": "gpt-5",
                "status": "completed",
                "output": [
                    raw_reasoning_out,
                    raw_hosted_out,
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Checked web.",
                                "annotations": [
                                    {"type": "url_citation", "url": "https://a.test"}
                                ],
                            }
                        ],
                    },
                    {
                        "id": "fc_1",
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "save_note",
                        "arguments": '{"note":"hi"}',
                    },
                ],
                "usage": {
                    "input_tokens": 50,
                    "output_tokens": 25,
                    "total_tokens": 75,
                    "input_tokens_details": {"cached_tokens": 12},
                    "output_tokens_details": {"reasoning_tokens": 10},
                },
            },
        ),
        # 2: Refusal-only response (not ProviderError)
        httpx.Response(
            200,
            json={
                "id": "resp_2",
                "model": "gpt-5",
                "status": "completed",
                "output": [
                    {
                        "id": "msg_ref",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "refusal", "refusal": "Policy block."}],
                    }
                ],
            },
        ),
        # 3: Incomplete (truncated -> finish_reason="length", not ProviderError)
        httpx.Response(
            200,
            json={
                "id": "resp_3",
                "model": "gpt-5",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [
                    {
                        "id": "msg_inc",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "partial"}],
                    }
                ],
            },
        ),
        # 4: status="failed" -> ProviderAPIError
        httpx.Response(
            200,
            json={
                "id": "resp_4",
                "model": "gpt-5",
                "status": "failed",
                "error": {"code": "server_error", "message": "Internal failure"},
                "output": [],
            },
        ),
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(req.content))
        return responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            provider_id="openai-prod",
            client=client,
        )

        req1 = LLMRequest(
            model="gpt-5",
            instructions="Be precise.",
            input=(
                LLMMessage(
                    role="user",
                    content=(
                        TextContent(text="Check this"),
                        ImageContent(
                            source=ProviderSource(
                                provider_id="openai-prod",
                                file_id="file_img_1",
                            ),
                            detail="low",
                        ),
                        FileContent(
                            source=DataSource(
                                data="UERGRg==", mime_type="application/pdf"
                            ),
                            filename="doc.pdf",
                        ),
                    ),
                ),
            ),
            reasoning=LLMReasoningOptions(effort="high"),
            tools=(
                LLMToolDefinition(
                    name="save_note",
                    parameters={"type": "object"},
                    strict=True,
                ),
            ),
            tool_choice=LLMNamedToolChoice(name="save_note"),
            output_options=LLMOutputOptions(
                text_format=LLMJsonSchemaFormat(
                    name="result",
                    json_schema={"type": "object"},
                )
            ),
        )
        r1 = await provider.ainvoke(req1)

        # Verify exact flat order and lossless native payloads
        assert len(r1.output) == 4
        assert isinstance(r1.output[0], LLMReasoning)
        assert r1.output[0].summary == ("Plan step 1",)
        assert r1.output[0].encrypted_content == "gAAAA_encrypted_blob"
        assert r1.output[0].native is not None
        assert r1.output[0].native.payload == raw_reasoning_out

        assert isinstance(r1.output[1], LLMProviderItem)
        assert r1.output[1].provider_type == "web_search_call"
        assert r1.output[1].native.payload == raw_hosted_out

        assert isinstance(r1.output[2], LLMMessage)
        assert r1.text == "Checked web."
        assert r1.tool_calls[0].call_id == "call_1"
        assert r1.finish_reason == "tool_calls"
        assert r1.usage is not None
        assert r1.usage.reasoning_tokens == 10
        assert r1.usage.cache_read_tokens == 12

        # Replay r1.output + multimodal LLMToolResult back into the next Responses call!
        req2 = LLMRequest(
            model="gpt-5",
            input=(
                *r1.output,
                LLMToolResult(
                    call_id="call_1",
                    content=(
                        TextContent(text="Saved"),
                        ImageContent(
                            source=URLSource(url="https://example.com/thumb.png")
                        ),
                    ),
                ),
            ),
        )
        r2 = await provider.ainvoke(req2)
        assert r2.refusal == "Policy block."
        assert r2.output == ()

        r3 = await provider.ainvoke(req1)
        assert r3.finish_reason == "length"
        assert r3.text == "partial"

        with pytest.raises(ProviderAPIError) as err_info:
            await provider.ainvoke(req1)
        assert err_info.value.error_code == "server_error"
        assert err_info.value.retryable is True

    # Verify request 1 encoding
    b0 = sent_bodies[0]
    assert b0["instructions"] == "Be precise."
    assert b0["reasoning"] == {"effort": "high"}
    assert b0["tools"] == [
        {
            "type": "function",
            "name": "save_note",
            "parameters": {"type": "object", "additionalProperties": False},
            "strict": True,
        }
    ]
    assert b0["tool_choice"] == {"type": "function", "name": "save_note"}
    assert b0["text"]["format"]["type"] == "json_schema"
    assert b0["input"][0]["content"][1] == {
        "type": "input_image",
        "file_id": "file_img_1",
        "detail": "low",
    }
    assert b0["input"][0]["content"][2] == {
        "type": "input_file",
        "file_data": "data:application/pdf;base64,UERGRg==",
        "filename": "doc.pdf",
    }

    # Verify request 2 lossless same-protocol replay + multimodal tool result
    b1 = sent_bodies[1]
    assert b1["input"][0] == raw_reasoning_out
    assert b1["input"][1] == raw_hosted_out
    assert b1["input"][2]["type"] == "message"
    assert b1["input"][2]["content"][0]["type"] == "output_text"
    assert b1["input"][3]["type"] == "function_call"
    assert b1["input"][4] == {
        "type": "function_call_output",
        "call_id": "call_1",
        "output": [
            {"type": "input_text", "text": "Saved"},
            {"type": "input_image", "image_url": "https://example.com/thumb.png"},
        ],
    }


@pytest.mark.parametrize(
    ("method", "hint", "option_stream", "expected_stream"),
    [
        ("ainvoke", False, True, False),
        ("ainvoke", True, True, False),
        ("astream", False, False, True),
        ("astream", True, False, True),
    ],
)
async def test_responses_four_calling_modes_and_native_options_override(
    method: str,
    hint: bool,
    option_stream: bool,
    expected_stream: bool,
) -> None:
    seen: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        if body["stream"]:
            return _sse_response(
                [
                    'event: response.completed\ndata: {"type":"response.completed","response":{"id":"r1","model":"m","status":"completed","output":[{"id":"m1","type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}]}}\n\n'
                ]
            )
        return httpx.Response(
            200,
            json={
                "id": "r1",
                "model": "m",
                "status": "completed",
                "output": [
                    {
                        "id": "m1",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }
                ],
            },
        )

    req = LLMRequest(
        model="base-m",
        streaming=hint,
        input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
        provider_options=(
            LLMProviderOptions(
                protocol="openai.responses",
                values={
                    "model": "override-m",
                    "input": "raw string input",
                    "stream": option_stream,
                    "store": False,
                },
            ),
        ),
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.openai.com/v1",
            client=client,
        )
        if method == "ainvoke":
            resp = await provider.ainvoke(req)
            assert resp.text == "ok"
        else:
            chunks = [c async for c in provider.astream(req)]
            assert isinstance(chunks[-1], LLMStreamCompleted)

    assert seen[0]["model"] == "override-m"
    assert seen[0]["input"] == "raw string input"
    assert seen[0]["store"] is False
    assert seen[0]["stream"] is expected_stream


async def test_responses_streaming_prefers_authoritative_terminal_handles_refusal_and_errors() -> (
    None
):
    sse_full = [
        'event: response.reasoning_summary_text.delta\ndata: {"type":"response.reasoning_summary_text.delta","item_id":"rs_1","summary_index":0,"delta":"Step 1"}\n\n',
        'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","item_id":"msg_1","content_index":0,"delta":"draft"}\n\n',
        'event: response.function_call_arguments.delta\ndata: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"{\\"k\\":1}"}\n\n',
        'event: response.output_item.done\ndata: {"type":"response.output_item.done","output_index":0,"item":{"id":"msg_1","type":"message","role":"assistant","content":[{"type":"output_text","text":"authoritative text"}]}}\n\n',
        'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_s1","model":"gpt-5","status":"completed","output":[{"id":"rs_1","type":"reasoning","summary":[{"type":"summary_text","text":"Step 1"}],"encrypted_content":"enc_1"},{"id":"msg_1","type":"message","role":"assistant","content":[{"type":"output_text","text":"authoritative text"}]},{"id":"fc_1","type":"function_call","call_id":"c1","name":"run","arguments":"{\\"k\\":1}"}],"usage":{"input_tokens":15,"output_tokens":9,"total_tokens":24}}}\n\n',
    ]
    sse_refusal = [
        'event: response.refusal.delta\ndata: {"type":"response.refusal.delta","item_id":"m1","delta":"No "}\n\n',
        'event: response.refusal.delta\ndata: {"type":"response.refusal.delta","item_id":"m1","delta":"way."}\n\n',
        'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_r","model":"gpt-5","status":"completed","output":[]}}\n\n',
    ]
    sse_failed = [
        'event: response.failed\ndata: {"type":"response.failed","response":{"id":"resp_f","status":"failed","error":{"code":"rate_limit_exceeded","message":"Slow down"}}}\n\n',
    ]
    sse_missing_terminal = [
        'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","item_id":"msg_1","delta":"hi"}\n\n',
    ]

    queue = [
        _sse_response(sse_full),
        _sse_response(sse_refusal),
        _sse_response(sse_failed),
        _sse_response(sse_missing_terminal),
    ]
    req = LLMRequest(
        model="gpt-5",
        input=(LLMMessage(role="user", content=(TextContent(text="go"),)),),
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: queue.pop(0))
    ) as client:
        provider = HTTPLLMProvider(
            OpenAIResponsesAdapter(),
            base_url="https://api.openai.com/v1",
            client=client,
        )

        chunks = [c async for c in provider.astream(req)]
        deltas = [c for c in chunks if isinstance(c, LLMStreamDelta)]
        items = [c for c in chunks if isinstance(c, LLMStreamItem)]
        completed = [c for c in chunks if isinstance(c, LLMStreamCompleted)]

        assert [d.kind for d in deltas] == [
            "reasoning_summary",
            "text",
            "tool_arguments",
        ]
        assert len(items) == 1
        assert len(completed) == 1
        assert chunks[-1] is completed[0]
        # Authoritative terminal response wins over delta text ("draft").
        assert completed[0].response.text == "authoritative text"
        assert completed[0].response.reasoning[0].encrypted_content == "enc_1"
        assert completed[0].response.usage is not None
        assert completed[0].response.usage.total_tokens == 24

        # Refusal delta accumulates only into terminal response.refusal
        refusal_chunks = [c async for c in provider.astream(req)]
        assert not any(isinstance(c, LLMStreamDelta) for c in refusal_chunks)
        assert len(refusal_chunks) == 1
        assert isinstance(refusal_chunks[0], LLMStreamCompleted)
        assert refusal_chunks[0].response.refusal == "No way."

        with pytest.raises(ProviderAPIError) as fail_err:
            _ = [c async for c in provider.astream(req)]
        assert fail_err.value.error_code == "rate_limit_exceeded"
        assert fail_err.value.retryable is True

        with pytest.raises(ProviderProtocolError):
            _ = [c async for c in provider.astream(req)]


@pytest.mark.parametrize(
    "request_factory",
    [
        lambda: LLMRequest(
            model="gpt-5",
            input=(
                LLMMessage(
                    role="user",
                    content=(ImageContent(source=AssetSource(uri="asset://x")),),
                ),
            ),
        ),
        lambda: LLMRequest(
            model="gpt-5",
            input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
            stop_sequences=("END",),
        ),
        lambda: LLMRequest(
            model="gpt-5",
            input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
            reasoning=LLMReasoningOptions(budget_tokens=512),
        ),
        lambda: LLMRequest(
            model="gpt-5",
            input=(LLMMessage(role="user", content=(TextContent(text="hi"),)),),
            output_options=LLMOutputOptions(modalities=("text", "audio")),
        ),
        lambda: LLMRequest(
            model="gpt-5",
            input=(
                LLMMessage(
                    role="user",
                    content=(
                        AudioContent(
                            source=DataSource(data="AAA=", mime_type="audio/wav")
                        ),
                    ),
                ),
            ),
        ),
        lambda: LLMRequest(
            model="gpt-5",
            input=(LLMReasoning(signature="anthropic_sig"),),
        ),
        lambda: LLMRequest(
            model="gpt-5",
            input=(
                LLMProviderItem(
                    provider_type="foreign",
                    native=LLMNativeData(
                        provider_id="anthropic",
                        protocol="anthropic.messages",
                        payload={"x": 1},
                    ),
                ),
            ),
        ),
    ],
)
def test_responses_rejects_unsupported_requests(request_factory: Any) -> None:
    adapter = OpenAIResponsesAdapter()
    with pytest.raises(ProviderUnsupportedError):
        adapter.build_request(
            request_factory(),
            stream=False,
            provider_id="openai-prod",
        )
