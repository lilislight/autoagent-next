"""Cross-package Core + Provider + Tool / ToolSet integration tests."""

import json
from typing import Any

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
        assert isinstance(turn1_resp, LLMResponse)
        assert isinstance(tool_res, LLMToolResult)
        return LLMRequest(
            model=turn1_resp.model,
            instructions=initial_req.instructions,
            input=[*initial_req.input, *turn1_resp.output, tool_res],
            tools=[get_weather.definition],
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


async def test_toolset_definitions_and_dynamic_lookup_in_core_workflow() -> None:
    @tool
    def get_weather(city: str) -> str:
        """Fetch v1 weather."""
        return f"v1:{city}:22C"

    def get_weather_v2(city: str) -> str:
        """Fetch v2 weather."""
        return f"v2:{city}:24C"

    @tool
    def lookup_note(topic: str) -> str:
        """Read a note."""
        return f"note:{topic}"

    weather_group = ToolSet([get_weather])
    notes_group = ToolSet([lookup_note])
    tools = ToolSet([*weather_group, *notes_group])

    captured_bodies: list[dict[str, Any]] = []

    def mock_server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured_bodies.append(body)
        tool_msgs = [m for m in body["messages"] if m.get("role") == "tool"]
        if not tool_msgs:
            # Model invokes both advertised tools; meanwhile tools will change before execution.
            tools.remove("get_weather")
            tools.add(FunctionTool(get_weather_v2, name="get_weather"))
            tools.remove("lookup_note")
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-ts-1",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "c_weather",
                                        "type": "function",
                                        "function": {
                                            "name": "get_weather",
                                            "arguments": '{"city": "Tokyo"}',
                                        },
                                    },
                                    {
                                        "id": "c_note",
                                        "type": "function",
                                        "function": {
                                            "name": "lookup_note",
                                            "arguments": '{"topic": "trip"}',
                                        },
                                    },
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                },
            )
        summary = " | ".join(m["content"] for m in tool_msgs)
        return httpx.Response(
            200,
            json={
                "id": "cmpl-ts-2",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": summary},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async def execute_calls_from_current_toolset(
        response: LLMResponse,
    ) -> list[LLMToolResult]:
        results: list[LLMToolResult] = []
        for call in response.tool_calls:
            selected = tools.get(call.name)
            if selected is None:
                results.append(
                    LLMToolResult(
                        call_id=call.call_id,
                        name=call.name,
                        content=[TextContent(text=f"Tool not available: {call.name}")],
                        is_error=True,
                    )
                )
            else:
                results.append(await selected.ainvoke(call))
        return results

    def build_turn2(ctx: InputMappingContext) -> LLMRequest:
        turn1_resp = ctx.incoming["turn1_resp"]
        tool_results = ctx.incoming["tool_results"]
        return LLMRequest(
            model=turn1_resp.model,
            instructions=initial_req.instructions,
            input=[*initial_req.input, *turn1_resp.output, *tool_results],
            tools=tools.definitions,
        )

    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(mock_server),
    ) as client:
        provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=client)

        workflow = Workflow(
            id="toolset-dynamic-flow",
            nodes=(
                Node("turn1", Operator("llm1", provider.ainvoke)),
                Node(
                    "dispatch",
                    Operator("dispatch", execute_calls_from_current_toolset),
                ),
                Node(
                    "turn2",
                    Operator("llm2", provider.ainvoke),
                    input_mapping=build_turn2,
                ),
            ),
            edges=(
                Edge("e1", "turn1", "dispatch"),
                Edge("turn1_resp", "turn1", "turn2"),
                Edge("tool_results", "dispatch", "turn2"),
            ),
        )

        initial_req = LLMRequest(
            model="gpt-4.1-mini",
            instructions="Use available tools.",
            input=[
                LLMMessage(
                    role="user", content=[TextContent(text="Check Tokyo & note")]
                )
            ],
            tools=tools.definitions,
        )
        result = await Invocation(workflow, input=initial_req).run()

    assert result.state.status == "completed"
    final_resp = result.outputs["turn2"]
    assert isinstance(final_resp, LLMResponse)
    # get_weather resolved dynamically to v2; lookup_note was removed before execution.
    assert final_resp.text == "v2:Tokyo:24C | Tool not available: lookup_note"

    # Turn 1 advertised both tools; Turn 2 definitions reflect the live ToolSet (only v2 get_weather).
    assert [t["function"]["name"] for t in captured_bodies[0]["tools"]] == [
        "get_weather",
        "lookup_note",
    ]
    assert [t["function"]["name"] for t in captured_bodies[1]["tools"]] == [
        "get_weather"
    ]
    assert (
        captured_bodies[1]["tools"][0]["function"]["description"] == "Fetch v2 weather."
    )
