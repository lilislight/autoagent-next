"""Offline Core Workflow example combining ToolSet, FunctionTool, ToolPolicy, and HTTPLLMProvider."""

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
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
from autoagent.agent.tools import (
    FunctionTool,
    PolicyContext,
    ToolDecision,
    ToolOperation,
    ToolSet,
    evaluate_tool_policy,
    tool,
)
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

    # 3. Real Core Workflow with independent ToolPolicy evaluation and Condition branching
    @dataclass
    class PolicyCheck:
        call: LLMToolCall
        decision: ToolDecision

    def write_note(title: str, body: str) -> str:
        """Write a note."""
        return f"saved:{title}"

    def resolve_note(
        args: dict[str, Any], ctx: Mapping[str, Any]
    ) -> list[ToolOperation]:
        return [ToolOperation(action="note.write", resource=args["title"])]

    def deny_secret(ctx: PolicyContext) -> ToolDecision | None:
        if any(op.resource == "secret" for op in ctx.operations):
            return ToolDecision(action="deny", reason="Secret note protected")
        return None

    def default_ask(ctx: PolicyContext) -> ToolDecision:
        return ToolDecision(action="ask", reason="Approval required by default")

    note_tool = FunctionTool(
        write_note,
        policies=[deny_secret],
        operation_resolver=resolve_note,
    )
    policy_tools = ToolSet([note_tool])

    async def run_policy_demo(title: str) -> str:
        def policy_mock_server(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            tool_msgs = [m for m in body["messages"] if m.get("role") == "tool"]
            if not tool_msgs:
                return httpx.Response(
                    200,
                    json={
                        "id": "cmpl-pol-demo-1",
                        "model": body["model"],
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_note_1",
                                            "type": "function",
                                            "function": {
                                                "name": "write_note",
                                                "arguments": json.dumps(
                                                    {"title": title, "body": "demo"}
                                                ),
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
                    "id": "cmpl-pol-demo-2",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": tool_msgs[0]["content"],
                            },
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        async def check_policy(response: LLMResponse) -> PolicyCheck:
            call = response.tool_calls[0]
            selected = policy_tools.get(call.name)
            assert selected is not None
            decision = await evaluate_tool_policy(
                selected,
                call,
                context={"role": "editor"},
                default_policy=default_ask,
            )
            return PolicyCheck(call=call, decision=decision)

        async def run_allowed(check: PolicyCheck) -> LLMToolResult:
            selected = policy_tools.get(check.call.name)
            assert selected is not None
            return await selected.ainvoke(check.call)

        def block_call(check: PolicyCheck) -> LLMToolResult:
            return LLMToolResult(
                call_id=check.call.call_id,
                name=check.call.name,
                content=[
                    TextContent(text=f"{check.decision.action}:{check.decision.reason}")
                ],
                is_error=True,
            )

        def build_turn2(ctx: InputMappingContext) -> LLMRequest:
            turn1_resp = ctx.incoming["turn1_resp"]
            tool_res = ctx.incoming.get("allow_res") or ctx.incoming.get("blocked_res")
            assert isinstance(turn1_resp, LLMResponse)
            assert isinstance(tool_res, LLMToolResult)
            return LLMRequest(
                model=turn1_resp.model,
                input=[
                    LLMMessage(
                        role="user", content=[TextContent(text=f"Write {title}")]
                    ),
                    *turn1_resp.output,
                    tool_res,
                ],
                tools=policy_tools.definitions,
            )

        async with httpx.AsyncClient(
            base_url="https://api.openai.com/v1/",
            transport=httpx.MockTransport(policy_mock_server),
        ) as client:
            provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=client)
            flow = Workflow(
                id="tools-policy-example",
                nodes=(
                    Node("turn1", Operator("llm_1", provider.ainvoke)),
                    Node("policy", Operator("policy_check", check_policy)),
                    Node("exec_allow", Operator("exec_allow", run_allowed)),
                    Node("handle_blocked", Operator("handle_blocked", block_call)),
                    Node(
                        "turn2",
                        Operator("llm_2", provider.ainvoke),
                        input_mapping=build_turn2,
                    ),
                ),
                edges=(
                    Edge("e_pol", "turn1", "policy"),
                    Edge(
                        "e_allow",
                        "policy",
                        "exec_allow",
                        condition=lambda c: c.output.decision.action == "allow",
                    ),
                    Edge(
                        "e_block",
                        "policy",
                        "handle_blocked",
                        condition=lambda c: c.output.decision.action != "allow",
                    ),
                    Edge("turn1_resp", "turn1", "turn2"),
                    Edge("allow_res", "exec_allow", "turn2"),
                    Edge("blocked_res", "handle_blocked", "turn2"),
                ),
            )
            req = LLMRequest(
                model="gpt-4.1-mini",
                input=[
                    LLMMessage(
                        role="user", content=[TextContent(text=f"Write {title}")]
                    )
                ],
                tools=policy_tools.definitions,
            )
            res = await Invocation(flow, input=req).run()
            assert res.state.status == "completed"
            out = res.outputs["turn2"]
            assert isinstance(out, LLMResponse)
            return out.text

    ask_out = await run_policy_demo("meeting")
    assert ask_out == "ask:Approval required by default"
    print(f"[policy-default] {ask_out}")

    # Dynamically bind an editor allow policy; deny_secret still wins for "secret".
    note_tool.policies.append(
        lambda ctx: (
            ToolDecision(action="allow")
            if ctx.context.get("role") == "editor"
            else None
        )
    )
    allow_out = await run_policy_demo("meeting")
    assert allow_out == "saved:meeting"
    print(f"[policy-allow] {allow_out}")

    deny_out = await run_policy_demo("secret")
    assert deny_out == "deny:Secret note protected"
    print(f"[policy-deny] {deny_out}")


if __name__ == "__main__":
    asyncio.run(main())
