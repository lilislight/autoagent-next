"""Cross-package Core integration tests for ChatCompletionsAdapter (sync & streaming multi-turn tools)."""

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
from autoagent.agent.providers.adapters import ChatCompletionsAdapter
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


class CityReport(BaseModel):
    tokyo: str
    paris: str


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


def _sse(events: list[dict[str, Any] | str]) -> bytes:
    return "".join(
        f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events
    ).encode("utf-8")


async def test_chat_completions_multi_turn_tools_in_core_workflow_sync_and_stream() -> (
    None
):
    captured_requests: list[dict[str, Any]] = []

    def mock_openai(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured_requests.append(body)
        has_tool_results = any(m.get("role") == "tool" for m in body["messages"])

        if not body["stream"]:
            if not has_tool_results:
                return httpx.Response(
                    200,
                    json={
                        "id": "cmpl-sync-1",
                        "model": body["model"],
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_tokyo",
                                            "type": "function",
                                            "function": {
                                                "name": "get_weather",
                                                "arguments": '{"city":"Tokyo"}',
                                            },
                                        },
                                        {
                                            "id": "call_paris",
                                            "type": "function",
                                            "function": {
                                                "name": "get_weather",
                                                "arguments": '{"city":"Paris"}',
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
                    "id": "cmpl-sync-2",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": '{"tokyo": "22C", "paris": "18C"}',
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 60,
                        "completion_tokens": 12,
                        "total_tokens": 72,
                    },
                },
            )

        # Streaming responses
        if not has_tool_results:
            return httpx.Response(
                200,
                content=_sse(
                    [
                        {
                            "id": "cmpl-st-1",
                            "model": body["model"],
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call_tokyo",
                                                "type": "function",
                                                "function": {
                                                    "name": "get_weather",
                                                    "arguments": '{"city":',
                                                },
                                            },
                                            {
                                                "index": 1,
                                                "id": "call_paris",
                                                "type": "function",
                                                "function": {
                                                    "name": "get_weather",
                                                    "arguments": '{"city":',
                                                },
                                            },
                                        ]
                                    },
                                }
                            ],
                        },
                        {
                            "id": "cmpl-st-1",
                            "model": body["model"],
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "function": {"arguments": '"Tokyo"}'},
                                            },
                                            {
                                                "index": 1,
                                                "function": {"arguments": '"Paris"}'},
                                            },
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                        },
                        {
                            "id": "cmpl-st-1",
                            "model": body["model"],
                            "choices": [],
                            "usage": {
                                "prompt_tokens": 30,
                                "completion_tokens": 15,
                                "total_tokens": 45,
                            },
                        },
                        "[DONE]",
                    ]
                ),
            )
        return httpx.Response(
            200,
            content=_sse(
                [
                    {
                        "id": "cmpl-st-2",
                        "model": body["model"],
                        "choices": [
                            {"index": 0, "delta": {"content": '{"tokyo": "22C", '}}
                        ],
                    },
                    {
                        "id": "cmpl-st-2",
                        "model": body["model"],
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": '"paris": "18C"}'},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                    {
                        "id": "cmpl-st-2",
                        "model": body["model"],
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 70,
                            "completion_tokens": 14,
                            "total_tokens": 84,
                        },
                    },
                    "[DONE]",
                ]
            ),
        )

    weather_db = {"Tokyo": "22C", "Paris": "18C"}

    def run_tools(response: LLMResponse) -> LLMRequest:
        assert isinstance(response, LLMResponse)
        results = []
        for tc in response.tool_calls:
            city = json.loads(tc.arguments)["city"]
            results.append(
                LLMToolResult(
                    call_id=tc.call_id,
                    name=tc.name,
                    content=[TextContent(text=weather_db[city])],
                )
            )
        return LLMRequest(
            model=response.model,
            instructions="Return JSON matching CityReport.",
            input=[
                LLMMessage(role="user", content=[TextContent(text="Tokyo & Paris?")]),
                *response.output,
                *results,
            ],
            output_schema=CityReport.model_json_schema(),
        )

    def has_tool_calls(ctx: ConditionContext) -> bool:
        return ctx.output.finish_reason == "tool_calls"

    initial_req = LLMRequest(
        model="gpt-4.1-mini",
        instructions="Use get_weather.",
        input=[LLMMessage(role="user", content=[TextContent(text="Tokyo & Paris?")])],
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
    )

    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(mock_openai),
    ) as client:
        provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=client)

        # 1. Non-streaming multi-turn workflow
        sync_wf = Workflow(
            id="chat-sync-tools",
            nodes=(
                Node("turn1", Operator("llm1", provider.ainvoke)),
                Node("tools", Operator("tools", run_tools)),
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
        assert sync_final.parse(CityReport) == CityReport(tokyo="22C", paris="18C")
        assert sync_final.usage is not None and sync_final.usage.total_tokens == 72

        # 2. Streaming multi-turn workflow
        stream_wf = Workflow(
            id="chat-stream-tools",
            nodes=(
                Node(
                    "turn1",
                    Operator("llm1_s", provider.astream),
                    stream=Stream(_LLMResponseReducer()),
                ),
                Node("tools", Operator("tools", run_tools)),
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
        assert stream_final.parse(CityReport) == CityReport(tokyo="22C", paris="18C")
        assert stream_final.usage is not None and stream_final.usage.total_tokens == 84

    # Both turn-2 requests encoded 1 grouped assistant message with 2 tool_calls + 2 tool messages.
    for turn2_body in (captured_requests[1], captured_requests[3]):
        roles = [m["role"] for m in turn2_body["messages"]]
        assert roles == ["system", "user", "assistant", "tool", "tool"]
        assert len(turn2_body["messages"][2]["tool_calls"]) == 2
