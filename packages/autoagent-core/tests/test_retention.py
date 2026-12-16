"""Retention checks observe live payloads and loop state."""

import asyncio
import weakref
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeEvent,
    RuntimeEventLevel,
    Stream,
    StreamContext,
    UserEvent,
    Workflow,
)

from .event_helpers import handlers


@dataclass
class Payload:
    content: str


class DiscardEvents:
    collect_runtime = True
    collect_user = False

    def record_user(self, event: UserEvent) -> None:
        pytest.fail("User Event collection is disabled.")

    runtime_level: RuntimeEventLevel = "full"

    def record_runtime(self, event: RuntimeEvent) -> None:
        pass


@pytest.mark.parametrize("events", [None, DiscardEvents()], ids=["off", "full"])
async def test_output_is_retained_through_join_and_released_after_mapping(
    events,
) -> None:
    mapped = asyncio.Event()
    unblock = asyncio.Event()
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    references = []

    def identity(value: int) -> int:
        return value

    def produce(value: int) -> Payload:
        return Payload(content="x" * 2_000_000)

    def remember(ctx: InputMappingContext) -> int:
        references.append(weakref.ref(ctx.incoming["produce-watch"]))
        return 0

    async def watch(value: int) -> int:
        first_started.set()
        await release_first.wait()
        assert references[0]() is not None
        return 1

    def reduce_payload(ctx: InputMappingContext) -> int:
        assert ctx.incoming["produce-join"] is references[0]()
        return len(ctx.incoming["produce-join"].content)

    async def slow(value: int) -> int:
        mapped.set()
        await unblock.wait()
        return value

    noop = Operator("identity", identity)
    workflow = Workflow(
        "retention",
        (
            Node("enter", noop),
            Node("produce", Operator("produce", produce)),
            Node("watch", Operator("watch", watch), input_mapping=remember),
            Node("join", Operator("slow", slow), input_mapping=reduce_payload),
        ),
        (
            Edge("enter-produce", "enter", "produce"),
            Edge("produce-watch", "produce", "watch"),
            Edge("produce-join", "produce", "join"),
            Edge("watch-join", "watch", "join"),
        ),
    )
    task = asyncio.create_task(Invocation(workflow, input=0, **handlers(events)).run())
    try:
        async with asyncio.timeout(2):
            await first_started.wait()
            release_first.set()
            await mapped.wait()
            assert references[0]() is None
            unblock.set()
            assert (await task).outputs["join"] == 2_000_000
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("edge_failure", [False, True])
@pytest.mark.parametrize("events", [None, DiscardEvents()], ids=["off", "full"])
async def test_failed_join_releases_buffered_payload_before_the_last_input_arrives(
    edge_failure: bool,
    events,
) -> None:
    published = asyncio.Event()
    refs = []
    failed_source_refs = []
    visited = []

    def identity(value: int) -> int:
        return value

    def produce(value: int) -> Payload:
        return Payload(content="x" * 1_000_000)

    def remember(ctx: OutputBindingContext) -> None:
        refs.append(weakref.ref(ctx.output))
        published.set()

    async def fail(value: int) -> Payload:
        await published.wait()
        assert refs[0]() is not None
        if edge_failure:
            return Payload(content="y" * 2_000_000)
        raise ValueError("dependency failed")

    def fail_route(ctx: ConditionContext) -> bool:
        failed_source_refs.append(weakref.ref(ctx.output))
        raise ValueError("dependency failed")

    async def arrive_late(value: int) -> int:
        await published.wait()
        while refs[0]() is not None or any(
            ref() is not None for ref in failed_source_refs
        ):
            await asyncio.sleep(0)
        visited.append("late")
        return value

    def project(ctx: InputMappingContext) -> int:
        payload = ctx.incoming["survives"]
        assert payload is failed_source_refs[0]()
        return len(payload.content)

    def mapping(ctx: InputMappingContext) -> int:
        visited.append("join")
        return 0

    op = Operator("identity", identity)
    workflow = Workflow(
        "failed-join-retention",
        (
            Node("start", op),
            Node("produce", Operator("produce", produce), output_binding=remember),
            Node("bad", Operator("fail", fail)),
            Node("late", Operator("late", arrive_late)),
            Node("join", op, input_mapping=mapping),
            *((Node("survives", op, input_mapping=project),) if edge_failure else ()),
        ),
        (
            Edge("produce", "start", "produce"),
            Edge("fail", "start", "bad"),
            Edge("late", "start", "late"),
            Edge("payload", "produce", "join"),
            Edge("failed", "bad", "join", fail_route if edge_failure else None),
            Edge("last", "late", "join"),
            *((Edge("survives", "bad", "survives"),) if edge_failure else ()),
        ),
        failure_policy="continue_running_branch",
    )
    async with asyncio.timeout(2):
        result = await Invocation(workflow, input=0, **handlers(events)).run()
    assert result.state.status == "failed"
    assert (result.errors[0].node_id, result.errors[0].message) == (
        "bad",
        "dependency failed",
    )
    assert visited == ["late"]
    assert refs[0]() is None
    assert result.outputs == ({"survives": 2_000_000} if edge_failure else {})
    if edge_failure:
        assert result.errors[0].edge_id == "failed"
        [source] = failed_source_refs
        assert source() is None


