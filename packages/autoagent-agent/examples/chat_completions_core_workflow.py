"""Offline Core Workflow example using HTTPLLMProvider + ChatCompletionsAdapter."""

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
from autoagent.agent.providers.adapters import ChatCompletionsAdapter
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
        if chunk.type == "delta" and chunk.kind == "text":
            print(chunk.delta, end="")
        elif chunk.type == "completed":
            return chunk.response
        return state

    def finish(self, ctx: StreamContext, state: Any) -> LLMResponse:
        if state is None:
            raise ValueError("Missing completed chunk")
        return state


def _sse(events: list[dict[str, Any] | str]) -> bytes:
    return "".join(
        f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events
    ).encode("utf-8")


def mock_chat_completions_server(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    has_tool_result = any(m.get("role") == "tool" for m in body["messages"])

    if not body["stream"]:
        if not has_tool_result:
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-demo-1",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "Checking weather...",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_weather",
                                            "arguments": '{"city":"Tokyo"}',
                                        },
                                    }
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
                "id": "cmpl-demo-2",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Tokyo is currently 22C and sunny.",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 42,
                    "completion_tokens": 9,
                    "total_tokens": 51,
                },
            },
        )

    return httpx.Response(
        200,
        content=_sse(
            [
                {
                    "id": "cmpl-demo-stream",
                    "model": body["model"],
                    "choices": [{"index": 0, "delta": {"content": "Streaming Chat "}}],
                },
                {
                    "id": "cmpl-demo-stream",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "Completions works!"},
                            "finish_reason": "stop",
                        }
                    ],
                },
                {
                    "id": "cmpl-demo-stream",
                    "model": body["model"],
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 12,
                        "completion_tokens": 6,
                        "total_tokens": 18,
                    },
                },
                "[DONE]",
            ]
        ),
    )


def execute_mock_tool(response: LLMResponse) -> LLMRequest:
    [tc] = response.tool_calls
    city = json.loads(tc.arguments)["city"]
    tool_result = LLMToolResult(
        call_id=tc.call_id,
        name=tc.name,
        content=[TextContent(text=f"{city}: 22C, sunny")],
    )
    return LLMRequest(
        model=response.model,
        instructions="Summarize the weather for the user.",
        input=[
            LLMMessage(role="user", content=[TextContent(text="Weather in Tokyo?")]),
            *response.output,
            tool_result,
        ],
    )


async def main() -> None:
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        headers={"Authorization": "Bearer demo-key"},
        transport=httpx.MockTransport(mock_chat_completions_server),
    ) as client:
        provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=client)

        # 1. Standard multi-turn tool calling inside real Core Workflow
        tool_wf = Workflow(
            id="chat-completions-tool-example",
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
            model="gpt-4.1-mini",
            instructions="Use get_weather when asked for weather.",
            input=[
                LLMMessage(role="user", content=[TextContent(text="Weather in Tokyo?")])
            ],
            tools=[
                LLMToolDefinition(
                    name="get_weather",
                    description="Get weather for a city",
                    parameters={
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                )
            ],
            provider_options={"tool_choice": "auto"},
        )
        res1 = await Invocation(tool_wf, input=req1).run()
        assert res1.state.status == "completed"
        final1 = res1.outputs["turn2"]
        assert isinstance(final1, LLMResponse)
        assert final1.text == "Tokyo is currently 22C and sunny."
        print(f"[standard-tools] {final1.text} (tokens={final1.usage.total_tokens})")

        # 2. Streaming Chat Completions reduced via Core StreamReducer
        stream_wf = Workflow(
            id="chat-completions-stream-example",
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
                model="gpt-4.1-mini",
                input=[LLMMessage(role="user", content=[TextContent(text="Say hi")])],
            ),
        ).run()
        print()
        assert res2.state.status == "completed"
        final2 = res2.outputs["stream"]
        assert isinstance(final2, LLMResponse)
        assert final2.text == "Streaming Chat Completions works!"
        assert final2.usage is not None and final2.usage.total_tokens == 18
        print(f"[stream-final] {final2.text} (tokens={final2.usage.total_tokens})")


if __name__ == "__main__":
    asyncio.run(main())
