"""Iterator execution, stream contracts, and cancellation cleanup."""

import asyncio
import time
import weakref
from collections.abc import AsyncIterator, Iterable, Iterator
from typing import Any, cast

import pytest
from pydantic import BaseModel

from autoagent.core import (
    AggregationContext,
    Invocation,
    Map,
    Node,
    Operator,
    OperatorContract,
    RetryPolicy,
    RuntimeAPI,
    RuntimeEvent,
    RuntimeEventLevel,
    Stream,
    StreamContext,
    Suspension,
    TimeoutPolicy,
    ValueContract,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)


def single(operator: Operator, **options: Any) -> Workflow:
    return Workflow("single", (Node("work", operator, **options),), ())


class Last:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return chunk

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


@pytest.mark.parametrize("mode", ["sync", "async", "async-suppresses-cancellation"])
async def test_empty_stream_does_not_finish_after_attempt_deadline(mode: str) -> None:
    events = []

    def sync_stream(value: int) -> Iterator[int]:
        events.append("iterate")
        try:
            time.sleep(0.05)
            yield from ()
        finally:
            events.append("closed")

    async def async_stream(value: int) -> AsyncIterator[int]:
        events.append("iterate")
        try:
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                if mode == "async":
                    raise
            if value < 0:
                yield value
        finally:
            events.append("closed")

    class TrackFinish(Last):
        def finish(self, ctx: StreamContext, state: int) -> int:
            events.append("finish")
            return state

    result = await Invocation(
        single(
            Operator("empty", sync_stream if mode == "sync" else async_stream),
            stream=Stream(TrackFinish()),
            timeout=TimeoutPolicy(0.02),
        ),
        input=0,
    ).run()
    assert result.state.status == "failed"
    assert (result.errors[0].phase, result.errors[0].type) == (
        "timeout",
        "UnitTimeoutError",
    )
    assert events == ["iterate", "closed"]


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("failure_phase", ["chunk_contract", "stream_reducer"])
async def test_stream_chunk_or_reducer_failure_closes_without_retry(
    asynchronous: bool, failure_phase: str
) -> None:
    events = []

    def chunk(value: int) -> int:
        return (
            cast(int, "invalid chunk") if failure_phase == "chunk_contract" else value
        )

    def sync_stream(value: int) -> Iterator[int]:
        events.append("opened")
        try:
            yield chunk(value)
            events.append("overread")
        finally:
            events.append("closed")

    async def async_stream(value: int) -> AsyncIterator[int]:
        events.append("opened")
        try:
            yield chunk(value)
            events.append("overread")
        finally:
            await asyncio.sleep(0)
            events.append("closed")

    class RejectChunk(Last):
        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            events.append("add")
            raise ValueError("reducer failed")

        def finish(self, ctx: StreamContext, state: int) -> int:
            events.append("finish")
            return state

    result = await Invocation(
        single(
            Operator("produce", async_stream if asynchronous else sync_stream),
            stream=Stream(RejectChunk()),
            retry=RetryPolicy(3),
        ),
        input=1,
    ).run()
    assert result.state.status == "failed"
    assert result.errors[0].phase == failure_phase
    if failure_phase == "chunk_contract":
        assert result.errors[0].type == "ContractError"
        assert events == ["opened", "closed"]
    else:
        assert result.errors[0].type == "ValueError"
        assert events == ["opened", "add", "closed"]


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("iteration_fails", [False, True], ids=["complete", "unwind"])
async def test_stream_close_error_respects_the_original_failure(
    asynchronous: bool, iteration_fails: bool
) -> None:
    events = []

    def read(end: type[Exception]) -> int:
        events.append("read")
        if iteration_fails:
            raise ValueError("iteration failed")
        raise end

    def close() -> None:
        events.append("close")
        raise RuntimeError("close failed")

    class SyncIterator:
        def __iter__(self) -> Iterator[int]:
            return self

        def __next__(self) -> int:
            return read(StopIteration)

        def close(self) -> None:
            close()

    class AsyncIteratorWithClose:
        def __aiter__(self) -> AsyncIterator[int]:
            return self

        async def __anext__(self) -> int:
            return read(StopAsyncIteration)

        async def aclose(self) -> None:
            await asyncio.sleep(0)
            close()

    def sync_stream(value: int) -> Iterator[int]:
        return SyncIterator()

    def async_stream(value: int) -> AsyncIterator[int]:
        return AsyncIteratorWithClose()

    class TrackFinish(Last):
        def finish(self, ctx: StreamContext, state: int) -> int:
            events.append("finish")
            return state

    result = await Invocation(
        single(
            Operator("produce", async_stream if asynchronous else sync_stream),
            stream=Stream(TrackFinish()),
        ),
        input=1,
    ).run()
    assert result.state.status == "failed"
    assert result.errors[0].phase == "operator"
    if iteration_fails:
        assert (result.errors[0].type, result.errors[0].message) == (
            "ValueError",
            "iteration failed",
        )
        assert events == ["read", "close"]
    else:
        assert (result.errors[0].type, result.errors[0].message) == (
            "RuntimeError",
            "close failed",
        )
        assert events == ["read", "finish", "close"]


