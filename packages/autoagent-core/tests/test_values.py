"""Arbitrary native Python business objects and Context/Patch protocol boundaries."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

import pytest

from autoagent.core import (
    ContextPatch,
    ContractError,
    Edge,
    InputMappingContext,
    Invocation,
    Node,
    Operator,
    OutputBindingContext,
    Workflow,
)


class Color(Enum):
    RED = "red"


@dataclass
class CustomRecord:
    label: str
    tags: frozenset[str]


class ArbitraryObject:
    def __init__(self, marker: int) -> None:
        self.marker = marker


def _passthrough(value: Any) -> Any:
    return value


def _cyclic_dict() -> dict[str, Any]:
    d: dict[str, Any] = {"name": "cycle"}
    d["self"] = d
    return d


@pytest.mark.parametrize(
    "value",
    [
        (1, "two", 3.0),
        {1, 2, 3},
        b"binary-bytes",
        Decimal("12.34"),
        datetime(2026, 12, 10, 10, 30),
        UUID(int=42),
        Color.RED,
        CustomRecord("item", frozenset({"a", "b"})),
        ArbitraryObject(99),
        {1: "non-str-key", ("a", 2): b"ok"},
        float("inf"),
        float("-inf"),
        float("nan"),
        _cyclic_dict(),
        lambda x: x + 1,
    ],
)
async def test_arbitrary_python_objects_execute_and_preserve_identity(
    value: Any,
) -> None:
    seen_in_op: list[Any] = []
    seen_in_ctx: list[Any] = []

    def op_a(v: Any) -> Any:
        seen_in_op.append(v)
        return v

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"stored": ctx.output})

    def map_b(ctx: InputMappingContext) -> Any:
        seen_in_ctx.append(ctx.context["stored"])
        return ctx.incoming["ab"]

    wf = Workflow(
        "arbitrary",
        (
            Node("a", Operator("a", op_a), output_binding=bind),
            Node("b", Operator("b", _passthrough), input_mapping=map_b),
        ),
        (Edge("ab", "a", "b"),),
    )
    result = await Invocation(wf, input=value, context={"init": value}).run()
    assert result.state.status == "completed", result.errors
    assert seen_in_op[0] is value
    assert seen_in_ctx[0] is value
    assert result.outputs["b"] is value
    if isinstance(value, float) and math.isnan(value):
        assert math.isnan(result.outputs["b"])


def test_initial_context_still_enforces_mapping_and_top_level_str_keys() -> None:
    wf = Workflow("ctx", (Node("a", Operator("a", _passthrough)),), ())
    with pytest.raises(ContractError, match="mapping"):
        Invocation(wf, input=1, context=[("k", 1)])  # type: ignore[arg-type]
    with pytest.raises(ContractError, match="strings"):
        Invocation(wf, input=1, context={1: "bad"})  # type: ignore[dict-item]
