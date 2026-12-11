"""Regressions for partial inspection and the streaming execution protocol."""

import asyncio
import inspect
from collections.abc import AsyncIterator, Iterator
from functools import partial
from time import sleep
from types import FunctionType

import pytest

from autoagent.core import (
    ContractError,
    Invocation,
    Node,
    Operator,
    RetryPolicy,
    Stream,
    TimeoutPolicy,
    UnitTimeoutError,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)


class Sum:
    def initial(self, ctx):
        return 0

    def add(self, ctx, state, chunk):
        return state + chunk

    def finish(self, ctx, state):
        return state


def _graph(handler, **options):
    return Workflow(
        "executor-regressions", (Node("work", Operator("op", handler), **options),), ()
    )


async def _run(handler, **options):
    return await asyncio.wait_for(
        Invocation(_graph(handler, **options), input=3).run(), 2
    )


@pytest.mark.parametrize("kind", ["async", "generator", "async-generator", "routine"])
@pytest.mark.parametrize("nested", [False, True])
async def test_partial_retains_callable_execution_protocol(kind, nested):
    class Async:
        async def __call__(self, first, second, value):
            return first + second + value

    class Generator:
        def __call__(self, first, second, value):
            yield first + second + value

    class AsyncGenerator:
        async def __call__(self, first, second, value):
            yield first + second + value

    async def routine(first, second, value):
        return first + second + value

    target = {
        "async": Async(),
        "generator": Generator(),
        "async-generator": AsyncGenerator(),
        "routine": routine,
    }[kind]
    if nested:
        binding = partial(target, 1)
        binding.label = "keep nested partial"
        handler = partial(binding, 2)
    else:
        handler = partial(target, 1, 2)

    options = {"stream": Stream(Sum())} if kind.endswith("generator") else {}
    result = await _run(handler, **options)
    assert result.outputs == {"work": 6} and not result.errors


def test_partial_keeps_the_call_annotation_globals():
    async def invoke(self, offset, value):
        return value

    namespace = {"Alias": list, "__name__": __name__}
    implementation = FunctionType(invoke.__code__, namespace)
    implementation.__annotations__ = {"value": "Alias", "return": "Alias"}
    operator = type("Foreign", (), {"__call__": implementation})()
    [node] = WorkflowCompiler().compile(_graph(partial(operator, 1))).nodes
    assert node.entry.inputs == (list,)
    assert node.unit_output_type is list


def test_partial_does_not_hide_an_asynchronous_hook():
    class Input:
        async def __call__(self, ctx):
            return ctx.invocation_input

    with pytest.raises(WorkflowCompileError) as failure:
        WorkflowCompiler().compile(
            _graph(lambda value: value, input_mapping=partial(Input()))
        )
    assert failure.value.code == "HOOK_INVALID"


class DualCursor:
    def __init__(self, value, calls):
        self.values = iter((value,))
        self.calls = calls

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.values)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self.values)
        except StopIteration:
            raise StopAsyncIteration from None

    def close(self):
        self.calls.append("close")

    async def aclose(self):
        self.calls.append("aclose")


@pytest.mark.parametrize(
    ("asynchronous", "bad_aclose"), [(False, False), (False, True), (True, False)]
)
async def test_close_follows_chosen_stream_protocol(asynchronous, bad_aclose):
    calls = []

    class UnrelatedAsyncClose(DualCursor):
        async def aclose(self, handle):
            calls.append(handle)

    def sync(value) -> Iterator[int]:
        return (UnrelatedAsyncClose if bad_aclose else DualCursor)(value, calls)

    def async_(value) -> AsyncIterator[int]:
        return DualCursor(value, calls)

    result = await _run(async_ if asynchronous else sync, stream=Stream(Sum()))
    assert result.outputs == {"work": 3} and not result.errors
    assert calls == (["aclose"] if asynchronous else ["close"])


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("fault", [TypeError, ValueError, "invalid-return", "missing"])
async def test_iterator_business_failure_retries_but_protocol_violation_does_not(
    asynchronous, fault
):
    attempts, closes = [], []

    class Cursor(DualCursor):
        def open(self):
            if len(attempts) == 1:
                if isinstance(fault, type):
                    raise fault("business iterator initialization")
                return []  # Invalid iterator return even though the value itself is iterable.
            return self

        __iter__ = __aiter__ = open

    def create(value):
        attempts.append(value)
        return object() if fault == "missing" else Cursor(value, closes)

    def sync(value) -> Iterator[int]:
        return create(value)

    def async_(value) -> AsyncIterator[int]:
        return create(value)

    result = await _run(
        async_ if asynchronous else sync,
        stream=Stream(Sum()),
        retry=RetryPolicy(2, retry_on=(TypeError, ValueError)),
    )
    close = "aclose" if asynchronous else "close"
    if isinstance(fault, type):
        assert attempts == [3, 3]
        assert closes == [close, close]
        assert result.outputs == {"work": 3} and not result.errors
    else:
        assert attempts == [3]
        assert closes == ([] if fault == "missing" else [close])
        [error] = result.errors
        assert (error.type, error.phase) == ("ContractError", "operator_contract")


async def test_sequence_iteration_is_supported_without_iter_method():
    class Sequence:
        def __getitem__(self, index):
            if index > 0:
                raise IndexError
            return 3

    def source(value) -> Iterator[int]:
        return Sequence()

    result = await _run(source, stream=Stream(Sum()))
    assert result.outputs == {"work": 3} and not result.errors


@pytest.mark.parametrize(
    ("slow", "fault", "expected", "attempts"),
    [
        (False, "protocol", ("ContractError", "stream_reducer"), 1),
        (True, "protocol", ("ContractError", "stream_reducer"), 1),
        (True, "business", ("UnitTimeoutError", "timeout"), 2),
        (True, "user-contract", ("UnitTimeoutError", "timeout"), 2),
    ],
)
async def test_deadline_preserves_confirmed_hook_protocol_error(
    slow, fault, expected, attempts
):
    calls, created = [], []

    async def forbidden():
        return 42

    class Reducer(Sum):
        def add(self, ctx, state, chunk):
            calls.append(chunk)
            if slow:
                sleep(0.05)
            if fault == "protocol":
                coroutine = forbidden()
                created.append(coroutine)
                return coroutine
            if fault == "user-contract":
                raise ContractError("business declared its own error")
            raise ValueError("business reducer failure")

    def source(value):
        yield value

    result = await _run(
        source,
        stream=Stream(Reducer()),
        timeout=TimeoutPolicy(0.025),
        retry=RetryPolicy(2, retry_on=(UnitTimeoutError,)),
    )
    [error] = result.errors
    assert (error.type, error.phase) == expected
    assert calls == [3] * attempts
    assert all(
        inspect.getcoroutinestate(item) == inspect.CORO_CLOSED for item in created
    )
