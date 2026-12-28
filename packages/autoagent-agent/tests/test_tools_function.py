"""Unit tests for Tool Protocol, FunctionTool, and @tool."""

import asyncio
import enum
import json
import subprocess
import sys
import threading
from typing import Literal

import pytest
from pydantic import BaseModel

from autoagent.agent.models import (
    ImageContent,
    LLMToolCall,
    TextContent,
)
from autoagent.agent.tools import FunctionTool, tool


class _Unit(enum.Enum):
    CELSIUS = "c"
    FAHRENHEIT = "f"


class _Query(BaseModel):
    city: str
    days: int = 1


class _Forecast(BaseModel):
    city: str
    temp: int


def test_tool_definition_generation_and_overrides() -> None:
    @tool
    def lookup(
        query: _Query,
        unit: _Unit = _Unit.CELSIUS,
        *,
        mode: Literal["brief", "full"] = "brief",
        tag=None,
        labels: list[str] | None = None,
        meta: dict[str, int] | None = None,
    ) -> str:
        """Look up weather forecast."""
        return f"{query.city}:{unit.value}:{mode}:{tag}:{labels}:{meta}"

    defn = lookup.definition
    assert defn is lookup.definition
    assert defn.name == "lookup"
    assert defn.description == "Look up weather forecast."
    props = defn.parameters["properties"]
    assert isinstance(props, dict)
    assert set(props) == {"query", "unit", "mode", "tag", "labels", "meta"}
    assert defn.parameters.get("required") == ["query"]
    assert "$defs" in defn.parameters
    assert defn.parameters["additionalProperties"] is False
    assert "additionalProperties" not in defn.parameters["$defs"]["_Query"]

    async def ping() -> str:
        return "pong"

    ping_tool = FunctionTool(ping)
    assert ping_tool.definition.name == "ping"
    assert ping_tool.definition.description is None
    assert ping_tool.definition.parameters["properties"] == {}

    renamed = FunctionTool(ping, name="health_check", description="Check liveness.")
    assert renamed.definition.name == "health_check"
    assert renamed.definition.description == "Check liveness."


async def test_argument_validation_execution_sync_async_methods_and_closures() -> None:
    caller_thread = threading.get_ident()
    observed: dict[str, object] = {}

    @tool
    def inspect_args(
        query: _Query,
        count: int,
        unit: _Unit = _Unit.CELSIUS,
        *,
        flag: bool = False,
    ) -> dict[str, object]:
        observed["thread"] = threading.get_ident()
        observed["query_type"] = type(query)
        observed["unit_type"] = type(unit)
        return {
            "city": query.city,
            "days": query.days,
            "count": count,
            "unit": unit.value,
            "flag": flag,
        }

    res = await inspect_args.ainvoke(
        LLMToolCall(
            call_id="c1",
            name="inspect_args",
            # "3" coerces to int; unit defaults to CELSIUS; query becomes _Query model.
            arguments='{"query": {"city": "Tokyo"}, "count": "3", "flag": true}',
        )
    )
    assert res.is_error is False
    assert res.call_id == "c1" and res.name == "inspect_args"
    assert observed == {
        "thread": caller_thread,
        "query_type": _Query,
        "unit_type": _Unit,
    }
    assert isinstance(res.content[0], TextContent)
    assert json.loads(res.content[0].text) == {
        "city": "Tokyo",
        "days": 1,
        "count": 3,
        "unit": "c",
        "flag": True,
    }

    # Zero-arg async function
    @tool
    async def no_args() -> str:
        await asyncio.sleep(0)
        return "ready"

    res_empty = await no_args.ainvoke(
        LLMToolCall(call_id="c2", name="no_args", arguments="{}")
    )
    assert res_empty.is_error is False
    assert res_empty.content == [TextContent(text="ready")]

    # Bound method & closure with external state
    class _Counter:
        def __init__(self, prefix: str) -> None:
            self._prefix = prefix

        async def label(self, item: str) -> str:
            await asyncio.sleep(0)
            return f"{self._prefix}:{item}"

    bound_tool = FunctionTool(_Counter("svc").label)
    res_bound = await bound_tool.ainvoke(
        LLMToolCall(call_id="c3", name="label", arguments='{"item": "ok"}')
    )
    assert res_bound.content == [TextContent(text="svc:ok")]

    factor = 10

    def scale(value: int) -> int:
        return value * factor

    closure_tool = FunctionTool(scale)
    res_closure = await closure_tool.ainvoke(
        LLMToolCall(call_id="c4", name="scale", arguments='{"value": 4}')
    )
    assert res_closure.content == [TextContent(text="40")]


