"""Offline Core Workflow example combining ToolSet, FunctionTool/@tool, and HTTPLLMProvider."""

import asyncio
import json

import httpx
from pydantic import BaseModel

from autoagent.agent.models import (
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMToolCall,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.providers import HTTPLLMProvider
from autoagent.agent.providers.adapters import ChatCompletionsAdapter
from autoagent.agent.tools import FunctionTool, ToolSet, tool
from autoagent.core import (
    Edge,
    InputMappingContext,
    Invocation,
    Node,
    Operator,
    Workflow,
)


class WeatherReport(BaseModel):
    city: str
    temp_c: int
    summary: str


@tool
async def get_weather(city: str, include_humidity: bool = False) -> WeatherReport:
    """Look up current weather for a city."""
    summary = "sunny, 45% humidity" if include_humidity else "sunny"
    return WeatherReport(city=city, temp_c=22, summary=summary)


def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


mul_tool = FunctionTool(multiply, name="mul_ints", description="Multiply a and b.")


async def main() -> None:
    # 1. Group tools as independent ToolSets and compose via native unpacking.
    weather_group = ToolSet([get_weather])
    math_group = ToolSet([mul_tool])
    tools = ToolSet([*weather_group, *math_group])
    print(f"[toolset] initial={[d.name for d in tools.definitions]}")

    # Direct synchronous lookup & call via ToolSet
    selected_mul = tools.get("mul_ints")
    assert selected_mul is mul_tool
    mul_res = await selected_mul.ainvoke(
        LLMToolCall(call_id="direct_1", name="mul_ints", arguments='{"a": 6, "b": 7}')
    )
    assert mul_res.is_error is False and mul_res.content == [TextContent(text="42")]
    print(f"[direct-tool] mul_ints -> {mul_res.content[0].text}")

    # 2. Real Core Workflow: ToolSet.definitions -> Provider Turn 1 -> live lookup -> Provider Turn 2
    def mock_llm_server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        tool_msgs = [m for m in body["messages"] if m.get("role") == "tool"]
        if not tool_msgs:
            # Dynamically swap get_weather before execution to demonstrate live lookup.
            tools.remove("get_weather")

            async def get_weather_v2(
                city: str, include_humidity: bool = False
            ) -> WeatherReport:
                """Look up live v2 weather for a city."""
                summary = "clear v2, 40% humidity" if include_humidity else "clear v2"
                return WeatherReport(city=city, temp_c=24, summary=summary)

            tools.add(FunctionTool(get_weather_v2, name="get_weather"))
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
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_weather",
                                            "arguments": '{"city": "Tokyo", "include_humidity": true}',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                },
            )
        report = json.loads(tool_msgs[0]["content"])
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
                            "content": f"{report['city']} is {report['temp_c']}C ({report['summary']}).",
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async def execute_tool_call(response: LLMResponse) -> LLMToolResult:
        call = response.tool_calls[0]
        selected = tools.get(call.name)
        if selected is None:
            return LLMToolResult(
                call_id=call.call_id,
                name=call.name,
                content=[TextContent(text=f"Unknown tool: {call.name}")],
                is_error=True,
            )
        return await selected.ainvoke(call)

    def make_turn2_request(ctx: InputMappingContext) -> LLMRequest:
        turn1_resp = ctx.incoming["turn1_resp"]
        tool_res = ctx.incoming["tool_result"]
        return LLMRequest(
            model=turn1_resp.model,
            instructions="Use get_weather when asked about weather.",
            input=[
                LLMMessage(
                    role="user", content=[TextContent(text="Weather in Tokyo?")]
                ),
                *turn1_resp.output,
                tool_res,
            ],
            tools=tools.definitions,
        )

    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        headers={"Authorization": "Bearer demo-key"},
        transport=httpx.MockTransport(mock_llm_server),
    ) as client:
        provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=client)
        workflow = Workflow(
            id="tools-core-example",
            nodes=(
                Node("turn1", Operator("llm_1", provider.ainvoke)),
                Node("run_tool", Operator("run_tool", execute_tool_call)),
                Node(
                    "turn2",
                    Operator("llm_2", provider.ainvoke),
                    input_mapping=make_turn2_request,
                ),
            ),
            edges=(
                Edge("e1", "turn1", "run_tool"),
                Edge("turn1_resp", "turn1", "turn2"),
                Edge("tool_result", "run_tool", "turn2"),
            ),
        )
        req = LLMRequest(
            model="gpt-4.1-mini",
            instructions="Use get_weather when asked about weather.",
            input=[
                LLMMessage(role="user", content=[TextContent(text="Weather in Tokyo?")])
            ],
            tools=tools.definitions,
        )
        result = await Invocation(workflow, input=req).run()
        assert result.state.status == "completed"
        final_resp = result.outputs["turn2"]
        assert isinstance(final_resp, LLMResponse)
        assert final_resp.text == "Tokyo is 24C (clear v2, 40% humidity)."
        print(f"[workflow] {final_resp.text}")


if __name__ == "__main__":
    asyncio.run(main())