async def test_stream_iterable_factory_and_final_aggregation_contract() -> None:
    def produce(value: int) -> Iterable[int]:
        return [value, value + 1]

    def aggregate(ctx: AggregationContext) -> str:
        return str(sum(ctx.outputs))

    node = Operator("stream", produce)
    ir = WorkflowCompiler().compile(
        single(node, stream=Stream(Last()), map=Map(2, aggregate))
    )
    assert ir.nodes[0].unit_output_contract.annotation is int
    assert ir.nodes[0].output_contract.annotation is str
    assert (await Invocation(ir, input=[1, 2]).run()).outputs["work"] == "5"


async def test_repeated_external_cancellation_waits_for_stream_cleanup() -> None:
    started = asyncio.Event()
    cleaning = asyncio.Event()
    proceed = asyncio.Event()
    closed = asyncio.Event()

    async def values(value: int) -> AsyncIterator[int]:
        try:
            yield value
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await proceed.wait()
            closed.set()

    task = asyncio.create_task(
        Invocation(
            single(Operator("stream", values), stream=Stream(Last()), map=Map(1)),
            input=[1],
        ).run()
    )
    async with asyncio.timeout(2):
        await started.wait()
        task.cancel()
        await cleaning.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed.is_set()


class Chunk(BaseModel):
    number: int


async def test_map_of_streams_restores_contract_typed_chunks_and_outputs() -> None:
    chunk_contract = ValueContract(Chunk)
    output_contract = ValueContract(list[list[Chunk]])

    async def send(value: int) -> AsyncIterator[Chunk]:
        yield Chunk(number=value)
        await asyncio.sleep(0)
        yield Chunk(number=value + 1)

    class Collect:
        def initial(self, ctx: StreamContext) -> list[dict[str, int]]:
            return []

        def add(
            self, ctx: StreamContext, state: list[dict[str, int]], chunk: Chunk
        ) -> list[dict[str, int]]:
            state.append(chunk_contract.serialize(chunk))
            return state

        def finish(
            self, ctx: StreamContext, state: list[dict[str, int]]
        ) -> list[Chunk]:
            return [chunk_contract.deserialize(item) for item in state]

    result = await Invocation(
        single(Operator("send", send), map=Map(2), stream=Stream(Collect())),
        input=[4, 9],
    ).run()
    assert result.state.status == "completed", result.errors
    saved = output_contract.serialize(result.outputs["work"])
    assert saved == [[{"number": 4}, {"number": 5}], [{"number": 9}, {"number": 10}]]
    assert output_contract.deserialize(saved) == result.outputs["work"]
    assert type(result.outputs["work"][1][0]) is Chunk


async def test_reducer_result_still_rejects_runtime_objects() -> None:
    finished = []

    def produce(value: int) -> Iterable[int]:
        try:
            yield value
        finally:
            finished.append(True)

    class InvalidState(Last):
        def add(self, ctx: StreamContext, state: int, chunk: int) -> Any:
            return asyncio.Event()

        def finish(self, ctx: StreamContext, state: Any) -> Any:
            return state

    result = await Invocation(
        single(Operator("produce", produce), stream=Stream(InvalidState())), input=1
    ).run()
    assert result.state.status == "failed"
    assert result.errors[0].phase == "output_contract"
    assert finished == [True]


class Accumulator(BaseModel):
    items: list[int]