async def test_result_conversions_and_call_metadata() -> None:
    img = ImageContent(data="aW1n", mime_type="image/png", native={"origin": "tool"})
    txt = TextContent(text="caption", native={"idx": 0})

    cases: list[tuple[object, list[object]]] = [
        ("plain text", [TextContent(text="plain text")]),
        (7, [TextContent(text="7")]),
        (2.5, [TextContent(text="2.5")]),
        (True, [TextContent(text="true")]),
        (None, [TextContent(text="null")]),
        ([], [TextContent(text="[]")]),
        ([1, "a"], [TextContent(text='[1, "a"]')]),
        ({"ok": True}, [TextContent(text='{"ok": true}')]),
        (
            _Forecast(city="Paris", temp=18),
            [TextContent(text='{"city":"Paris","temp":18}')],
        ),
        (img, [img]),
        ([txt, img], [txt, img]),
    ]

    for idx, (return_value, expected_content) in enumerate(cases):

        def _make_fn(val: object) -> object:
            def fn() -> object:
                return val

            return fn

        t = FunctionTool(_make_fn(return_value), name=f"case_{idx}")  # type: ignore[arg-type]
        result = await t.ainvoke(
            LLMToolCall(call_id=f"call_{idx}", name=f"case_{idx}", arguments="{}")
        )
        assert result.is_error is False
        assert result.call_id == f"call_{idx}"
        assert result.name == f"case_{idx}"
        assert result.content == expected_content


async def test_error_handling_cancellation_and_construction_errors() -> None:
    executed = 0

    @tool
    def add(a: int, b: int) -> int:
        nonlocal executed
        executed += 1
        return a + b

    bad_calls = [
        "{not-json",
        "[1, 2]",
        '{"a": 1}',  # missing b
        '{"a": 1, "b": 2, "extra": 3}',  # extra="forbid"
        '{"a": "not-an-int", "b": 2}',  # type mismatch
    ]
    for idx, raw_args in enumerate(bad_calls):
        res = await add.ainvoke(
            LLMToolCall(call_id=f"bad_{idx}", name="add", arguments=raw_args)
        )
        assert res.is_error is True
        assert res.call_id == f"bad_{idx}" and res.name == "add"
        assert isinstance(res.content[0], TextContent)
        assert "Traceback" not in res.content[0].text
    assert executed == 0

    # Ordinary runtime exception becomes is_error=True without traceback.
    @tool
    def explode() -> str:
        raise RuntimeError("upstream unavailable")

    res_err = await explode.ainvoke(
        LLMToolCall(call_id="c_err", name="explode", arguments="{}")
    )
    assert res_err.is_error is True
    assert isinstance(res_err.content[0], TextContent)
    assert "RuntimeError" in res_err.content[0].text
    assert "upstream unavailable" in res_err.content[0].text
    assert "Traceback" not in res_err.content[0].text

    # Unconvertible return values become is_error=True (no default=str fallback).
    for idx, bad_val in enumerate(
        (object(), [TextContent(text="a"), "plain"], float("nan"))
    ):

        def _make_bad_fn(val: object) -> object:
            def ret_bad() -> object:
                return val

            return ret_bad

        bad_tool = FunctionTool(_make_bad_fn(bad_val), name=f"bad_ret_{idx}")  # type: ignore[arg-type]
        res_conv = await bad_tool.ainvoke(
            LLMToolCall(call_id=f"conv_{idx}", name=f"bad_ret_{idx}", arguments="{}")
        )
        assert res_conv.is_error is True

    # Task cancellation (BaseException) propagates naturally.
    started = asyncio.Event()

    @tool
    async def wait_forever() -> str:
        started.set()
        await asyncio.Future()
        return "unreachable"

    task = asyncio.create_task(
        wait_forever.ainvoke(
            LLMToolCall(call_id="c_cancel", name="wait_forever", arguments="{}")
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Unsupported signatures and non-callables fail immediately at construction time.
    def pos_only(a: int, /, b: int) -> int:
        return a + b

    def var_pos(*args: int) -> int:
        return sum(args)

    def var_kw(**kwargs: int) -> int:
        return sum(kwargs.values())

    for bad_fn in (pos_only, var_pos, var_kw, "not-callable"):
        with pytest.raises(TypeError):
            FunctionTool(bad_fn)  # type: ignore[arg-type]


async def test_concurrent_async_invocations() -> None:
    @tool
    async def echo(value: str, delay: float = 0.0) -> str:
        await asyncio.sleep(delay)
        return f"echo:{value}"

    results = await asyncio.gather(
        echo.ainvoke(
            LLMToolCall(
                call_id="1", name="echo", arguments='{"value":"a","delay":0.01}'
            )
        ),
        echo.ainvoke(
            LLMToolCall(call_id="2", name="echo", arguments='{"value":"b","delay":0.0}')
        ),
        echo.ainvoke(
            LLMToolCall(
                call_id="3", name="echo", arguments='{"value":"c","delay":0.005}'
            )
        ),
    )
    assert [
        (r.call_id, r.content[0].text)
        for r in results
        if isinstance(r.content[0], TextContent)
    ] == [("1", "echo:a"), ("2", "echo:b"), ("3", "echo:c")]


def test_tools_import_isolation() -> None:
    script = """
import sys
import autoagent.agent as agent

assert "autoagent.agent.tools" not in sys.modules
import autoagent.agent.models as models
assert "autoagent.agent.tools" not in sys.modules
import autoagent.agent.tools as tools
assert set(tools.__all__) == {
    "FunctionTool",
    "OperationResolver",
    "PolicyContext",
    "PolicyResult",
    "Tool",
    "ToolAction",
    "ToolDecision",
    "ToolOperation",
    "ToolPolicy",
    "ToolSet",
    "evaluate_tool_policy",
    "tool",
}
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
