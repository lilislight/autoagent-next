"""Offline streaming Agent, approval and history handoff across two turns."""

import asyncio
import json

import httpx

from autoagent.agent.models import LLMStreamDelta
from autoagent.agent.orchestration import (
    AgentDeps,
    ToolApprovalResponse,
    agent_initial_context,
    build_agent_workflow,
    extract_agent_history,
)
from autoagent.agent.providers import HTTPLLMProvider
from autoagent.agent.providers.adapters import ChatCompletionsAdapter
from autoagent.agent.tools import FunctionTool, ToolDecision, ToolSet
from autoagent.core import Invocation, UserEvent, WorkflowCompiler


def double(value: int) -> int:
    """Double a number."""
    return value * 2


def offline(request: httpx.Request) -> httpx.Response:
    messages = json.loads(request.content)["messages"]
    last = messages[-1]
    if last["role"] == "tool":
        delta = {"content": f"The result is {last['content']}."}
    elif len(messages) > 1:
        delta = {"content": "We doubled 21."}
    else:
        delta = {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "double-1",
                    "type": "function",
                    "function": {"name": "double", "arguments": '{"value":21}'},
                }
            ]
        }
    reason = "tool_calls" if "tool_calls" in delta else "stop"
    event = {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n",
    )


def display(event: UserEvent) -> None:
    if event.type == "agent.approval.requested":
        call = event.data["request"].call
        print("Approval requested:", call.name, call.arguments)
    if isinstance(event.data, LLMStreamDelta) and event.data.kind == "text":
        print(event.data.delta, end="", flush=True)
    if event.type == "agent.completed":
        print(f" ({event.data.steps} model calls)")


async def main() -> None:
    ir = WorkflowCompiler().compile(build_agent_workflow(user_events=True))
    tool = FunctionTool(double, default_policy=lambda ctx: ToolDecision(action="ask"))
    async with httpx.AsyncClient(
        base_url="https://offline.test/", transport=httpx.MockTransport(offline)
    ) as client:
        provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=client)
        deps = AgentDeps(provider, "offline", tools=ToolSet([tool]))
        first = Invocation(
            ir, input="Double 21.", bindings={"agent": deps}, user_event_handler=display
        )
        parked = await first.run()
        [sid] = parked.state.suspensions
        done = await first.resume({sid: ToolApprovalResponse(approved=True)})
        history, usage = extract_agent_history(done.context)
        second = Invocation(
            ir,
            input="What did we do?",
            context=agent_initial_context(
                history=history,
                last_usage=usage,
                token_anchor=done.context["agent_state"].token_anchor,
            ),
            bindings={"agent": deps},
            user_event_handler=display,
        )
        result = await second.run()
        if result.errors:
            raise RuntimeError(result.errors)


if __name__ == "__main__":
    asyncio.run(main())