async def test_retry_gets_fresh_dto_state_and_unchanged_mutable_input() -> None:
    attempts = []
    states = []
    chunk_views = []

    async def produce(value: list[int]) -> AsyncIterator[list[int]]:
        attempts.append(list(value))
        value.append(99)
        chunk = [value[0]]
        yield chunk
        chunk[0] += 1
        if len(attempts) == 1:
            raise ValueError("retry")
        yield chunk

    class Collect:
        def initial(self, ctx: StreamContext) -> Accumulator:
            state = Accumulator(items=[])
            states.append(state)
            return state

        def add(
            self, ctx: StreamContext, state: Accumulator, chunk: list[int]
        ) -> Accumulator:
            assert state is states[-1]
            with pytest.raises(TypeError):
                chunk[0] = -1
            chunk_views.append(chunk)
            state.items.append(chunk[0])
            return state

        def finish(self, ctx: StreamContext, state: Accumulator) -> list[int]:
            assert state is states[-1]
            return state.items

    original = [3]
    result = await Invocation(
        single(
            Operator("produce", produce), stream=Stream(Collect()), retry=RetryPolicy(2)
        ),
        input=original,
    ).run()
    assert result.state.status == "completed", result.errors
    assert attempts == [[3], [3]]
    assert states[0] is not states[1]
    assert [state.items for state in states] == [[3], [3, 4]]
    assert [list(chunk) for chunk in chunk_views] == [[3], [3], [4]]
    assert result.outputs["work"] == [3, 4]
    assert original == [3]


@pytest.mark.parametrize("level", [None, "full"], ids=["off", "full"])
async def test_unretained_chunk_is_released_before_next_async_read(
    level: RuntimeEventLevel | None,
) -> None:
    references = []
    records = []

    class Record:
        def __init__(self, level: RuntimeEventLevel) -> None:
            self.level = level

        def append(self, event: RuntimeEvent) -> None:
            records.append(event)

    async def send(value: int) -> AsyncIterator[Chunk]:
        yield Chunk(number=value)
        await asyncio.sleep(0)
        assert references[0]() is None
        yield Chunk(number=value + 1)

    class Remember(Last):
        def add(self, ctx: StreamContext, state: int, chunk: Chunk) -> int:
            references.append(weakref.ref(chunk))
            return chunk.number

    result = await Invocation(
        single(Operator("send", send), stream=Stream(Remember())),
        input=2,
        event_sink=Record(level) if level is not None else None,
    ).run()
    assert result.outputs["work"] == 3
    assert all(reference() is None for reference in references)
    if level is not None:
        [completed] = [
            event for event in records if event.event_type == "OperatorCallCompleted"
        ]
        assert completed.payload["chunk_count"] == 2 and completed.data == 3


