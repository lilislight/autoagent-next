"""Validation and execution guarantees for workflow policies."""

import asyncio
from collections.abc import Iterator

import pytest

from autoagent.core import (
    Invocation,
    Map,
    Node,
    Operator,
    RetryPolicy,
    Stream,
    StreamContext,
    TimeoutPolicy,
    UnitTimeoutError,
    Workflow,
)
from autoagent.core.executor import unit


@pytest.mark.parametrize("limit", [0, -1, True, 1.0])
def test_map_requires_positive_integer_concurrency(limit: int) -> None:
    with pytest.raises(ValueError, match=r"Map\.max_concurrency"):
        Map(limit)


@pytest.mark.parametrize("seconds", [0, -0.0, -1, float("inf"), float("nan"), True])
def test_timeout_requires_positive_finite_seconds(seconds: float) -> None:
    with pytest.raises(ValueError, match=r"TimeoutPolicy\.seconds"):
        TimeoutPolicy(seconds)


@pytest.mark.parametrize("attempts", [0, -1, True])
def test_retry_requires_positive_integer_attempt_count(attempts: int) -> None:
    with pytest.raises(ValueError, match=r"RetryPolicy\.max_attempts"):
        RetryPolicy(attempts)


@pytest.mark.parametrize("seconds", [-1, float("inf"), float("nan"), True])
def test_retry_requires_finite_nonnegative_backoff(seconds: float) -> None:
    with pytest.raises(ValueError, match=r"RetryPolicy\.backoff_seconds"):
        RetryPolicy(2, backoff_seconds=seconds)


@pytest.mark.parametrize(
    "retry_on",
    [[ValueError], (), (BaseException,), (int,), (ValueError(),)],
    ids=["list", "empty", "base-exception", "non-exception-type", "instance"],
)
def test_retry_requires_a_nonempty_tuple_of_exception_types(retry_on: object) -> None:
    with pytest.raises((TypeError, ValueError), match=r"RetryPolicy\.retry_on"):
        RetryPolicy(2, retry_on=retry_on)


@pytest.mark.parametrize("matches", [False, True], ids=["nonmatching", "subclass"])
async def test_retry_matches_exception_subclasses(matches: bool) -> None:
    class Transient(ValueError):
        pass

    calls = []

    def work(value: int) -> int:
        calls.append(value)
        if len(calls) == 1:
            raise Transient("first attempt")
        return value

    node = Node(
        "work",
        Operator("work", work),
        retry=RetryPolicy(3, retry_on=(ValueError if matches else TypeError,)),
    )
    result = await Invocation(Workflow("retry", (node,), ()), input=4).run()
    if matches:
        assert result.state.status == "completed", result.errors
        assert result.outputs["work"] == 4
        assert calls == [4, 4]
    else:
        assert result.state.status == "failed"
        assert (result.errors[0].phase, result.errors[0].type) == (
            "operator",
            "Transient",
        )
        assert calls == [4]


async def test_single_node_waits_for_its_retry_backoff() -> None:
    clock = asyncio.get_running_loop().time
    started = []
    backoff = 0.03

    def work(value: int) -> int:
        started.append(clock())
        if len(started) == 1:
            raise ValueError("retry")
        return value

    node = Node(
        "work", Operator("work", work), retry=RetryPolicy(2, backoff_seconds=backoff)
    )
    result = await Invocation(Workflow("backoff", (node,), ()), input=1).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["work"] == 1
    assert len(started) == 2
    assert started[1] - started[0] >= backoff - 0.001


@pytest.mark.parametrize("retry_on", [ValueError, UnitTimeoutError])
@pytest.mark.parametrize("cleanup_error", [False, True], ids=["cancel", "error"])
async def test_attempt_timeout_uses_retry_exception_filter(
    retry_on: type[Exception],
    cleanup_error: bool,
) -> None:
    calls = []

    async def work(value: int) -> int:
        calls.append(value)
        if len(calls) == 1:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if cleanup_error:
                    raise ValueError("attempt cleanup") from None
                raise
        return value

    node = Node(
        "work",
        Operator("work", work),
        timeout=TimeoutPolicy(0.02),
        retry=RetryPolicy(3, retry_on=(retry_on,)),
    )
    async with asyncio.timeout(2):
        result = await Invocation(Workflow("timeout-retry", (node,), ()), input=4).run()
    if retry_on is UnitTimeoutError:
        assert result.state.status == "completed", result.errors
        assert result.outputs["work"] == 4
        assert calls == [4, 4]
    else:
        assert result.state.status == "failed"
        assert (result.errors[0].phase, result.errors[0].type) == (
            "timeout",
            "UnitTimeoutError",
        )
        assert calls == [4]


async def test_map_timeout_applies_to_each_unit() -> None:
    async def work(value: int) -> int:
        await asyncio.sleep(0.03)
        return value * 2

    timeout = 0.15
    node = Node(
        "map", Operator("work", work), map=Map(1), timeout=TimeoutPolicy(timeout)
    )
    clock = asyncio.get_running_loop().time
    started = clock()
    result = await Invocation(
        Workflow("map-timeout", (node,), ()), input=list(range(7))
    ).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["map"] == [0, 2, 4, 6, 8, 10, 12]
    assert clock() - started > timeout


@pytest.mark.parametrize("streaming", [False, True], ids=["handler", "stream"])
@pytest.mark.parametrize("retry_on", [ValueError, UnitTimeoutError])
async def test_blocking_business_failure_is_classified_by_elapsed_budget(
    streaming: bool, retry_on: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    from time import perf_counter_ns

    from autoagent.core.executor import unit

    start = perf_counter_ns()
    offset = 0
    calls = []

    def work(value: int) -> int:
        nonlocal offset
        calls.append(value)
        if len(calls) == 1:
            offset += 20
            raise ValueError("after the deadline")
        return value

    def chunks(value: int) -> Iterator[int]:
        yield value
        work(value)

    class Last:
        def initial(self, ctx: StreamContext) -> int:
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            return chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    monkeypatch.setattr(unit, "perf_counter_ns", lambda: start + offset * 1_000_000_000)
    node = Node(
        "work",
        Operator("work", chunks if streaming else work),
        stream=Stream(Last()) if streaming else None,
        timeout=TimeoutPolicy(10),
        retry=RetryPolicy(2, retry_on=(retry_on,)),
    )
    result = await Invocation(Workflow("late-error", (node,), ()), input=7).run()
    if retry_on is UnitTimeoutError:
        assert result.outputs == {"work": 7} and result.errors == ()
        assert calls == [7, 7]
    else:
        assert result.state.status == "failed" and calls == [7]
        assert [(err.phase, err.type) for err in result.errors] == [
            ("timeout", "UnitTimeoutError")
        ]


async def test_kernel_timeout_error_propagates_even_during_timeout_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken_kernel(*args):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as exc:
            raise TimeoutError("kernel defect") from exc

    def identity(value: int) -> int:
        return value

    monkeypatch.setattr(unit, "_invoke", broken_kernel)
    node = Node("work", Operator("work", identity), timeout=TimeoutPolicy(0.02))
    invocation = Invocation(Workflow("kernel-error", (node,), ()), input=1)
    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError, match="kernel defect"):
            await invocation.run()
    assert invocation.result.state.status == "failed"
    assert invocation.result.errors == ()
