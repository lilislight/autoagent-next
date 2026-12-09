"""Pure ToolSet collection example: registration, custom Tools, mutation, lookup."""

from __future__ import annotations

import asyncio
import json

from autoagent.agent.models import (
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.tools import ToolPolicyLike, ToolSet


class FakeRemoteWeatherTool:
    """Independent Tool implementation (does NOT inherit FunctionTool)."""

    def __init__(self, *, unit: str = "C") -> None:
        self._unit = unit
        self.policy: ToolPolicyLike | None = None
        self._definition = LLMToolDefinition(
            name="remote_weather",
            description="Fetch weather from a remote service.",
            parameters={
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
                "additionalProperties": False,
            },
        )

    @property
    def definition(self) -> LLMToolDefinition:
        return self._definition.model_copy(deep=True)

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
        args = json.loads(call.arguments)
        return LLMToolResult(
            call_id=call.call_id,
            name=self._definition.name,
            content=(TextContent(text=f"{args['city']}: 22{self._unit}"),),
            is_error=False,
        )


def ping(host: str) -> str:
    """Ping a host."""
    return f"pong:{host}"


def ping_v2(host: str) -> str:
    """Ping a host (v2)."""
    return f"pong-v2:{host}"


async def main() -> None:
    remote_c = FakeRemoteWeatherTool(unit="C")
    tools = ToolSet([ping, remote_c])

    # Lookup preserves custom Tool identity; plain functions become FunctionTool.
    assert tools["remote_weather"] is remote_c
    assert len(tools) == 2
    assert list(tools) == ["ping", "remote_weather"]
    assert not hasattr(tools, "ainvoke")
    assert not hasattr(tools, "check_permission")
    print("[initial]", [d.name for d in tools.definitions])

    # Duplicate registration fails.
    try:
        tools.add(FakeRemoteWeatherTool(unit="F"))
        raise AssertionError("Expected ValueError on duplicate tool name")
    except ValueError as exc:
        print("[duplicate-rejected]", exc)

    # Explicit replace swaps the registered tool and updates definitions immediately.
    remote_f = FakeRemoteWeatherTool(unit="F")
    tools.replace(remote_f)
    assert tools["remote_weather"] is remote_f
    res = await tools["remote_weather"].ainvoke(
        LLMToolCall(call_id="c1", name="remote_weather", arguments='{"city": "Tokyo"}')
    )
    assert res.content[0].text == "Tokyo: 22F"
    print("[after-replace]", res.content[0].text)

    # Remove updates length, membership, and exported definitions.
    removed = tools.remove("ping")
    assert removed.definition.name == "ping"
    assert "ping" not in tools and len(tools) == 1
    assert [d.name for d in tools.definitions] == ["remote_weather"]
    print("[after-remove]", [d.name for d in tools.definitions])

    # Re-adding under a previously removed name works cleanly.
    tools.add(ping_v2)
    assert "ping_v2" in tools and len(tools) == 2
    print("[after-add]", [d.name for d in tools.definitions])


if __name__ == "__main__":
    asyncio.run(main())