@pytest.mark.parametrize(
    "phase", ["unannotated-entry", "any-entry", "unannotated-continuation"]
)
async def test_stream_accepts_indeterminate_intermediate_returns_with_explicit_contract(
    phase: str,
) -> None:
    events = []

    def entry(value: int):
        return RuntimeAPI.current().suspend(
            request="finish", output=value, continuation="finish"
        )

    def any_entry(value: int) -> Any:
        return entry(value)

    def begin(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(
            request="middle", output=value, continuation="middle"
        )

    async def middle(output: int, response: int):
        await asyncio.sleep(0)
        return RuntimeAPI.current().suspend(
            request="finish", output=output + response, continuation="finish"
        )

    def finish(output: int, response: int) -> Iterator[int]:
        yield output
        yield response

    class Sum(Last):
        def initial(self, ctx: StreamContext) -> int:
            events.append(("initial", ctx.input))
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            events.append(("chunk", chunk))
            return state + chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            events.append(("finish", state))
            return state

    handler = {
        "unannotated-entry": entry,
        "any-entry": any_entry,
        "unannotated-continuation": begin,
    }[phase]
    continuations = {"finish": finish}
    if phase == "unannotated-continuation":
        continuations["middle"] = middle
    contract = OperatorContract(
        ValueContract(int), ValueContract(int), ValueContract(int)
    )
    invocation = Invocation(
        single(
            Operator("stream", handler, contract, continuations), stream=Stream(Sum())
        ),
        input=4,
    )
    result = await invocation.run()
    if phase == "unannotated-continuation":
        assert result.state.status == "suspended" and events == []
        [(key, request)] = result.state.suspensions.items()
        assert request.request == "middle"
        result = await invocation.resume({key: 3})
    assert result.state.status == "suspended" and events == []
    [(key, request)] = result.state.suspensions.items()
    assert request.request == "finish"
    result = await invocation.resume({key: 5})
    expected_input = 7 if phase == "unannotated-continuation" else 4
    assert result.state.status == "completed" and result.errors == ()
    assert result.outputs == {"work": expected_input + 5}
    assert events == [
        ("initial", 4),
        ("chunk", expected_input),
        ("chunk", 5),
        ("finish", expected_input + 5),
    ]


def test_streaming_continuation_rejects_an_incompatible_terminal_declaration() -> None:
    def entry(value: int) -> int | Suspension:
        return value

    def finish(output: int, response: int) -> Iterator[int]:
        yield output + response

    contract = OperatorContract(
        ValueContract(int), ValueContract(int), ValueContract(int)
    )
    with pytest.raises(
        WorkflowCompileError, match="must finish with a streaming handler"
    ):
        WorkflowCompiler().compile(
            single(
                Operator("stream", entry, contract, {"finish": finish}),
                stream=Stream(Last()),
            )
        )


@pytest.mark.parametrize("phase", ["entry", "continuation", "inconsistent-annotation"])
async def test_stream_cannot_complete_from_an_ordinary_return(phase: str) -> None:
    calls, reduced = [], []

    def early(value: int):
        calls.append("entry")
        return value

    def inaccurate(value: int) -> Suspension:
        return cast(Suspension, early(value))

    def entry(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(
            request=None, output=value, continuation="middle"
        )

    def middle(output: int, response: int) -> Any:
        calls.append("middle")
        return output + response

    def finish(output: int, response: int) -> Iterator[int]:
        yield output + response

    class TrackReducer(Last):
        def initial(self, ctx: StreamContext) -> int:
            reduced.append(ctx.input)
            return super().initial(ctx)

    continuations = {"finish": finish}
    if phase == "continuation":
        continuations["middle"] = middle
    handler = {
        "entry": early,
        "continuation": entry,
        "inconsistent-annotation": inaccurate,
    }[phase]
    contract = OperatorContract(
        ValueContract(int), ValueContract(int), ValueContract(int)
    )
    invocation = Invocation(
        single(
            Operator("stream", handler, contract, continuations),
            stream=Stream(TrackReducer()),
            retry=RetryPolicy(3),
        ),
        input=4,
    )
    result = await invocation.run()
    if phase == "continuation":
        assert result.state.status == "suspended"
        [key] = result.state.suspensions
        result = await invocation.resume({key: 5})
    assert result.state.status == "failed"
    assert result.outputs == {} and result.state.suspensions == {}
    assert reduced == [] and calls == (
        ["middle"] if phase == "continuation" else ["entry"]
    )
    assert [error.phase for error in result.errors] == ["operator_contract"]


@pytest.mark.parametrize("timed", [False, True], ids=["untimed", "timed"])
@pytest.mark.parametrize(
    "kind", ["awaitable-int", "coroutine", "generator", "async-generator"]
)
async def test_undeclared_results_are_rejected_and_closed(
    kind: str, timed: bool
) -> None:
    closed = []

    class AwaitableInt(int):
        def __await__(self) -> Iterator[None]:
            pytest.fail("An undeclared awaitable should not be awaited.")
            yield from ()

        def close(self) -> None:
            closed.append("awaitable-int")

    async def coroutine() -> int:
        pytest.fail("An undeclared coroutine should not be awaited.")

    def stream() -> Iterator[int]:
        try:
            yield 1
        finally:
            closed.append("generator")

    async def async_stream() -> AsyncIterator[int]:
        try:
            yield 1
        finally:
            closed.append("async-generator")

    async def work() -> int:
        if kind == "awaitable-int":
            return AwaitableInt(1)
        if kind == "coroutine":
            return cast(int, coroutine())
        if kind == "generator":
            source = stream()
            next(source)
        else:
            source = async_stream()
            await anext(source)
        return cast(int, source)

    result = await Invocation(
        single(Operator("work", work), timeout=TimeoutPolicy(2) if timed else None)
    ).run()
    assert result.state.status == "failed" and not result.outputs
    assert [err.phase for err in result.errors] == ["operator_contract"]
    assert closed == ([] if kind == "coroutine" else [kind])
