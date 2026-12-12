"""Define, select, evaluate and invoke a tool without agent orchestration."""

import asyncio

from autoagent.agent.models import LLMToolCall
from autoagent.agent.tools import (
    ToolDecision,
    ToolSet,
    evaluate_tool_policy,
    tool,
)


@tool
def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


async def main() -> None:
    tools = ToolSet([multiply])
    print([definition.name for definition in tools.definitions])
    call = LLMToolCall(
        call_id="demo", name="multiply", arguments='{"a": 6, "b": 7}'
    )
    selected = tools.get(call.name)
    assert selected is not None
    decision = await evaluate_tool_policy(
        selected, call, default_policy=lambda ctx: ToolDecision(action="allow")
    )
    if decision.action == "allow":
        result = await selected.ainvoke(call)
        print(result.model_dump_json())


if __name__ == "__main__":
    asyncio.run(main())
