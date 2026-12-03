"""One operator attempt and the shared retry policy."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator, Mapping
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
        self.cause: Exception | None = cause
        self.error_type = type(cause).__name__
        self.error_code = getattr(cause, "code", None)
        self.unit_index = unit_index

    def detach(self) -> None:
        """Keep diagnostics while dropping references to the failed attempt."""
        self.cause = None
        self.__cause__ = None
        self.__context__ = None
        self.__traceback__ = None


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
            failure.detach()
        attempt += 1
        await asyncio.sleep(delay)


async def execute_attempt(
    node: NodeIR,
    input_value: Any,
    context: Mapping[str, Any],
    *,
    inline: bool = False,
) -> Any:
    if input_value is UNSET:
        args = ()
    else:
        args = (materialize(input_value),)
    timeout = node.definition.timeout
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    cancelling = task.cancelling()
    deadline = loop.time() + timeout.seconds if timeout is not None else None

    def check_deadline() -> None:
        if deadline is not None and loop.time() >= deadline:
            raise ExecutionFailure(
                "timeout", UnitTimeoutError("Operator attempt timed out.")
            )

    if deadline is None:
        output = await _invoke(node, args, input_value, context, check_deadline, inline)
    else:
        timer = asyncio.timeout_at(deadline)
        try:
            async with timer:
                output = await _invoke(
                    node, args, input_value, context, check_deadline, inline
                )
        except (TimeoutError, ExecutionFailure) as exc:
            if not timer.expired():
                raise
            if task.cancelling() > cancelling:
                raise asyncio.CancelledError from None
            raise ExecutionFailure(
                "timeout", UnitTimeoutError("Operator attempt timed out.")
            ) from exc
    if task.cancelling() > cancelling:
        raise asyncio.CancelledError
    check_deadline()

    try:
        contract = node.unit_output_contract
        if node.definition.stream is not None:
            return contract.capture_hook_value(output)
        return contract.capture(output)
    except ContractError as exc:
        raise ExecutionFailure("output_contract", exc) from exc


async def _invoke(
    node: NodeIR, args, input_value, context, check_deadline, inline: bool
) -> Any:
    handler = node.definition.operator.handler
    stream = None
    try:
        result = await _call_inline(handler, args) if inline else handler(*args)
        if inspect.isawaitable(result):
            if node.mode not in ("async", "sync_stream", "async_stream"):
                if inspect.iscoroutine(result):
                    result.close()
                raise ContractError("Sync operator returned an awaitable.")
            result = await result
        if node.mode == "sync_stream" and isinstance(result, Iterable):
            stream = iter(result)
        elif node.mode == "async_stream" and isinstance(result, AsyncIterable):
            stream = aiter(result)
    except ExecutionFailure:
        raise
    except asyncio.CancelledError as exc:
        raise_user_cancelled("operator", exc)
    except ContractError as exc:
        raise ExecutionFailure("operator_contract", exc) from exc
    except Exception as exc:
        raise ExecutionFailure("operator", exc) from exc

    if stream is not None:
        del result
        return await _reduce(node, stream, input_value, context, check_deadline)
    if node.mode in ("sync_stream", "async_stream"):
        await _close_stream(result, suppress=True)
        expected = (
            "an async iterable"
            if node.mode == "async_stream"
            else "a synchronous iterable"
        )
        raise ExecutionFailure(
            "operator_contract", ContractError(f"Expected {expected}.")
        )
    if inspect.isgenerator(result) or inspect.isasyncgen(result):
        await _close_stream(result, suppress=True)
        raise ExecutionFailure(
            "operator_contract",
            ContractError("Unexpected stream from non-streaming operator."),
        )
    return result


async def _call_inline(handler, args) -> Any:
    # A cancellation requested during a synchronous operator call belongs to
    # that operator. Handle it before the first possible suspension.
    task = asyncio.current_task()
    before = task.cancelling()
    try:
        return handler(*args)
    finally:
        requested = task.cancelling() - before
        if requested > 0:
            for _ in range(requested):
                task.uncancel()
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                if task.cancelling() > before:
                    raise
            raise ExecutionFailure(
                "operator", RuntimeError("Operator cancelled itself.")
            )


async def _reduce(node: NodeIR, source, input_value, context, check_deadline) -> Any:
    reducer = node.definition.stream.reducer
    ctx = StreamContext(context, None if input_value is UNSET else input_value)
    failed = True
    try:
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
            del chunk
            count += 1
            if count % 64 == 0:
                await asyncio.sleep(0)
        result = _reducer_call(reducer.finish, ctx, state)
        failed = False
        return result
    finally:
        await _close_stream(source, suppress=failed)


async def _close_stream(source: Any, *, suppress: bool) -> None:
    # Iterator protocols do not require a close method. Generator objects do.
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
        if not suppress:
            raise_user_cancelled("operator", exc)
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
    except Exception as exc:
        if not suppress:
            raise ExecutionFailure("operator", exc) from exc


def _reducer_call(handler, *args) -> Any:
    try:
        return call_hook(handler, *args)
    except asyncio.CancelledError as exc:
        raise_user_cancelled("stream_reducer", exc)
    except Exception as exc:
        raise ExecutionFailure("stream_reducer", exc) from exc


async def cancel_tasks(tasks: Iterable[asyncio.Task[Any]]) -> None:
    """Cancel children once and let cleanup finish across repeated parent cancels."""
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
    if cancellation is not None:
        raise cancellation
