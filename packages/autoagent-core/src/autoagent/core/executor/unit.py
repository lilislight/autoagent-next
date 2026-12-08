"""One operator attempt and the shared retry policy."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .._event_recording import CallTrace
from ..compiler.ir import HandlerIR, NodeIR, StreamKind
from ..contract import UNSET
from ..errors import ContractError, ErrorInfo, UnitTimeoutError
from ..scheduler.models import OccurrenceKey
from ..suspension import RuntimeAPI, Suspension, _RuntimeAPIError, _SlotAccess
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
        *,
        edge_id: str | None = None,
    ) -> None:
        super().__init__(str(cause))
        self.phase = phase
        self.cause_type = type(cause)
        self.error_type = type(cause).__name__
        self.error_code = getattr(cause, "code", None)
        self.unit_index = unit_index
        self.edge_id = edge_id

    def detach(self) -> None:
        """Keep diagnostics while dropping references to the failed attempt."""
        self.__cause__ = None
        self.__context__ = None
        self.__traceback__ = None

    def info(self, key: OccurrenceKey, *, unit_index: int | None = None) -> ErrorInfo:
        return ErrorInfo(
            self.error_type,
            str(self),
            key[0],
            self.phase,
            self.unit_index if unit_index is None else unit_index,
            self.error_code,
            tuple((frame.loop_region_id, frame.iteration) for frame in key[1]),
            self.edge_id,
        )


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
    access: _SlotAccess,
    call: CallTrace | None = None,
    on_chunk: Callable[[Any], None] | None = None,
) -> Any:
    if continuation is None:
        handler = node.entry
        args = () if input_value is UNSET else (materialize(input_value),)
    else:
        name, output, response = continuation
        handler = node.continuations[name]
        args = materialize(output), materialize(response)
        del output, response

    if call is not None:
        call.start(input_value, continuation, streaming=handler.stream_kind is not None)
    del continuation

    access.streaming = handler.stream_kind is not None
    remaining = None
    try:
        if budget is None:
            result = await _invoke(
                node, handler, args, input_value, context, None, call, on_chunk
            )
        else:
            clock = asyncio.get_running_loop().time
            deadline = clock() + budget
            timer = asyncio.timeout_at(deadline)
            body_raised_timeout = False
            try:
                async with timer:
                    try:
                        result = await _invoke(
                            node,
                            handler,
                            args,
                            input_value,
                            context,
                            deadline,
                            call,
                            on_chunk,
                        )
                    except TimeoutError:
                        body_raised_timeout = True
                        raise
            except TimeoutError as exc:
                if body_raised_timeout:
                    raise
                raise _timed_out() from exc
            except ExecutionFailure as exc:
                if exc.phase not in ("operator", "stream_reducer") or (
                    not timer.expired() and clock() < deadline
                ):
                    raise
                raise _timed_out() from exc
            remaining = deadline - clock()
            if remaining <= 0 or timer.expired():
                raise _timed_out()
    finally:
        api, access.api = access.api, None
        access.streaming = None

    del args
    if isinstance(result, Suspension):
        return _accept_suspension(node, api, result, remaining)
    if handler.stream_kind is None and node.definition.stream is not None:
        raise ExecutionFailure(
            "operator_contract",
            ContractError("A streaming operator must finish with a streaming handler."),
        )
    try:
        contract = node.unit_output_contract
        if handler.stream_kind is not None:
            return contract.capture_hook_value(result)
        return contract.capture(result)
    except ContractError as exc:
        raise ExecutionFailure("output_contract", exc) from exc


def _accept_suspension(
    node: NodeIR, api: RuntimeAPI | None, result: Suspension, remaining: float | None
) -> SegmentSuspension:
    try:
        if api is None or result._origin is not api:
            raise ContractError("Suspension belongs to a different operator segment.")
        target = result._target
        if target is None and len(node.continuations) == 1:
            target = next(iter(node.continuations))
        if not isinstance(target, str) or target not in node.continuations:
            raise ContractError("Suspension requires a declared continuation target.")
        request = freeze(result._request)
        output = node.continuations[target].inputs[0].capture(result._output)
    except ContractError as exc:
        raise ExecutionFailure("suspension_contract", exc) from exc
    return SegmentSuspension(target, request, output, remaining)


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and asyncio.get_running_loop().time() >= deadline:
        raise _timed_out()


def _timed_out() -> ExecutionFailure:
    return ExecutionFailure("timeout", UnitTimeoutError("Operator attempt timed out."))


def _handler_failure(exc: Exception, phase: str = "operator") -> ExecutionFailure:
    if isinstance(exc, _RuntimeAPIError):
        phase = "suspension_contract"
    return ExecutionFailure(phase, exc)


async def _invoke(
    node: NodeIR,
    handler: HandlerIR,
    args: tuple[Any, ...],
    input_value: Any,
    context: Mapping[str, Any],
    deadline: float | None,
    call: CallTrace | None,
    on_chunk: Callable[[Any], None] | None,
) -> Any:
    try:
        result = (
            await handler.handler(*args) if handler.is_async else handler.handler(*args)
        )
    except Exception as exc:
        raise _handler_failure(exc) from exc

    if (kind := handler.stream_kind) is not None:
        try:
            stream = aiter(result) if kind == "async" else iter(result)
        except TypeError as exc:
            await _close_stream(result, suppress=True)
            raise ExecutionFailure(
                "operator_contract", ContractError(str(exc))
            ) from exc
        except Exception as exc:
            raise _handler_failure(exc) from exc
        del result
        return await _reduce(
            node, kind, stream, input_value, context, deadline, call, on_chunk
        )
    # Only exact built-ins can skip checking the returned object's protocols.
    kind = type(result)
    if (
        kind is not int
        and kind is not str
        and kind is not list
        and kind is not dict
        and kind is not bool
        and kind is not float
        and result is not None
        and (
            inspect.isawaitable(result)
            or inspect.isgenerator(result)
            or inspect.isasyncgen(result)
        )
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
    call: CallTrace | None,
    on_chunk: Callable[[Any], None] | None,
) -> Any:
    reducer = node.definition.stream.reducer
    ctx = StreamContext(context, None if input_value is UNSET else input_value)
    capture_chunk = node.contract.chunk.capture

    def add(state: Any, chunk: Any) -> Any:
        _check_deadline(deadline)
        try:
            captured = capture_chunk(chunk)
        except ContractError as exc:
            raise ExecutionFailure("chunk_contract", exc) from exc
        if on_chunk is not None:
            on_chunk(captured)
        return _reducer_call(reducer.add, ctx, state, captured)

    add_chunk = add
    if call is not None:

        def counted_add(state: Any, chunk: Any) -> Any:
            call.chunks += 1
            return add(state, chunk)

        add_chunk = counted_add

    failed = True
    try:
        _check_deadline(deadline)
        state = _reducer_call(reducer.initial, ctx)
        if on_chunk is not None:
            # Catch source failures at the pull site so recorder defects escape
            # as Core errors instead of being classified as operator failures.
            state = await _consume_mapped(kind, source, add_chunk, state)
        else:
            try:
                if kind == "async":
                    async for chunk in source:
                        state = add_chunk(state, chunk)
                        del chunk
                else:
                    for chunk in source:
                        state = add_chunk(state, chunk)
                        del chunk
            except ExecutionFailure:
                raise
            except Exception as exc:
                raise _handler_failure(exc) from exc
        _check_deadline(deadline)
        result = _reducer_call(reducer.finish, ctx, state)
        failed = False
        return result
    finally:
        await _close_stream(source, suppress=failed)


async def _consume_mapped(
    kind: StreamKind,
    source: Iterable[Any] | AsyncIterator[Any],
    add: Callable[[Any, Any], Any],
    state: Any,
) -> Any:
    is_async = kind == "async"
    try:
        iterator = aiter(source) if is_async else iter(source)
    except ExecutionFailure:
        raise
    except Exception as exc:
        raise _handler_failure(exc) from exc
    while True:
        try:
            chunk = await anext(iterator) if is_async else next(iterator)
        except (StopIteration, StopAsyncIteration) as exc:
            if is_async == isinstance(exc, StopAsyncIteration):
                return state
            raise _handler_failure(exc) from exc
        except ExecutionFailure:
            raise
        except Exception as exc:
            raise _handler_failure(exc) from exc
        state = add(state, chunk)
        del chunk


async def _close_stream(source: Any, *, suppress: bool) -> None:
    try:
        if (aclose := getattr(source, "aclose", None)) is not None:
            await aclose()
        elif (close := getattr(source, "close", None)) is not None:
            close()
    except Exception as exc:
        if not suppress:
            raise _handler_failure(exc) from exc


def _reducer_call(handler: Callable[..., Any], *args: Any) -> Any:
    try:
        return call_hook(handler, *args)
    except Exception as exc:
        raise _handler_failure(exc, "stream_reducer") from exc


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
