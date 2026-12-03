"""One operator attempt and the shared retry policy."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any, NoReturn

from ..compiler.ir import NodeIR
from ..contract import UNSET
from ..errors import ContractError, UnitTimeoutError
from ..values import materialize
from ..workflow import StreamContext
from .hooks import call_hook


class ExecutionFailure(Exception):
    """Identify the failing execution phase while the invocation is unwinding."""

    def __init__(
        self,
        phase: str,
        cause: Exception,
        unit_index: int | None = None,
    ) -> None:
        super().__init__(str(cause))
        self.phase = phase
        self.cause = cause
        self.unit_index = unit_index


def raise_user_cancelled(phase: str, exc: asyncio.CancelledError) -> NoReturn:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise exc
    raise ExecutionFailure(
        phase, RuntimeError("Callable raised CancelledError.")
    ) from None


def retry_delay(node: NodeIR, attempt: int, failure: ExecutionFailure) -> float | None:
    policy = node.definition.retry
    if (
        policy is not None
        and attempt < policy.max_attempts
        and failure.phase in ("operator", "timeout")
        and isinstance(failure.cause, policy.retry_on)
    ):
        return policy.backoff_seconds
    return None


async def execute_unit(
    node: NodeIR,
    input_value: Any,
    context: Mapping[str, Any],
) -> Any:
    attempt = 1
    while True:
        try:
            return await execute_attempt(node, input_value, context)
        except ExecutionFailure as failure:
            delay = retry_delay(node, attempt, failure)
            if delay is None:
                raise
        attempt += 1
        await asyncio.sleep(delay)


async def execute_attempt(
    node: NodeIR,
    input_value: Any,
    context: Mapping[str, Any],
) -> Any:
    if input_value is UNSET:
        args = ()
    else:
        args = (materialize(input_value),)
    timeout = node.definition.timeout
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout.seconds if timeout is not None else None

    def check_deadline() -> None:
        if deadline is not None and loop.time() >= deadline:
            raise ExecutionFailure(
                "timeout", UnitTimeoutError("Operator attempt timed out.")
            )

    timer = asyncio.timeout_at(deadline)
    try:
        async with timer:
            output = await _invoke(node, args, input_value, context, check_deadline)
            check_deadline()
    except TimeoutError as exc:
        if timer.expired():
            raise ExecutionFailure(
                "timeout", UnitTimeoutError("Operator attempt timed out.")
            ) from None
        raise ExecutionFailure("operator", exc) from exc

    try:
        contract = node.unit_output_contract
        if node.definition.stream is not None:
            return contract.capture_hook_value(output)
        return contract.capture(output)
    except ContractError as exc:
        raise ExecutionFailure("output_contract", exc) from exc


async def _invoke(node: NodeIR, args, input_value, context, check_deadline) -> Any:
    try:
        result = node.definition.operator.handler(*args)
        if inspect.isawaitable(result):
            if node.mode not in ("async", "sync_stream", "async_stream"):
                if inspect.iscoroutine(result):
                    result.close()
                raise ContractError("Sync operator returned an awaitable.")
            result = await result
    except asyncio.CancelledError as exc:
        raise_user_cancelled("operator", exc)
    except ContractError as exc:
        raise ExecutionFailure("operator_contract", exc) from exc
    except Exception as exc:
        raise ExecutionFailure("operator", exc) from exc

    if node.mode in ("sync_stream", "async_stream"):
        return await _reduce(node, result, input_value, context, check_deadline)
    if inspect.isgenerator(result) or inspect.isasyncgen(result):
        if inspect.isasyncgen(result):
            await result.aclose()
        else:
            result.close()
        raise ExecutionFailure(
            "operator_contract",
            ContractError("Unexpected stream from non-streaming operator."),
        )
    return result


async def _reduce(node: NodeIR, source, input_value, context, check_deadline) -> Any:
    reducer = node.definition.stream.reducer
    ctx = StreamContext(context, None if input_value is UNSET else input_value)
    try:
        if node.mode == "async_stream":
            if not isinstance(source, AsyncIterator):
                raise ExecutionFailure(
                    "operator_contract", ContractError("Expected an async iterator.")
                )
        elif not isinstance(source, Iterator):
            raise ExecutionFailure(
                "operator_contract", ContractError("Expected a synchronous iterator.")
            )
        check_deadline()
        state = _reducer_call(reducer.initial, ctx)
        count = 0
        while True:
            try:
                chunk = (
                    await anext(source) if node.mode == "async_stream" else next(source)
                )
            except (StopAsyncIteration, StopIteration):
                break
            except asyncio.CancelledError as exc:
                raise_user_cancelled("operator", exc)
            except Exception as exc:
                raise ExecutionFailure("operator", exc) from exc
            check_deadline()
            try:
                chunk = node.contract.chunk.capture(chunk)
            except ContractError as exc:
                raise ExecutionFailure("chunk_contract", exc) from exc
            state = _reducer_call(reducer.add, ctx, state, chunk)
            count += 1
            if count % 64 == 0:
                await asyncio.sleep(0)
        return _reducer_call(reducer.finish, ctx, state)
    finally:
        await _close_stream(source)


async def _close_stream(source: Any) -> None:
    # Iterator protocols do not require a close method. Generator objects do.
    import sys

    already_failing = sys.exception() is not None
    try:
        if (
            isinstance(source, AsyncIterator)
            and (close := getattr(source, "aclose", None)) is not None
        ):
            await close()
        elif (
            isinstance(source, Iterator)
            and (close := getattr(source, "close", None)) is not None
        ):
            close()
    except asyncio.CancelledError as exc:
        if not already_failing:
            raise_user_cancelled("operator", exc)
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
    except Exception as exc:
        if not already_failing:
            raise ExecutionFailure("operator", exc) from exc


def _reducer_call(handler, *args) -> Any:
    try:
        return call_hook(handler, *args)
    except asyncio.CancelledError as exc:
        raise_user_cancelled("stream_reducer", exc)
    except Exception as exc:
        raise ExecutionFailure("stream_reducer", exc) from exc
