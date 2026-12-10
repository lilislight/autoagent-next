"""Cross-package Core integration tests for ResponsesAdapter (sync & streaming multi-turn tools + reasoning replay)."""

import json
from typing import Any

import httpx
from pydantic import BaseModel

from autoagent.agent.models import (
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMToolDefinition,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.providers import HTTPLLMProvider
from autoagent.agent.providers.adapters import ResponsesAdapter
from autoagent.core import (
    ConditionContext,
    Edge,
    Invocation,
    Node,
    Operator,
    Stream,
    StreamContext,
    Workflow,
)


class WeatherResult(BaseModel):
    city: str
    temp_c: int


class _LLMResponseReducer:
    def initial(self, ctx: StreamContext) -> Any:
        return None

    def add(self, ctx: StreamContext, state: Any, chunk: Any) -> Any:
        if chunk.type == "completed":
            return chunk.response
        return state

    def finish(self, ctx: StreamContext, state: Any) -> LLMResponse:
        if state is None:
            raise ValueError("Stream finished without completed response")
        return state


def _sse(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    return "".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n" for name, payload in events
    ).encode("utf-8")


async def test_responses_multi_turn_tools_and_reasoning_replay_in_core_workflow() -> (
    None
):
    raw_reasoning = {
        "id": "rs_turn_1",
        "type": "reasoning",
        "summary": [],
        "encrypted_content": "gAAAA_stateless_reasoning_blob",
    }
    raw_fc = {
        "id": "fc_turn_1",
        "type": "function_call",
        "status": "completed",
        "call_id": "call_weather_1",
        "name": "get_weather",
        "arguments": '{"city":"Tokyo"}',
    }
    captured_requests: list[dict[str, Any]] = []

    def mock_responses_server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured_requests.append(body)
        has_tool_output = any(
            isinstance(item, dict) and item.get("type") == "function_call_output"
            for item in body["input"]
        )

        if not has_tool_output:
            turn1_payload = {
                "id": "resp_t1",
                "status": "completed",
                "model": body["model"],
                "output": [raw_reasoning, raw_fc],
                "usage": {
                    "input_tokens": 35,
                    "output_tokens": 18,
                    "total_tokens": 53,
                    "output_tokens_details": {"reasoning_tokens": 10},
                },
            }
            if not body["stream"]:
                return httpx.Response(200, json=turn1_payload)
            return httpx.Response(
                200,
                content=_sse(
                    [
                        (
                            "response.output_item.added",
                            {
                                "type": "response.output_item.added",
                                "output_index": 0,
                                "item": {
                                    "id": "rs_turn_1",
                                    "type": "reasoning",
                                    "summary": [],
                                },
                            },
                        ),
                        (
                            "response.function_call_arguments.delta",
                            {
                                "type": "response.function_call_arguments.delta",
                                "item_id": "fc_turn_1",
                                "delta": '{"city":"Tokyo"}',
                            },
                        ),
                        (
                            "response.output_item.done",
                            {
                                "type": "response.output_item.done",
                                "output_index": 1,
                                "item": raw_fc,
                            },
                        ),
                        (
                            "response.completed",
                            {"type": "response.completed", "response": turn1_payload},
                        ),
                    ]
                ),
            )

        turn2_payload = {
            "id": "resp_t2",
            "status": "completed",
            "model": body["model"],
            "output": [
                {
                    "id": "msg_t2",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": '{"city":"Tokyo","temp_c":22}'}
                    ],
                }
            ],
            "usage": {
                "input_tokens": 70,
                "output_tokens": 12,
                "total_tokens": 82,
            },
        }
        if not body["stream"]:
            return httpx.Response(200, json=turn2_payload)
        return httpx.Response(
            200,
            content=_sse(
                [
                    (
                        "response.output_text.delta",
                        {
                            "type": "response.output_text.delta",
                            "item_id": "msg_t2",
                            "content_index": 0,
                            "delta": '{"city":"Tokyo",',
                        },
                    ),
                    (
                        "response.output_text.delta",
                        {
                            "type": "response.output_text.delta",
                            "item_id": "msg_t2",
                            "content_index": 0,
                            "delta": '"temp_c":22}',
                        },
                    ),
                    (
                        "response.completed",
                        {"type": "response.completed", "response": turn2_payload},
                    ),
                ]
            ),
        )

    def run_mock_tool(response: LLMResponse) -> LLMRequest:
        assert isinstance(response, LLMResponse)
        [tc] = response.tool_calls
        city = json.loads(tc.arguments)["city"]
        tool_result = LLMToolResult(
            call_id=tc.call_id,
            name=tc.name,
            content=[TextContent(text=json.dumps({"city": city, "temp_c": 22}))],
        )
        return LLMRequest(
            model=response.model,
            instructions="Return WeatherResult JSON.",
            input=[
                LLMMessage(
                    role="user", content=[TextContent(text="Weather in Tokyo?")]
                ),
                *response.output,
                tool_result,
            ],
            output_schema=WeatherResult.model_json_schema(),
            provider_options={
                "store": False,
                "include": ["reasoning.encrypted_content"],
            },
        )

    def has_tool_calls(ctx: ConditionContext) -> bool:
        return ctx.output.finish_reason == "tool_calls"

    initial_req = LLMRequest(
        model="gpt-5",
        instructions="Use get_weather.",
        input=[
            LLMMessage(role="user", content=[TextContent(text="Weather in Tokyo?")])
        ],
        tools=[
            LLMToolDefinition(
                name="get_weather",
                description="Fetch weather",
                parameters={
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            )
        ],
        provider_options={
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "reasoning": {"effort": "medium"},
        },
    )

    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(mock_responses_server),
    ) as client:
        provider = HTTPLLMProvider(ResponsesAdapter(), client=client)

        # 1. Non-streaming two-turn tool + encrypted reasoning replay workflow
        sync_wf = Workflow(
            id="responses-sync-tools",
            nodes=(
                Node("turn1", Operator("llm1", provider.ainvoke)),
                Node("tools", Operator("tools", run_mock_tool)),
                Node("turn2", Operator("llm2", provider.ainvoke)),
            ),
            edges=(
                Edge("e1", "turn1", "tools", condition=has_tool_calls),
                Edge("e2", "tools", "turn2"),
            ),
        )
        sync_res = await Invocation(sync_wf, input=initial_req).run()
        assert sync_res.state.status == "completed"
        sync_final = sync_res.outputs["turn2"]
        assert isinstance(sync_final, LLMResponse)
        assert sync_final.parse(WeatherResult) == WeatherResult(city="Tokyo", temp_c=22)

        # 2. Streaming two-turn tool + encrypted reasoning replay workflow
        stream_wf = Workflow(
            id="responses-stream-tools",
            nodes=(
                Node(
                    "turn1",
                    Operator("llm1_s", provider.astream),
                    stream=Stream(_LLMResponseReducer()),
                ),
                Node("tools", Operator("tools", run_mock_tool)),
                Node(
                    "turn2",
                    Operator("llm2_s", provider.astream),
                    stream=Stream(_LLMResponseReducer()),
                ),
            ),
            edges=(
                Edge("e1", "turn1", "tools", condition=has_tool_calls),
                Edge("e2", "tools", "turn2"),
            ),
        )
        stream_res = await Invocation(stream_wf, input=initial_req).run()
        assert stream_res.state.status == "completed"
        stream_final = stream_res.outputs["turn2"]
        assert isinstance(stream_final, LLMResponse)
        assert stream_final.parse(WeatherResult) == WeatherResult(
            city="Tokyo", temp_c=22
        )

    # Verify both sync and streaming Turn 2 HTTP bodies replayed exact encrypted reasoning + function_call + output!
    for turn2_body in (captured_requests[1], captured_requests[3]):
        assert turn2_body["store"] is False
        assert turn2_body["include"] == ["reasoning.encrypted_content"]
        assert turn2_body["input"] == [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Weather in Tokyo?"}],
            },
            raw_reasoning,
            raw_fc,
            {
                "type": "function_call_output",
                "call_id": "call_weather_1",
                "output": '{"city": "Tokyo", "temp_c": 22}',
            },
        ]
