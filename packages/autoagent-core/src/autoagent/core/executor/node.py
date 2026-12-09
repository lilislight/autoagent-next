"""Take ownership of node inputs and finish completed Maps."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from time import monotonic_ns
from types import MappingProxyType
from typing import Any

from .._event_recording import NodeTrace
from ..compiler.ir import NodeIR
from ..contract import UNSET, ValueContract
from ..errors import ContractError
from ..events import _NO_DATA
from ..values import _FrozenList
from ..workflow import AggregationContext, InputMappingContext
from .hooks import call_hook
from .unit import ExecutionFailure


def prepare_input(
    node: NodeIR,
    context: Mapping[str, Any],
    incoming: dict[str, Any],
    input_value: Any,
    trace: NodeTrace | None = None,
    on_prepared: Callable[[Any, ExecutionFailure | None], None] | None = None,
) -> Any:
    """Return an owned input that can outlive incoming activation references."""
    contract = node.contract.input

    mapping = node.definition.input_mapping
    duration = None
    if mapping is not None:
        ctx = InputMappingContext(
            context,
            MappingProxyType(incoming),
            None if input_value is UNSET else input_value,
        )
        started = monotonic_ns() if trace is not None else None
        try:
            value = call_hook(
                mapping,
                ctx,
            )
        except Exception as exc:
            failure = ExecutionFailure("input_mapping", exc)
            if on_prepared is not None:
                on_prepared(UNSET, failure)
            if trace is not None:
                trace.hook(
                    "InputMapped",
                    monotonic_ns() - started,
                    error=failure.info(trace.key),
                )
            raise failure from exc
        if trace is not None:
            duration = monotonic_ns() - started
    elif incoming:
        value = next(iter(incoming.values()))
    else:
        # Unmapped entry inputs have already been validated.
        return input_value

    data = _NO_DATA
    capture_started = None
    try:
        if node.definition.map is None:
            prepared = contract.capture_hook_value(value)
        else:
            prepared = prepare_map(contract, value)
    except ContractError as exc:
        failure = ExecutionFailure("input_contract", exc)
        if on_prepared is not None:
            on_prepared(UNSET, failure)
        raise failure from exc
    else:
        if on_prepared is not None:
            on_prepared(prepared, None)
        if duration is not None and trace.full:
            capture_started = monotonic_ns()
            data = (
                prepared
                if node.definition.map is None
                else _FrozenList(prepared, typed=True)
            )
        return prepared
    finally:
        if duration is not None:
            trace.hook("InputMapped", duration, data=data, started=capture_started)


def prepare_map(contract: ValueContract, value: Any) -> list[Any]:
    if not isinstance(value, (list, _FrozenList)):
        raise ContractError("Map input must be a list.")
    return [contract.capture_hook_value(item) for item in value]


def finish_map(
    node: NodeIR,
    prepared: list[Any],
    outputs: list[Any],
    context: Mapping[str, Any],
    trace: NodeTrace | None = None,
    on_result: Callable[[Any, ExecutionFailure | None], None] | None = None,
) -> Any:
    aggregate = node.definition.map.aggregate
    if aggregate is None:
        return _FrozenList(outputs, typed=True)
    ctx = AggregationContext(context, tuple(prepared), tuple(outputs))
    started = monotonic_ns() if trace is not None else None
    try:
        result = call_hook(aggregate, ctx)
    except Exception as exc:
        failure = ExecutionFailure("aggregation", exc)
        if on_result is not None:
            on_result(UNSET, failure)
        if trace is not None:
            trace.hook(
                "Aggregated", monotonic_ns() - started, error=failure.info(trace.key)
            )
        raise failure from exc
    duration = monotonic_ns() - started if trace is not None else None
    del ctx, prepared, outputs
    data = _NO_DATA
    try:
        output = node.output_contract.capture_hook_value(result)
    except ContractError as exc:
        failure = ExecutionFailure("output_contract", exc)
        if on_result is not None:
            on_result(UNSET, failure)
        raise failure from exc
    else:
        if on_result is not None:
            on_result(output, None)
        if trace is not None and trace.full:
            data = output
        return output
    finally:
        if trace is not None:
            trace.hook("Aggregated", duration, data=data)
