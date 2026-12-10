"""Offline Core Workflow example using HTTPLLMProvider + ResponsesAdapter (sync + streaming + reasoning replay)."""

import asyncio
import json
from typing import Any

import httpx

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
    Edge,
    Invocation,
    Node,
    Operator,
    Stream,
    StreamContext,
    Workflow,
)


class LLMResponseReducer:
    """Extract the final authoritative LLMResponse from streamed native LLMStreamChunk objects."""

    def initial(self, ctx: StreamContext) -> Any:
        return None

    def add(self, ctx: StreamContext, state: Any, chunk: Any) -> Any:
        if chunk.type == "delta" and chunk.kind in {"reasoning", "text"}:
            print(chunk.delta, end="")
        elif chunk.type == "completed":
            return chunk.response
        return state

    def finish(self, ctx: StreamContext, state: Any) -> LLMResponse:
        if state is None:
            raise ValueError("Missing completed chunk")
        return state


def _sse(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    return "".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n" for name, payload in events
    ).encode("utf-8")


def mock_responses_server(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    has_tool_output = any(
        isinstance(item, dict) and item.get("type") == "function_call_output"
        for item in body["input"]
    )
    raw_reasoning = {
        "id": "rs_demo_1",
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": "Need city weather."}],
        "encrypted_content": "gAAAA_demo_encrypted",
    }
    raw_fc = {
        "id": "fc_demo_1",
        "type": "function_call",
        "status": "completed",
        "call_id": "call_1",
        "name": "get_weather",
        "arguments": '{"city":"Tokyo"}',
    }

    if not body["stream"]:
        if not has_tool_output:
            return httpx.Response(
                200,
                json={
                    "id": "resp_demo_1",
                    "status": "completed",
                    "model": body["model"],
                    "output": [raw_reasoning, raw_fc],
                },
            )
        # Verify encrypted reasoning was replayed verbatim in Turn 2.
        assert any(
            isinstance(item, dict)
            and item.get("type") == "reasoning"
            and item.get("encrypted_content") == "gAAAA_demo_encrypted"
            for item in body["input"]
        )
        return httpx.Response(
            200,
            json={
                "id": "resp_demo_2",
                "status": "completed",
                "model": body["model"],
                "output": [
                    {
                        "id": "msg_demo_2",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Tokyo is 22C and clear.",
                            }
                        ],
                    }
                ],
                "usage": {
                    "input_tokens": 55,
                    "output_tokens": 8,
                    "total_tokens": 63,
                },
            },
        )

    final_stream_resp = {
        "id": "resp_demo_stream",
        "status": "completed",
        "model": body["model"],
        "output": [
            {
                "id": "msg_demo_stream",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {"type": "output_text", "text": "Streaming Responses works!"}
                ],
            }
        ],
        "usage": {"input_tokens": 15, "output_tokens": 5, "total_tokens": 20},
    }
    return httpx.Response(
        200,
        content=_sse(
            [
                (
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "item_id": "msg_demo_stream",
                        "content_index": 0,
                        "delta": "Streaming ",
                    },
                ),
                (
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "item_id": "msg_demo_stream",
                        "content_index": 0,
                        "delta": "Responses works!",
                    },
                ),
                (
                    "response.completed",
                    {"type": "response.completed", "response": final_stream_resp},
                ),
            ]
        ),
    )


def execute_mock_tool(response: LLMResponse) -> LLMRequest:
    [tc] = response.tool_calls
    city = json.loads(tc.arguments)["city"]
    tool_result = LLMToolResult(
        call_id=tc.call_id,
        name=tc.name,
        content=[TextContent(text=f"{city}: 22C, clear")],
    )
    return LLMRequest(
        model=response.model,
        instructions="Summarize the weather.",
        input=[
            LLMMessage(role="user", content=[TextContent(text="Weather in Tokyo?")]),
            *response.output,
            tool_result,
        ],
        provider_options={"store": False, "include": ["reasoning.encrypted_content"]},
    )


async def main() -> None:
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        headers={"Authorization": "Bearer demo-key"},
        transport=httpx.MockTransport(mock_responses_server),
    ) as client:
        provider = HTTPLLMProvider(ResponsesAdapter(), client=client)

        # 1. Standard two-turn tool call + stateless encrypted reasoning replay
        tool_wf = Workflow(
            id="responses-tool-example",
            nodes=(
                Node("turn1", Operator("llm_1", provider.ainvoke)),
                Node("tool", Operator("mock_tool", execute_mock_tool)),
                Node("turn2", Operator("llm_2", provider.ainvoke)),
            ),
            edges=(
                Edge("e1", "turn1", "tool"),
                Edge("e2", "tool", "turn2"),
            ),
        )
        req1 = LLMRequest(
            model="gpt-5",
            instructions="Use get_weather when asked about weather.",
            input=[
                LLMMessage(role="user", content=[TextContent(text="Weather in Tokyo?")])
            ],
            tools=[
                LLMToolDefinition(
                    name="get_weather",
                    description="Fetch city weather",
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
        res1 = await Invocation(tool_wf, input=req1).run()
        assert res1.state.status == "completed"
        final1 = res1.outputs["turn2"]
        assert isinstance(final1, LLMResponse)
        assert final1.text == "Tokyo is 22C and clear."
        assert final1.usage is not None and final1.usage.total_tokens == 63
        print(f"[standard-tools] {final1.text} (tokens={final1.usage.total_tokens})")

        # 2. Streaming Responses reduced via Core StreamReducer
        stream_wf = Workflow(
            id="responses-stream-example",
            nodes=(
                Node(
                    "stream",
                    Operator("llm_stream", provider.astream),
                    stream=Stream(LLMResponseReducer()),
                ),
            ),
            edges=(),
        )
        print("[stream] ", end="")
        res2 = await Invocation(
            stream_wf,
            input=LLMRequest(
                model="gpt-5",
                input=[LLMMessage(role="user", content=[TextContent(text="Say hi")])],
            ),
        ).run()
        print()
        assert res2.state.status == "completed"
        final2 = res2.outputs["stream"]
        assert isinstance(final2, LLMResponse)
        assert final2.text == "Streaming Responses works!"
        assert final2.usage is not None and final2.usage.total_tokens == 20
        print(f"[stream-final] {final2.text} (tokens={final2.usage.total_tokens})")


if __name__ == "__main__":
    asyncio.run(main())
