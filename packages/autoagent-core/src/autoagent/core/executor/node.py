"""Prepare node inputs via InputMapping and finalize completed Maps."""

from __future__ import annotations

from collections.abc import Mapping
from time import perf_counter_ns
from types import MappingProxyType
from typing import Any

from .._event_recording import NodeTrace
from ..compiler.ir import NodeIR
from ..contract import UNSET
from ..errors import ContractError
from ..events import _NO_DATA
from ..workflow import AggregationContext, InputMappingContext
from .hooks import call_hook
from .unit import ExecutionFailure


def prepare_input(
    node: NodeIR,
    context: Mapping[str, Any],
    incoming: dict[str, Any],
    input_value: Any,
    trace: NodeTrace | None = None,
) -> Any:
    """Run InputMapping and enforce the Map list execution protocol."""
    mapping = node.definition.input_mapping
    ctx = InputMappingContext(
        context,
        MappingProxyType(incoming),
        None if input_value is UNSET else input_value,
    )
    started = perf_counter_ns() if trace is not None else None
    try:
        value = call_hook(mapping, ctx)
    except Exception as exc:
        failure = ExecutionFailure("input_mapping", exc)
        if trace is not None:
            trace.hook(
                "InputMapped",
                perf_counter_ns() - started,
                error=failure.info(trace.key),
            )
        raise failure from exc
    duration = perf_counter_ns() - started if trace is not None else None
    data = _NO_DATA
    try:
        if node.definition.map is not None and not isinstance(value, list):
            raise ExecutionFailure(
                "input_contract", ContractError("Map input must be a list.")
            )
        if trace is not None and trace.full:
            data = value
        return value
    finally:
        if duration is not None:
            trace.hook("InputMapped", duration, data=data)


def finish_map(
    node: NodeIR,
    prepared: list[Any],
    outputs: list[Any],
    context: Mapping[str, Any],
    trace: NodeTrace | None = None,
) -> Any:
    aggregate = node.definition.map.aggregate
    if aggregate is None:
        return outputs
    ctx = AggregationContext(context, tuple(prepared), tuple(outputs))
    started = perf_counter_ns() if trace is not None else None
    try:
        result = call_hook(aggregate, ctx)
    except Exception as exc:
        failure = ExecutionFailure("aggregation", exc)
        if trace is not None:
            trace.hook(
                "Aggregated", perf_counter_ns() - started, error=failure.info(trace.key)
            )
        raise failure from exc
    duration = perf_counter_ns() - started if trace is not None else None
    del ctx, prepared, outputs
    if trace is not None:
        trace.hook("Aggregated", duration, data=result if trace.full else _NO_DATA)
    return result
