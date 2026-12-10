"""Cross-package Core + Provider + Tool integration tests for Phase 3.1."""

import json
from typing import Any

import httpx
from pydantic import BaseModel

from autoagent.agent.models import (
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMToolCall,
    TextContent,
)
from autoagent.agent.providers import HTTPLLMProvider
from autoagent.agent.providers.adapters import ChatCompletionsAdapter
from autoagent.agent.tools import tool
from autoagent.core import (
    ConditionContext,
    Edge,
    InputMappingContext,
    Invocation,
    Node,
    Operator,
    Workflow,
)


class _CityWeather(BaseModel):
    city: str
    temp_c: int
    condition: str


async def test_tool_ainvoke_with_provider_in_real_core_workflow() -> None:
    @tool
    async def get_weather(city: str, unit: str = "C") -> _CityWeather:
        """Fetch weather for a city."""
        temps = {"Tokyo": 22, "Paris": 18}
        return _CityWeather(city=city, temp_c=temps[city], condition=f"clear-{unit}")

    captured_bodies: list[dict[str, Any]] = []

    def mock_server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured_bodies.append(body)
        tool_msgs = [m for m in body["messages"] if m.get("role") == "tool"]
        if not tool_msgs:
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-tool-1",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_weather_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_weather",
                                            "arguments": '{"city": "Tokyo"}',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                },
            )
        weather = json.loads(tool_msgs[0]["content"])
        return httpx.Response(
            200,
            json={
                "id": "cmpl-tool-2",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": f"{weather['city']} is {weather['temp_c']}C ({weather['condition']}).",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 40,
                    "completion_tokens": 10,
                    "total_tokens": 50,
                },
            },
        )

    def extract_tool_call(response: LLMResponse) -> LLMToolCall:
        assert isinstance(response, LLMResponse)
        return response.tool_calls[0]

    def build_turn2_request(ctx: InputMappingContext) -> LLMRequest:
        turn1_resp = ctx.incoming["turn1_resp"]
        tool_res = ctx.incoming["tool_result"]
        return LLMRequest.model_validate(
            {
                "model": turn1_resp.model,
                "instructions": initial_req.instructions,
                "input": [
                    *(item.model_dump() for item in initial_req.input),
                    *(item.model_dump() for item in turn1_resp.output),
                    tool_res.model_dump(),
                ],
                "tools": [get_weather.definition],
            }
        )

    def has_tool_calls(ctx: ConditionContext) -> bool:
        return ctx.output.finish_reason == "tool_calls"

    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(mock_server),
    ) as client:
        provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=client)

        workflow = Workflow(
            id="tool-provider-core-flow",
            nodes=(
                Node("turn1", Operator("llm1", provider.ainvoke)),
                Node("pick_call", Operator("pick", extract_tool_call)),
                # Real Tool.ainvoke wired directly as Core Operator handler!
                Node("run_tool", Operator("get_weather", get_weather.ainvoke)),
                Node(
                    "turn2",
                    Operator("llm2", provider.ainvoke),
                    input_mapping=build_turn2_request,
                ),
            ),
            edges=(
                Edge("e1", "turn1", "pick_call", condition=has_tool_calls),
                Edge("e2", "pick_call", "run_tool"),
                Edge("turn1_resp", "turn1", "turn2"),
                Edge("tool_result", "run_tool", "turn2"),
            ),
        )

        initial_req = LLMRequest(
            model="gpt-4.1-mini",
            instructions="Use get_weather when asked about weather.",
            input=[
                LLMMessage(role="user", content=[TextContent(text="Weather in Tokyo?")])
            ],
            tools=[get_weather.definition],
        )
        result = await Invocation(workflow, input=initial_req).run()

    assert result.state.status == "completed"
    final_resp = result.outputs["turn2"]
    assert isinstance(final_resp, LLMResponse)
    assert final_resp.text == "Tokyo is 22C (clear-C)."

    # Turn 1 sent the real FunctionTool schema; Turn 2 sent the real Tool execution output.
    assert captured_bodies[0]["tools"][0]["function"]["name"] == "get_weather"
    assert (
        captured_bodies[0]["tools"][0]["function"]["parameters"]
        == get_weather.definition.parameters
    )
    assert captured_bodies[1]["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "call_weather_1",
        "content": '{"city":"Tokyo","temp_c":22,"condition":"clear-C"}',
    }
