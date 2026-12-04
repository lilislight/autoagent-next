"""One operator attempt and the shared retry policy."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from typing import Any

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
        self.cause_type = type(cause)
        self.error_type = type(cause).__name__
        self.error_code = getattr(cause, "code", None)
        self.unit_index = unit_index

    def detach(self) -> None:
        """Keep diagnostics while dropping references to the failed attempt."""
        self.__cause__ = None
        self.__context__ = None
        self.__traceback__ = None


def retry_delay(node: NodeIR, attempt: int, failure: ExecutionFailure) -> float | None:
    policy = node.definition.retry
    if (
        policy is not None
        and attempt < policy.max_attempts
        and failure.phase in ("operator", "timeout")
        and issubclass(failure.cause_type, policy.retry_on)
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
            task = asyncio.current_task()
            assert task is not None
            # An operator can raise a business error while unwinding cancellation.
            if task.cancelling():
                failure.detach()
                raise
            delay = retry_delay(node, attempt, failure)
            if delay is None:
                raise
            failure.detach()
        attempt += 1
        await asyncio.sleep(delay)


async def execute_attempt(
    node: NodeIR,
    input_value: Any,
    context: Mapping[str, Any],
) -> Any:
    args = () if input_value is UNSET else (materialize(input_value),)
    timeout = node.definition.timeout
    if timeout is None:
        output = await _invoke(node, args, input_value, context, None)
    else:
        deadline = asyncio.get_running_loop().time() + timeout.seconds
        timer = asyncio.timeout_at(deadline)
        try:
            async with timer:
                output = await _invoke(node, args, input_value, context, deadline)
        except (TimeoutError, ExecutionFailure) as exc:
            if not timer.expired():
                raise
            raise ExecutionFailure(
                "timeout", UnitTimeoutError("Operator attempt timed out.")
            ) from exc
        _check_deadline(deadline)

    del args
    try:
        contract = node.unit_output_contract
        if node.stream_kind is not None:
            return contract.capture_hook_value(output)
        return contract.capture(output)
    except ContractError as exc:
        raise ExecutionFailure("output_contract", exc) from exc


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and asyncio.get_running_loop().time() >= deadline:
        raise ExecutionFailure(
            "timeout", UnitTimeoutError("Operator attempt timed out.")
        )


async def _invoke(
    node: NodeIR,
    args: tuple[Any, ...],
    input_value: Any,
    context: Mapping[str, Any],
    deadline: float | None,
) -> Any:
    handler = node.definition.operator.handler
    try:
        result = await handler(*args) if node.is_async else handler(*args)
    except Exception as exc:
        raise ExecutionFailure("operator", exc) from exc

    if node.stream_kind is not None:
        try:
            stream = aiter(result) if node.stream_kind == "async" else iter(result)
        except TypeError as exc:
            await _close_stream(result, suppress=True)
            raise ExecutionFailure(
                "operator_contract", ContractError(str(exc))
            ) from exc
        except Exception as exc:
            raise ExecutionFailure("operator", exc) from exc
        del result
        return await _reduce(node, stream, input_value, context, deadline)
    if (
        inspect.isawaitable(result)
        or inspect.isgenerator(result)
        or inspect.isasyncgen(result)
    ):
        await _close_stream(result, suppress=True)
        raise ExecutionFailure(
            "operator_contract",
            ContractError("Operator returned an undeclared awaitable or stream."),
        )
    return result


async def _reduce(
    node: NodeIR,
    source: Iterable[Any] | AsyncIterator[Any],
    input_value: Any,
    context: Mapping[str, Any],
    deadline: float | None,
) -> Any:
    reducer = node.definition.stream.reducer
    ctx = StreamContext(context, None if input_value is UNSET else input_value)

    def add(state: Any, chunk: Any) -> Any:
        _check_deadline(deadline)
        try:
            captured = node.contract.chunk.capture(chunk)
        except ContractError as exc:
            raise ExecutionFailure("chunk_contract", exc) from exc
        return _reducer_call(reducer.add, ctx, state, captured)

    failed = True
    try:
        _check_deadline(deadline)
        state = _reducer_call(reducer.initial, ctx)
        try:
            if node.stream_kind == "async":
                async for chunk in source:
                    state = add(state, chunk)
                    del chunk
            else:
                for chunk in source:
                    state = add(state, chunk)
                    del chunk
        except ExecutionFailure:
            raise
        except Exception as exc:
            raise ExecutionFailure("operator", exc) from exc
        _check_deadline(deadline)
        result = _reducer_call(reducer.finish, ctx, state)
        failed = False
        return result
    finally:
        await _close_stream(source, suppress=failed)


async def _close_stream(source: Any, *, suppress: bool) -> None:
    try:
        if (aclose := getattr(source, "aclose", None)) is not None:
            await aclose()
        elif (close := getattr(source, "close", None)) is not None:
            close()
    except Exception as exc:
        if not suppress:
            raise ExecutionFailure("operator", exc) from exc


def _reducer_call(handler: Callable[..., Any], *args: Any) -> Any:
    try:
        return call_hook(handler, *args)
    except Exception as exc:
        raise ExecutionFailure("stream_reducer", exc) from exc


async def cancel_tasks(
    tasks: Iterable[asyncio.Task[Any]], *, on_cancel: Callable[[], None] | None = None
) -> None:
    """Settle cancelled children and surface internal defects after cleanup."""
    tasks = tuple(tasks)
    if not tasks:
        return
    for task in tasks:
        task.cancel()
    settled = asyncio.gather(*tasks, return_exceptions=True)
    cancellation = None
    while not settled.done():
        try:
            await asyncio.shield(settled)
        except asyncio.CancelledError as exc:
            cancellation = exc
            if on_cancel is not None:
                on_cancel()
    for task in tasks:
        if not task.cancelled():
            error = task.exception()
            if error is not None and not isinstance(error, ExecutionFailure):
                raise error
    if cancellation is not None:
        raise cancellation
