"""One operator attempt and the shared retry policy."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..compiler.ir import HandlerIR, NodeIR, StreamKind
from ..contract import UNSET
from ..errors import ContractError, UnitTimeoutError
from ..suspension import RuntimeAPI, Suspension, _current
from ..values import freeze, materialize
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


@dataclass(slots=True)
class SegmentSuspension:
    continuation: str
    request: Any
    output: Any
    budget: float | None


async def execute_segment(
    node: NodeIR,
    input_value: Any,
    context: Mapping[str, Any],
    budget: float | None,
    continuation: tuple[str, Any, Any] | None,
) -> Any:
    if continuation is None:
        handler = node.entry
        args = () if input_value is UNSET else (materialize(input_value),)
    else:
        name, output, response = continuation
        handler = node.continuations[name]
        args = materialize(output), materialize(response)
        del continuation, output, response

    api = RuntimeAPI(streaming=handler.stream_kind is not None)
    token = _current.set(api)
    deadline = None
    try:
        if budget is None:
            result = await _invoke(node, handler, args, input_value, context, None)
        else:
            deadline = asyncio.get_running_loop().time() + budget
            timer = asyncio.timeout_at(deadline)
            try:
                async with timer:
                    result = await _invoke(
                        node, handler, args, input_value, context, deadline
                    )
            except (TimeoutError, ExecutionFailure) as exc:
                if not timer.expired():
                    raise
                raise _timed_out() from exc
            _check_deadline(deadline)
    finally:
        api._owner = None
        _current.reset(token)

    del args
    if isinstance(result, Suspension):
        return _accept_suspension(node, api, result, deadline)
    try:
        contract = node.unit_output_contract
        if handler.stream_kind is not None:
            return contract.capture_hook_value(result)
        return contract.capture(result)
    except ContractError as exc:
        raise ExecutionFailure("output_contract", exc) from exc


def _accept_suspension(
    node: NodeIR, api: RuntimeAPI, result: Suspension, deadline: float | None
) -> SegmentSuspension:
    try:
        if result._origin is not api:
            raise ContractError("Suspension belongs to a different operator segment.")
        target = result._target
        if target is None and len(node.continuations) == 1:
            target = next(iter(node.continuations))
        if not isinstance(target, str) or target not in node.continuations:
            raise ContractError("Suspension requires a declared continuation target.")
        request = freeze(result._request)
        output = node.continuations[target].inputs[0].capture(result._output)
    except ContractError as exc:
        _check_deadline(deadline)
        raise ExecutionFailure("suspension_contract", exc) from exc
    remaining = None
    if deadline is not None:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise _timed_out()
    return SegmentSuspension(target, request, output, remaining)


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and asyncio.get_running_loop().time() >= deadline:
        raise _timed_out()


def _timed_out() -> ExecutionFailure:
    return ExecutionFailure("timeout", UnitTimeoutError("Operator attempt timed out."))


async def _invoke(
    node: NodeIR,
    handler: HandlerIR,
    args: tuple[Any, ...],
    input_value: Any,
    context: Mapping[str, Any],
    deadline: float | None,
) -> Any:
    try:
        result = (
            await handler.handler(*args) if handler.is_async else handler.handler(*args)
        )
    except Exception as exc:
        raise ExecutionFailure("operator", exc) from exc

    if (kind := handler.stream_kind) is not None:
        try:
            stream = aiter(result) if kind == "async" else iter(result)
        except TypeError as exc:
            await _close_stream(result, suppress=True)
            raise ExecutionFailure(
                "operator_contract", ContractError(str(exc))
            ) from exc
        except Exception as exc:
            raise ExecutionFailure("operator", exc) from exc
        del result
        return await _reduce(node, kind, stream, input_value, context, deadline)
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
    kind: StreamKind,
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
            if kind == "async":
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
    tasks: Iterable[asyncio.Task[Any]],
    *,
    already_cancelled: Collection[asyncio.Task[Any]] = (),
    on_cancel: Callable[[], None] | None = None,
) -> None:
    """Settle cancelled children and surface internal defects after cleanup."""
    tasks = tuple(tasks)
    if not tasks:
        return
    for task in tasks:
        if task not in already_cancelled:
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