async def test_cancel_releases_pending_join_payload_before_cleanup_finishes() -> None:
    buffered, committed, error_ready, cleaning, release = (
        asyncio.Event() for _ in range(5)
    )
    intermediate, exits = [], []

    def identity(value: int) -> int:
        return value

    def produce(value: int) -> Payload:
        return Payload(content="x" * 4_000_000)

    def buffer(ctx: OutputBindingContext) -> None:
        intermediate.append(weakref.ref(ctx.output))
        buffered.set()

    def commit(ctx: OutputBindingContext) -> None:
        exits.append(weakref.ref(ctx.output))
        committed.set()

    async def fail_after_publication(value: int) -> int:
        await buffered.wait()
        await committed.wait()
        return value

    def fail(ctx: OutputBindingContext) -> None:
        error_ready.set()
        raise ValueError("confirmed branch failure")

    async def late(value: int) -> int:
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
        return value

    def join(ctx: InputMappingContext) -> int:
        raise AssertionError("the Join never receives its late input")

    echo = Operator("echo", identity)
    payload = Operator("produce", produce)
    workflow = Workflow(
        "cancel-unresolved-join",
        (
            Node("start", echo),
            Node("produce", payload, output_binding=buffer),
            Node("exit", payload, output_binding=commit),
            Node(
                "error", Operator("fail", fail_after_publication), output_binding=fail
            ),
            Node("late", Operator("late", late)),
            Node("join", echo, input_mapping=join),
        ),
        (
            Edge("produce", "start", "produce"),
            Edge("exit", "start", "exit"),
            Edge("error", "start", "error"),
            Edge("late", "start", "late"),
            Edge("payload", "produce", "join"),
            Edge("pending", "late", "join"),
        ),
        failure_policy="continue_running_branch",
    )
    invocation = Invocation(workflow, input=0)
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await error_ready.wait()
        assert intermediate[0]() is not None and exits[0]() is not None
        cancel = tasks.create_task(invocation.cancel())
        try:
            await cleaning.wait()
            assert invocation.result.state.status == "cancelling"
            assert not cancel.done() and not drive.done()
            assert intermediate[0]() is None
            assert exits[0]() is not None
        finally:
            release.set()
    result = cancel.result()
    assert drive.result() is result
    assert result.state.status == "cancelled"
    assert tuple(result.outputs) == ("exit",)
    assert len(result.outputs["exit"].content) == 4_000_000
    assert [error.message for error in result.errors] == ["confirmed branch failure"]


async def test_terminal_context_outlives_execution_until_last_result_is_released() -> (
    None
):
    def work(value: int) -> int:
        return value

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"kept": Payload("final")}, delete=("drop",))

    payload = Payload("initial")
    dropped = weakref.ref(payload)
    inv = Invocation(
        single(Operator("work", work), output_binding=bind),
        input=1,
        context={"drop": payload},
    )
    del payload
    state = weakref.ref(inv._state)
    result = await inv.run()
    assert state() is None and inv._ir is None and dropped() is None
    kept = weakref.ref(result.context["kept"])
    del result
    assert kept() is inv.result.context["kept"]
    final = inv.result
    del inv
    assert kept() is final.context["kept"]
    del final
    assert kept() is None


async def test_failure_diagnostics_do_not_retain_attempt_input() -> None:
    references = []

    def fail(payload: Payload) -> int:
        references.append(weakref.ref(payload))
        raise ValueError("failure with a live input")

    invocation = Invocation(
        single(Operator("fail", fail)),
        input=Payload(content="x" * 1_000_000),
        context={"kept": 1},
    )
    result = await invocation.run()
    assert result.state.status == invocation.result.state.status == "failed"
    assert [error.message for error in result.errors] == ["failure with a live input"]
    assert result.context == {"kept": 1}
    assert references[0]() is None


