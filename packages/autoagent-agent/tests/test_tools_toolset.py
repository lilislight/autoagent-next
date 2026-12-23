"""Unit tests for ToolSet collection, grouping, composition, and dynamic lookup."""

import itertools
import json
from typing import Any

import pytest

from autoagent.agent.models import (
    LLMMessage,
    LLMRequest,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.tools import (
    FunctionTool,
    OperationResolver,
    ToolPolicy,
    ToolSet,
    tool,
)


class _CustomTool:
    """Plain class satisfying Tool Protocol without inheriting FunctionTool."""

    def __init__(self, name: str, reply: str) -> None:
        self._definition = LLMToolDefinition(
            name=name,
            description=f"Custom tool {name}",
            parameters={"type": "object", "properties": {}},
        )
        self._reply = reply
        self.policies: list[ToolPolicy] = []
        self.default_policy: ToolPolicy | None = None
        self.operation_resolver: OperationResolver | None = None

    @property
    def definition(self) -> LLMToolDefinition:
        return self._definition

    def parse_arguments(self, call: LLMToolCall) -> dict[str, Any]:
        raw = json.loads(call.arguments)
        if not isinstance(raw, dict):
            raise ValueError("Expected JSON object")  # noqa: TRY004
        return raw

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
        return LLMToolResult(
            call_id=call.call_id,
            name=call.name,
            content=[TextContent(text=self._reply)],
            is_error=False,
        )


def test_toolset_basic_operations_order_definitions_and_protocol_tools() -> None:
    empty = ToolSet()
    assert len(empty) == 0
    assert list(empty) == []
    assert empty.definitions == []
    assert empty.get("missing") is None
    with pytest.raises(KeyError):
        empty.remove("missing")

    @tool
    def alpha(x: int) -> int:
        return x

    custom = _CustomTool("beta", "ok")

    # Supports arbitrary Iterable[Tool], including single-pass generators.
    ts = ToolSet(item for item in (alpha, custom))
    assert len(ts) == 2
    assert list(ts) == [alpha, custom]
    assert ts.get("alpha") is alpha
    assert ts.get("beta") is custom
    assert ts.get("gamma") is None

    defs_before = ts.definitions
    assert defs_before == [alpha.definition, custom.definition]
    assert defs_before[0] is alpha.definition
    assert defs_before[1] is custom.definition
    assert ts.definitions is not defs_before

    ts.remove("alpha")
    assert len(ts) == 1
    assert ts.get("alpha") is None
    assert list(ts) == [custom]
    # Earlier definitions list is detached from subsequent ToolSet mutations.
    assert [d.name for d in defs_before] == ["alpha", "beta"]
    assert [d.name for d in ts.definitions] == ["beta"]


def test_toolset_duplicate_name_rejection_and_explicit_replacement() -> None:
    @tool
    def ping() -> str:
        return "v1"

    ping_v2 = FunctionTool(lambda: "v2", name="ping")

    # Duplicate at construction (same name or same instance) raises ValueError.
    with pytest.raises(ValueError, match="ping"):
        ToolSet([ping, ping])
    with pytest.raises(ValueError, match="ping"):
        ToolSet([ping, ping_v2])

    ts = ToolSet([ping])
    with pytest.raises(ValueError, match="ping"):
        ts.add(ping)
    with pytest.raises(ValueError, match="ping"):
        ts.add(ping_v2)
    # Original tool remains untouched after rejected add.
    assert ts.get("ping") is ping

    # Separate ToolSets may hold tools with the same name independently.
    other = ToolSet([ping_v2])
    assert other.get("ping") is ping_v2
    assert ts.get("ping") is ping

    # Explicit remove then add replaces the tool.
    ts.remove("ping")
    ts.add(ping_v2)
    assert ts.get("ping") is ping_v2


async def test_toolset_grouping_composition_and_dynamic_lookup() -> None:
    @tool
    def read_file(path: str) -> str:
        return f"read:{path}"

    @tool
    def write_file(path: str) -> str:
        return f"write:{path}"

    @tool
    def search_web(q: str) -> str:
        return f"search:{q}"

    fs_group = ToolSet([read_file, write_file])
    search_group = ToolSet([search_web])

    combined_unpack = ToolSet([*fs_group, *search_group])
    combined_chain = ToolSet(itertools.chain(fs_group, search_group))
    assert list(combined_unpack) == [read_file, write_file, search_web]
    assert list(combined_chain) == [read_file, write_file, search_web]
    assert combined_unpack.get("read_file") is read_file

    # Conflict during composition raises ValueError.
    conflict_group = ToolSet([_CustomTool("search_web", "alt")])
    with pytest.raises(ValueError, match="search_web"):
        ToolSet([*search_group, *conflict_group])

    # Composed ToolSet membership is independent of later mutations to source groups.
    fs_group.remove("write_file")
    assert combined_unpack.get("write_file") is write_file
    assert fs_group.get("write_file") is None

    # Dynamic modification after building LLMRequest:
    # existing request.tools is unchanged, while get() and new definitions see live state.
    req = LLMRequest(
        model="demo",
        input=[LLMMessage(role="user", content=[TextContent(text="go")])],
        tools=combined_unpack.definitions,
    )
    grabbed = combined_unpack.get("search_web")
    assert grabbed is search_web

    alt_search = _CustomTool("search_web", "v2-search")
    combined_unpack.remove("search_web")
    assert combined_unpack.get("search_web") is None
    assert [d.name for d in req.tools] == ["read_file", "write_file", "search_web"]
    assert [d.name for d in combined_unpack.definitions] == ["read_file", "write_file"]

    # Already-fetched Tool reference stays valid and executable after removal.
    res_old = await grabbed.ainvoke(
        LLMToolCall(call_id="c1", name="search_web", arguments='{"q": "hi"}')
    )
    assert res_old.content == [TextContent(text="search:hi")]

    # Re-registering under the same name routes subsequent lookups to the new implementation.
    combined_unpack.add(alt_search)
    selected = combined_unpack.get("search_web")
    assert selected is alt_search
    res_new = await selected.ainvoke(
        LLMToolCall(call_id="c2", name="search_web", arguments="{}")
    )
    assert res_new.content == [TextContent(text="v2-search")]
