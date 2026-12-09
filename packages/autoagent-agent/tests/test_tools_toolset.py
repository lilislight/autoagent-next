"""Unit tests for pure ToolSet collection behavior."""

from __future__ import annotations

import pytest

from autoagent.agent.models import (
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.tools import FunctionTool, ToolPolicy, ToolPolicyLike, ToolSet


class _CustomTool:
    """Minimal standalone Tool implementation not inheriting FunctionTool."""

    def __init__(self, name: str, description: str = "custom") -> None:
        self.policy: ToolPolicyLike | None = None
        self._definition = LLMToolDefinition(
            name=name,
            description=description,
            parameters={"type": "object", "properties": {}},
        )

    @property
    def definition(self) -> LLMToolDefinition:
        return self._definition.model_copy(deep=True)

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
        return LLMToolResult(
            call_id=call.call_id,
            name=self._definition.name,
            content=(TextContent(text="custom-ok"),),
            is_error=False,
        )


def _alpha(x: int) -> int:
    return x


def _beta(y: str) -> str:
    return y


def test_toolset_registration_lookup_iteration_and_pure_boundaries() -> None:
    custom = _CustomTool("remote_op")
    tools = ToolSet([_alpha, custom])

    assert len(tools) == 2
    assert "_alpha" in tools and "remote_op" in tools and "missing" not in tools
    assert list(tools) == ["_alpha", "remote_op"]
    assert list(tools.keys()) == ["_alpha", "remote_op"]
    assert tools["remote_op"] is custom
    assert isinstance(tools["_alpha"], FunctionTool)
    assert tools.get("missing") is None
    assert tools.get("missing", "fallback") == "fallback"
    assert [d.name for d in tools.definitions] == ["_alpha", "remote_op"]

    # ToolSet has no execution or permission responsibilities.
    for forbidden in (
        "ainvoke",
        "invoke",
        "check",
        "acheck",
        "check_permission",
        "policy",
    ):
        assert not hasattr(tools, forbidden)


def test_toolset_duplicate_add_replace_remove_and_isolation() -> None:
    tools = ToolSet([_alpha])

    with pytest.raises(ValueError, match="Duplicate tool name"):
        tools.add(_alpha)

    with pytest.raises(KeyError):
        tools.replace(_beta)

    with pytest.raises(KeyError):
        tools.remove("nonexistent")

    # Independent ToolSets may register the same tool name without interfering.
    other = ToolSet([_alpha])
    tools["_alpha"].policy = ToolPolicy(default="deny")
    assert other["_alpha"].policy is None

    # Explicit replace swaps the tool and updates definitions immediately.
    replacement = FunctionTool(_beta, name="_alpha", description="replaced")
    tools.replace(replacement)
    assert tools["_alpha"] is replacement
    assert tools.definitions[0].description == "replaced"

    # Remove updates membership, len, and definitions.
    removed = tools.remove("_alpha")
    assert removed is replacement
    assert len(tools) == 0
    assert tools.definitions == ()

    # Re-adding after remove succeeds.
    tools.add(_beta)
    assert "_beta" in tools and [d.name for d in tools.definitions] == ["_beta"]


def test_toolset_rejects_invalid_items_and_detaches_definitions() -> None:
    with pytest.raises(TypeError):
        ToolSet(["not-a-tool"])  # type: ignore[list-item]

    tools = ToolSet([_CustomTool("c1")])
    defs = tools.definitions
    defs[0].parameters["mutated"] = True
    assert "mutated" not in tools.definitions[0].parameters