async def test_paused_and_terminal_observations_share_committed_output() -> None:
    entered, published, release = (asyncio.Event() for _ in range(3))
    snapshots = []

    def identity(value: int) -> int:
        return value

    def produce(value: int) -> Payload:
        return Payload(content="x" * 1_000_000)

    def remember(ctx: OutputBindingContext) -> None:
        snapshots.append(weakref.ref(ctx.output))
        published.set()

    async def peer(value: int) -> int:
        entered.set()
        await release.wait()
        return value

    op = Operator("echo", identity)
    invocation = Invocation(
        Workflow(
            "paused-output-retention",
            (
                Node("start", op),
                Node("large", Operator("produce", produce), output_binding=remember),
                Node("peer", Operator("peer", peer)),
                Node("tail", op),
            ),
            (
                Edge("large", "start", "large"),
                Edge("peer", "start", "peer"),
                Edge("tail", "peer", "tail"),
            ),
        ),
        input=0,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        await entered.wait()
        await published.wait()
        pause = tasks.create_task(invocation.pause())
        await asyncio.sleep(0)
        assert invocation.result.state.status == "pausing"
        release.set()
    boundary = drive.result()
    assert boundary is pause.result() and boundary.state.status == "paused"
    assert set(boundary.outputs) == {"large"}
    assert snapshots[0]() is not None

    result = await invocation.cancel()
    assert result.state.status == invocation.result.state.status == "cancelled"
    assert set(result.outputs) == {"large"}
    assert len(result.outputs["large"].content) == 1_000_000
    assert boundary.state.status == "paused" and set(boundary.outputs) == {"large"}
    assert invocation.result is result
    del result, boundary, drive, pause, tasks
    assert snapshots[0]() is not None
    del invocation
    assert snapshots[0]() is None


def single(operator: Operator, **options: Any) -> Workflow:
    return Workflow("single", (Node("work", operator, **options),), ())


class Last:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return chunk

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


@pytest.mark.parametrize("aggregate_inputs", [False, True])
@pytest.mark.parametrize("events", [None, DiscardEvents()], ids=["off", "full"])
async def test_map_releases_each_input_at_its_last_consumer(
    aggregate_inputs: bool,
    events,
) -> None:
    refs = []

    def map_input(ctx: InputMappingContext) -> list[Payload]:
        return [Payload(content="x" * 1_000_000), Payload(content="small")]

    def generate(data: Payload) -> Iterator[int]:
        if data.content == "small":
            assert (refs[0]() is not None) is aggregate_inputs
        yield 1

    class Remember(Last):
        def initial(self, ctx: StreamContext) -> int:
            if len(ctx.input.content) > 10:
                refs.append(weakref.ref(ctx.input))
            return 0

    def aggregate(ctx: AggregationContext) -> list[int]:
        assert ctx.inputs[0] is refs[0]()
        return list(ctx.outputs)

    result = await Invocation(
        single(
            Operator("stream", generate),
            input_mapping=map_input,
            stream=Stream(Remember()),
            map=Map(1, aggregate if aggregate_inputs else None),
        ),
        input=0,
        **handlers(events),
    ).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["work"] == [1, 1]
    assert refs[0]() is None


async def test_retried_map_releases_aggregate_inputs_and_outputs_before_its_peer() -> (
    None
):
    committed, release = asyncio.Event(), asyncio.Event()
    references = []
    attempts = 0

    def identity(value: int) -> int:
        return value

    def mapped(ctx: InputMappingContext) -> list[Payload]:
        return [Payload(content="x" * 100_000)]

    def work(value: Payload) -> Payload:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError("retry")
        return Payload(content="y" * 100_000)

    def aggregate(ctx: AggregationContext) -> int:
        references.extend(weakref.ref(item) for item in (*ctx.inputs, *ctx.outputs))
        return 1

    def published(ctx: OutputBindingContext) -> None:
        committed.set()

    async def peer(value: int) -> int:
        await release.wait()
        return value

    workflow = Workflow(
        "retry-retention",
        (
            Node("start", Operator("source", identity)),
            Node(
                "map",
                Operator("work", work),
                map=Map(1, aggregate),
                input_mapping=mapped,
                output_binding=published,
                retry=RetryPolicy(2, backoff_seconds=0.002),
            ),
            Node("peer", Operator("peer", peer)),
        ),
        (Edge("map", "start", "map"), Edge("peer", "start", "peer")),
    )
    invocation = Invocation(workflow, input=7)
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        drive = tasks.create_task(invocation.run())
        try:
            await committed.wait()
            assert invocation.result.outputs == {"map": 1}
            assert attempts == 2 and not drive.done()
            assert len(references) == 2 and all(ref() is None for ref in references)
        finally:
            release.set()
    assert drive.result().outputs == {"map": 1, "peer": 7}


@pytest.mark.parametrize("settle", ["consume", "cancel"])
async def test_full_event_does_not_keep_accepted_response_after_settlement(
    settle: str,
) -> None:
    from autoagent.core import RuntimeAPI, Suspension

    references = []

    class ObserveResponse(DiscardEvents):
        def record_runtime(self, event: RuntimeEvent) -> None:
            if event.event_type == "SuspensionResponded":
                [response] = event.data.values()
                references.append(weakref.ref(response))

    def ask() -> Suspension:
        return RuntimeAPI.current().suspend(request=None, output=1)

    def finish(value: int, response: Payload) -> int:
        return value + len(response.content)

    inv = Invocation(
        single(Operator("ask", ask, continuations={"finish": finish})),
        **handlers(ObserveResponse()),
    )
    stopped = await inv.run()
    [key] = stopped.state.suspensions
    inv.respond({key: Payload(content="x" * 1_000_000)})
    [response] = references
    assert response() is not None
    if settle == "consume":
        assert (await inv.run()).outputs == {"work": 1_000_001}
    else:
        assert (await inv.cancel()).state.status == "cancelled"
    assert response() is None
