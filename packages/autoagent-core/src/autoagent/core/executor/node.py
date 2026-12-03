"""Take ownership of node inputs and coordinate bounded Map execution."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

from ..compiler.ir import NodeIR
from ..contract import UNSET, ValueContract
from ..errors import ContractError
from ..values import freeze
from ..workflow import AggregationContext, InputMappingContext, Map
from .hooks import call_hook
from .unit import (
    ExecutionFailure,
    cancel_tasks,
    execute_attempt,
    execute_unit,
    raise_user_cancelled,
    retry_delay,
)


def prepare_input(
    node: NodeIR, context: Mapping[str, Any], incoming: dict[str, Any], input_value: Any
) -> Any:
    """Return an owned input that can outlive incoming activation references."""
    contract = node.contract.input
    if contract is None:
        return UNSET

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
    except asyncio.CancelledError as exc:
        raise_user_cancelled("input_mapping", exc)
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
    if not isinstance(value, Sequence) or isinstance(
        value, (str, bytes, bytearray, memoryview)
    ):
        raise ContractError("Map input must be a finite sequence.")
    # Index exactly len(value) times, including custom Sequence implementations.
    return [contract.capture_hook_value(value[index]) for index in range(len(value))]


async def execute_node(node: NodeIR, prepared: Any, context: Mapping[str, Any]) -> Any:
    options = node.definition.map
    if options is None:
        return await execute_unit(node, prepared, context)
    outputs = await _map_units(node, prepared, context, options)
    if options.aggregate is None:
        return freeze(outputs)
    try:
        result = call_hook(
            options.aggregate,
            AggregationContext(context, tuple(prepared), tuple(outputs)),
        )
    except asyncio.CancelledError as exc:
        raise_user_cancelled("aggregation", exc)
    except Exception as exc:
        raise ExecutionFailure("aggregation", exc) from exc
    try:
        return node.output_contract.capture_hook_value(result)
    except ContractError as exc:
        raise ExecutionFailure("output_contract", exc) from exc


async def _map_units(
    node: NodeIR,
    inputs: list[Any],
    context: Mapping[str, Any],
    options: Map,
) -> list[Any]:
    if not inputs:
        return []

    loop = asyncio.get_running_loop()
    outcome: asyncio.Future[None] = loop.create_future()
    available = asyncio.Event()
    retries: deque[tuple[int, int]] = deque()
    timers: set[asyncio.TimerHandle] = set()
    outputs: list[Any] = [None] * len(inputs)
    next_index = 0
    remaining = len(inputs)

    def schedule_retry(index: int, attempt: int, delay: float) -> None:
        def ready() -> None:
            timers.remove(timer)
            retries.append((index, attempt + 1))
            available.set()

        if delay:
            timer = loop.call_later(delay, ready)
            timers.add(timer)
        else:
            retries.append((index, attempt + 1))
            available.set()

    async def worker() -> None:
        nonlocal next_index, remaining
        steps = 0
        while not outcome.done():
            if retries:
                index, attempt = retries.popleft()
            elif next_index < len(inputs):
                index = next_index
                attempt = 1
                next_index += 1
            else:
                available.clear()
                await available.wait()
                continue

            try:
                outputs[index] = await execute_attempt(node, inputs[index], context)
            except ExecutionFailure as failure:
                delay = retry_delay(node, attempt, failure)
                failure.detach()
                if delay is None:
                    failure.unit_index = index
                    if not outcome.done():
                        outcome.set_exception(failure)
                    return
                schedule_retry(index, attempt, delay)
            except asyncio.CancelledError:
                if not outcome.done():
                    cause = RuntimeError("Map unit task cancelled itself.")
                    outcome.set_exception(ExecutionFailure("operator", cause, index))
                raise
            except Exception as exc:  # noqa: BLE001 - propagate worker failure to its owner
                if not outcome.done():
                    outcome.set_exception(exc)
                return
            else:
                if options.aggregate is None:
                    inputs[index] = UNSET
                remaining -= 1
                if remaining == 0 and not outcome.done():
                    outcome.set_result(None)

            steps += 1
            if steps % 64 == 0:
                await asyncio.sleep(0)

    workers = [
        asyncio.create_task(worker())
        for _ in range(min(options.max_concurrency, len(inputs)))
    ]
    try:
        await outcome
        return outputs
    finally:
        for timer in timers:
            timer.cancel()
        if remaining:
            inputs.clear()
            outputs.clear()
        await cancel_tasks(workers)
