"""Take ownership of node inputs and finish completed Maps."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from ..compiler.ir import NodeIR
from ..contract import UNSET, ValueContract
from ..errors import ContractError
from ..values import _FrozenList
from ..workflow import AggregationContext, InputMappingContext
from .hooks import call_hook
from .unit import ExecutionFailure


def prepare_input(
    node: NodeIR, context: Mapping[str, Any], incoming: dict[str, Any], input_value: Any
) -> Any:
    """Return an owned input that can outlive incoming activation references."""
    contract = node.contract.input

    try:
        mapping = node.definition.input_mapping
        if mapping is not None:
            value = call_hook(
                mapping,
                InputMappingContext(
                    context,
                    MappingProxyType(incoming),
                    None if input_value is UNSET else input_value,
                ),
            )
        elif incoming:
            value = next(iter(incoming.values()))
        else:
            value = input_value
    except Exception as exc:
        raise ExecutionFailure("input_mapping", exc) from exc

    # Entry inputs were already validated at submission if they are not mapped.
    if mapping is None and not incoming:
        return value

    try:
        if node.definition.map is None:
            return contract.capture_hook_value(value)
        return prepare_map(contract, value)
    except ContractError as exc:
        raise ExecutionFailure("input_contract", exc) from exc


def prepare_map(contract: ValueContract, value: Any) -> list[Any]:
    if not isinstance(value, (list, _FrozenList)):
        raise ContractError("Map input must be a list.")
    return [contract.capture_hook_value(item) for item in value]


def finish_map(
    node: NodeIR, prepared: list[Any], outputs: list[Any], context: Mapping[str, Any]
) -> Any:
    aggregate = node.definition.map.aggregate
    if aggregate is None:
        return _FrozenList(outputs, typed=True)
    try:
        result = call_hook(
            aggregate,
            AggregationContext(context, tuple(prepared), tuple(outputs)),
        )
    except Exception as exc:
        raise ExecutionFailure("aggregation", exc) from exc
    del prepared, outputs
    try:
        return node.output_contract.capture_hook_value(result)
    except ContractError as exc:
        raise ExecutionFailure("output_contract", exc) from exc
