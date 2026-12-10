"""Recovery prototype exercised against the real Invocation and Scheduler."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic import BaseModel

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    Edge,
    InputMappingContext,
    Invocation,
    InvocationControlError,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    RuntimeEvent,
    Stream,
    StreamContext,
    Suspension,
    TimeoutPolicy,
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
)
from autoagent.core.runtime._recovery import (
    RecoveryRecorder,
    RecoveryWriteError,
    read,
    rebuild,
    restore,
    seal,
)

VERSION = "test-v1"
MODES = ("full", "delta", "hybrid")


def record(mode="delta", *, wall_clock=None):
    history = []
    options = {} if wall_clock is None else {"wall_clock": wall_clock}
    return history, RecoveryRecorder(
        mode, VERSION, lambda entry: history.append(seal(entry)), interval=3, **options
    )


def identity(value: int) -> int:
    return value


def add(value: int, response: int) -> int:
    return value + response


def ask(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(request={"value": value}, output=value)


class DTO(BaseModel):
    value: int


async def test_every_commit_matches_all_strategies_and_hooks_run_only_if_uncommitted():
    histories = []
    calls = []

    def source(value: int) -> DTO:
        calls.append("source")
        return DTO(value=value)

    def bind(ctx: OutputBindingContext) -> None:
        calls.append("binding")
        ctx.context["kept"] = ctx.output.value
        ctx.context["nullable"] = None

    def condition(ctx: ConditionContext) -> bool:
        calls.append("edge")
        return ctx.context["nullable"] is None

    async def tail(value: DTO) -> None:
        await asyncio.sleep(0)
        calls.append(f"tail:{value.value}")

    graph = Workflow(
        "chain",
        (
            Node("a", Operator("a", source), output_binding=bind),
            Node("b", Operator("b", tail)),
        ),
        (Edge("edge", "a", "b", condition),),
    )
    for mode in MODES:
        history, recorder = record(mode)
        result = await Invocation(
            graph, invocation_id="chain", input=7, _recovery=recorder
        ).run()
        assert result.outputs == {"b": None}
        histories.append(history)
    reference = [rebuild(histories[0], i)[1] for i in range(1, len(histories[0]) + 1)]
    assert all(
        [rebuild(history, i)[1] for i in range(1, len(history) + 1)] == reference
        for history in histories[1:]
    )

    expected = [
        ["source", "binding", "edge", "tail:7"],
        ["binding", "edge", "tail:7"],
        ["tail:7"],
        [],
        [],
        [],
    ]
    for history in histories:
        for point, actions in enumerate(expected, 1):
            calls.clear()
            resumed = restore(graph, history, target=point, version=VERSION)
            output = (
                await resumed.run()
                if resumed.result.state.status != "completed"
                else resumed.result
            )
            assert output.outputs == {"b": None} and not output.errors
            assert calls == actions


@pytest.mark.parametrize("mode", MODES)
async def test_parallel_commit_preserves_claimed_segment_and_suspended_peer(mode):
    release_a = asyncio.Event()
    release_b = asyncio.Event()
    b_started = asyncio.Event()
    observed = asyncio.Event()
    effects = []

    async def a(value: int) -> int:
        await release_a.wait()
        effects.append("a")
        return value + 1

    async def b(value: int) -> int:
        effects.append("b-start")
        b_started.set()
        await release_b.wait()
        return value + 2

    def c(value: int) -> Suspension:
        effects.append("c")
        return ask(value)

    op = Operator("id", identity)
    graph = Workflow(
        "parallel",
        (
            Node("start", op),
            Node("a", Operator("a", a)),
            Node("b", Operator("b", b)),
            Node("c", Operator("c", c, continuations={"add": add})),
        ),
        tuple(Edge(node, "start", node) for node in ("a", "b", "c")),
    )
    history = []

    def append(entry):
        history.append(seal(entry))
        if entry["kind"] == "node_settled" and effects[-1:] == ["a"]:
            observed.set()

    original = Invocation(
        graph, input=4, _recovery=RecoveryRecorder(mode, VERSION, append, interval=4)
    )
    running = asyncio.create_task(original.run())
    async with asyncio.timeout(2):
        try:
            await b_started.wait()
            while not original.result.state.suspensions:
                await asyncio.sleep(0)
            release_a.set()
            await observed.wait()
            assert not running.done() and original.result.outputs == {"a": 5}
            [request] = original.result.state.suspensions
            checkpoint = history.copy()
            fork = restore(graph, checkpoint, version=VERSION, fork=True)
            [fork_request] = fork.result.state.suspensions
            assert fork_request != request and fork.id != original.id
            with pytest.raises(InvocationControlError):
                fork.respond({request: 10})
            fork.respond({fork_request: 10})
            recovery_task = asyncio.create_task(fork.run())
            while effects.count("b-start") != 2:
                await asyncio.sleep(0)
            assert effects.count("a") == effects.count("c") == 1
            assert request in original.result.state.suspensions
        finally:
            release_a.set()
            release_b.set()
            await running
    result = await recovery_task
    assert result.outputs == {"a": 5, "b": 6, "c": 14}
    assert (await original.resume({request: 1})).outputs == {"a": 5, "b": 6, "c": 5}


class Sum:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return state + chunk

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


@pytest.mark.parametrize("mode", MODES)
async def test_partial_map_stream_and_last_unit_to_aggregation_gap(mode):
    units = []
    aggregations = []

    async def chunks(value: int) -> AsyncIterator[int]:
        units.append(value)
        for _ in range(3):
            await asyncio.sleep(0)
            yield value

    def combine(ctx: AggregationContext) -> list[int]:
        aggregations.append(ctx.context["scale"])
        return [
            a + b * ctx.context["scale"]
            for a, b in zip(ctx.inputs, ctx.outputs, strict=True)
        ]

    graph = Workflow(
        "map",
        (
            Node(
                "end", Operator("op", chunks), map=Map(2, combine), stream=Stream(Sum())
            ),
        ),
        (),
    )
    history, recorder = record(mode)
    result = await Invocation(
        graph, input=[1, 2, 3, 4], context={"scale": 2}, _recovery=recorder
    ).run()
    assert result.outputs == {"end": [7, 14, 21, 28]}
    points = [
        index
        for index, entry in enumerate(history, 1)
        if read(entry)["kind"] == "segment_output"
    ]
    assert len(points) == 4
    for completed, point in enumerate(points, 1):
        units.clear()
        aggregations.clear()
        clone = restore(graph, history, target=point, version=VERSION)
        assert (await clone.run()).outputs == result.outputs
        assert sorted(units) == list(range(completed + 1, 5))
        assert aggregations == [2]


@pytest.mark.parametrize("mode", MODES)
async def test_suspension_responses_multiple_segments_and_atomicity(mode):
    def again(value: int, response: int) -> int | Suspension:
        if response == 0:
            return ask(value + 1)
        return value + response

    graph = Workflow(
        "waiting",
        (Node("end", Operator("ask", ask, continuations={"add": again}), map=Map(3)),),
        (),
    )
    journal, recorder = record(mode)
    original = Invocation(graph, input=[3, 5, 7], _recovery=recorder)
    parked = await original.run()
    assert parked.state.status == "suspended"
    first, second, third = parked.state.suspensions
    length = len(journal)
    with pytest.raises(InvocationControlError):
        original.respond({first: 100, second: "invalid"})
    assert len(journal) == length
    original.respond({first: 0, second: 10})
    assert [read(entry)["kind"] for entry in journal[length:]] == ["responses"]
    clone = restore(graph, journal, version=VERSION)
    assert list(clone.result.state.suspensions) == [third]
    with pytest.raises(InvocationControlError):
        clone.respond({first: 1})
    observed = await clone.run()
    later = next(sid for sid in observed.state.suspensions if sid != third)
    assert (await clone.resume({later: 1, third: 20})).outputs == {"end": [5, 15, 27]}
    assert list(original.result.state.suspensions) == [third]


@pytest.mark.parametrize("mode", MODES)
async def test_retry_deadline_includes_elapsed_wall_time(mode):
    attempts = []
    clock = 100.0

    def operation(value: int) -> int:
        attempts.append(value)
        if len(attempts) == 1:
            raise ValueError("retry now")
        return value

    graph = Workflow(
        "retry",
        (
            Node(
                "end",
                Operator("op", operation),
                retry=RetryPolicy(2, 30),
                timeout=TimeoutPolicy(1),
            ),
        ),
        (),
    )
    journal, recorder = record(mode, wall_clock=lambda: clock)
    invocation = Invocation(graph, input=9, _recovery=recorder)
    driving = asyncio.create_task(invocation.run())
    async with asyncio.timeout(2):
        while len(journal) < 2:
            await asyncio.sleep(0)
        assert read(journal[1])["kind"] == "segment_retry"
        await invocation.cancel()
        await driving
        clock += 31
        restored = restore(
            graph,
            journal,
            target=2,
            version=VERSION,
            recorder=RecoveryRecorder(mode, VERSION, None, wall_clock=lambda: clock),
        )
        assert (await restored.run()).outputs == {"end": 9}
    assert attempts == [9, 9]


class EventProbe:
    runtime_event_enabled = True
    user_event_enabled = True
    runtime_level = "standard"

    def __init__(self, sync):
        self.sync = sync
        self.runtime = []
        self.user = []

    def append_runtime_event(self, event: RuntimeEvent) -> None:
        self.runtime.append(event)
        self.sync(event)

    def append_user_event(self, event: UserEvent) -> None:
        self.user.append(event)


@pytest.mark.parametrize(
    "boundary",
    [
        "NodeStarted",
        "InputMapped",
        "Aggregated",
        "OutputBound",
        "NodeCompleted",
        "Condition",
    ],
)
async def test_sync_reentry_recovers_only_uncommitted_hook_stages(boundary):
    parked = asyncio.Event()
    work = asyncio.Event()
    calls = []

    def park(value: int) -> Suspension:
        parked.set()
        return ask(value)

    async def trigger(value: int) -> int:
        await parked.wait()
        await work.wait()
        return value

    def mapping(ctx: InputMappingContext) -> list[int]:
        calls.append("mapping")
        return [ctx.incoming["go"]]

    def aggregate(ctx: AggregationContext) -> int:
        calls.append("aggregate")
        return sum(ctx.outputs)

    def binding(ctx: OutputBindingContext) -> None:
        calls.append("binding")
        ctx.context["done"] = ctx.output

    def first(ctx: ConditionContext) -> bool:
        calls.append("first")
        return True

    def second(ctx: ConditionContext) -> bool:
        if boundary == "Condition" and not captured:
            respond()
        calls.append("second")
        return True

    def message(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("result", ctx.value)

    op = Operator("id", identity)
    graph = Workflow(
        "hook-reentry",
        (
            Node("start", op),
            Node("gate", Operator("trigger", trigger)),
            Node("park", Operator("park", park, continuations={"add": add})),
            Node(
                "map",
                op,
                map=Map(1, aggregate),
                input_mapping=mapping,
                output_binding=binding,
                user_events=UserEvents(node_output=message),
            ),
            Node("a", op),
            Node("b", op),
        ),
        (
            Edge("park", "start", "park"),
            Edge("gate", "start", "gate"),
            Edge("go", "gate", "map"),
            Edge("first", "map", "a", first),
            Edge("second", "map", "b", second),
        ),
    )
    history, recorder = record()
    captured = []

    def respond():
        [sid] = invocation.result.state.suspensions
        invocation.respond({sid: 4})
        captured.extend(history)

    def sync(event):
        if event.event_type == boundary and event.payload.get("node_id") == "map":
            respond()

    sink = EventProbe(sync)
    invocation = Invocation(graph, input=3, event_sink=sink, _recovery=recorder)
    work.set()
    assert (await invocation.run()).outputs == {"park": 7, "a": 3, "b": 3}
    assert read(captured[-1])["kind"] == "responses"
    calls.clear()
    recovered_sink = EventProbe(lambda _: None)
    recovered = restore(graph, captured, version=VERSION, event_sink=recovered_sink)
    assert (await recovered.run()).outputs == {"park": 7, "a": 3, "b": 3}
    assert (
        calls
        == {
            "NodeStarted": ["mapping", "aggregate", "binding", "first", "second"],
            "InputMapped": ["aggregate", "binding", "first", "second"],
            "Aggregated": ["binding", "first", "second"],
            "OutputBound": ["first", "second"],
            "NodeCompleted": ["first", "second"],
            "Condition": ["second"],
        }[boundary]
    )
    progress = rebuild(captured)[1]["progress"]
    assert recovered_sink.runtime[0].sequence == progress[-2] + 1
    assert all(e.event_type != "InvocationCreated" for e in recovered_sink.runtime)


async def test_failed_persistence_propagates_and_corrupt_history_cannot_resume(
    tmp_path: Path,
):
    calls = []

    def operator(value: int) -> int:
        calls.append(value)
        return value

    graph = Workflow("failed-write", (Node("end", Operator("op", operator)),), ())
    file = tmp_path / "created.record"

    def disk(record):
        if record["kind"] != "created":
            raise OSError("simulated broken disk")
        file.write_bytes(seal(record))

    with pytest.raises(RecoveryWriteError, match="commit 2") as raised:
        await Invocation(
            graph, input=8, _recovery=RecoveryRecorder("delta", VERSION, disk)
        ).run()
    assert isinstance(raised.value.__cause__, OSError)
    [first] = [file.read_bytes()]
    assert (await restore(graph, [first], version=VERSION).run()).outputs == {"end": 8}
    assert calls == [8, 8]
    for bad in ([first[:-2]], [first, first]):
        with pytest.raises(ValueError):
            restore(graph, bad, version=VERSION)
    with pytest.raises(ValueError, match="incompatible"):
        restore(graph, [first], version="old")
    invalid = read(first)
    invalid.update(commit=2, full=False, put={}, remove=["not-present"])
    with pytest.raises(ValueError, match="Invalid recovery operation"):
        rebuild([first, seal(invalid)])


@pytest.mark.parametrize("shared", [False, True])
async def test_every_nested_and_shared_header_commit_recovers_with_derived_indexes(
    shared,
):
    def inc(value: int) -> int:
        return value + 1

    def again(ctx: ConditionContext) -> bool:
        return ctx.output % 2 == 1

    def leave(ctx: ConditionContext) -> bool:
        return ctx.output % 2 == 0

    def more(ctx: ConditionContext) -> bool:
        return ctx.output < 4

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= 4

    op = Operator("id", identity)
    if not shared:
        graph = Workflow(
            "nested",
            (
                Node("start", op),
                Node("outer", op),
                Node("inner", op),
                Node("work", Operator("inc", inc)),
                Node("latch", op),
                Node("exit", op),
            ),
            (
                Edge("start", "start", "outer"),
                Edge("open", "outer", "inner"),
                Edge("work", "inner", "work"),
                Edge("inner-back", "work", "inner", again),
                Edge("inner-exit", "work", "latch", leave),
                Edge("outer-back", "latch", "outer", more),
                Edge("out", "latch", "exit", done),
            ),
        )
        answer = 4
    else:

        def zero(ctx: ConditionContext) -> bool:
            return ctx.output == 0

        def one(ctx: ConditionContext) -> bool:
            return ctx.output == 1

        def reject(ctx: ConditionContext) -> bool:
            return False

        def join(ctx: InputMappingContext) -> int:
            assert ctx.incoming["seed"] == 0
            return ctx.incoming["b-out"]

        advance = Operator("inc", inc)
        graph = Workflow(
            "shared",
            (
                Node("start", op),
                Node("h", op),
                Node("a", advance),
                Node("b", advance),
                Node("exit", op, input_mapping=join),
            ),
            (
                Edge("enter", "start", "h"),
                Edge("seed", "start", "exit"),
                Edge("to-a", "h", "a", zero),
                Edge("to-b", "h", "b", one),
                Edge("a-back", "a", "h"),
                Edge("b-back", "b", "h", reject),
                Edge("a-out", "a", "exit", reject),
                Edge("b-out", "b", "exit"),
            ),
        )
        answer = 2
    histories = []
    for mode in MODES:
        history, recorder = record(mode)
        result = await Invocation(
            graph, input=0, invocation_id="loop", _recovery=recorder
        ).run()
        assert result.outputs == {"exit": answer}
        histories.append(history)
    for point in range(1, len(histories[0]) + 1):
        expected = rebuild(histories[0], point)[1]
        for history in histories:
            assert rebuild(history, point)[1] == expected
            recovered = restore(graph, history, version=VERSION, target=point)
            if recovered.result.state.status == "completed":
                output = recovered.result
            else:
                output = await recovered.run()
            assert output.outputs == {"exit": answer} and not output.errors


@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
async def test_restore_before_and_after_real_failure_policy_selection(policy):
    entered = asyncio.Event()
    release = asyncio.Event()
    closed = []

    async def broken(value: int) -> int:
        await entered.wait()
        raise ValueError("expected failure")

    async def peer(value: int) -> int:
        entered.set()
        try:
            await release.wait()
            return value + 1
        finally:
            closed.append(True)

    op = Operator("id", identity)
    graph = Workflow(
        "failure",
        (
            Node("start", op),
            Node("bad", Operator("bad", broken)),
            Node("peer", Operator("peer", peer)),
        ),
        (Edge("bad", "start", "bad"), Edge("peer", "start", "peer")),
        failure_policy=policy,
    )
    history, probe = record()
    driving = asyncio.create_task(Invocation(graph, input=1, _recovery=probe).run())
    async with asyncio.timeout(2):
        try:
            while not any(read(item)["kind"] == "segment_failed" for item in history):
                await asyncio.sleep(0)
            point = next(
                n
                for n, item in enumerate(history, 1)
                if read(item)["kind"] == "segment_failed"
            )
            recovered = restore(graph, history, version=VERSION, target=point)
            release.set()
            reloaded, original = await asyncio.gather(recovered.run(), driving)
        finally:
            release.set()
            await driving
    assert reloaded.state.status == original.state.status == "failed"
    assert original.errors == reloaded.errors
    assert (
        original.outputs
        == reloaded.outputs
        == ({} if policy == "fail_fast" else {"peer": 2})
    )
    terminal = restore(graph, history, version=VERSION, fork=True)
    assert (
        terminal.result.state.status == "failed"
        and terminal.result.errors == original.errors
    )
    with pytest.raises(InvocationControlError):
        await terminal.run()
    assert closed


async def test_empty_map_uses_node_commit_and_preserves_legal_none():
    def aggregate(ctx: AggregationContext) -> None:
        assert ctx.inputs == ctx.outputs == ()

    graph = Workflow(
        "empty", (Node("end", Operator("op", identity), map=Map(16, aggregate)),), ()
    )
    history, recorder = record()
    assert (await Invocation(graph, input=[], _recovery=recorder).run()).outputs == {
        "end": None
    }
    assert [read(item)["kind"] for item in history] == [
        "created",
        "node_settled",
        "boundary",
    ]
    checkpoint = restore(graph, history, target=2, version=VERSION)
    assert (await checkpoint.run()).outputs == {"end": None}


async def test_typed_dto_presence_and_json_reserved_keys_survive_encoding():
    from pydantic import Field

    class DefaultDTO(BaseModel):
        value: int
        default: int = Field(4, validate_default=True)
        nested: dict[str, int]

    def produce(value: int) -> list[DefaultDTO]:
        return [
            DefaultDTO(value=value, nested={"$recovery.dto": 3, "$recovery.map": 9})
        ]

    def verify(ctx: OutputBindingContext) -> None:
        [item] = ctx.output
        assert item.model_dump(exclude_unset=True) == {
            "value": 7,
            "nested": {"$recovery.dto": 3, "$recovery.map": 9},
        }
        assert ctx.context["collision"] == {"$recovery.dto": 2}

    graph = Workflow(
        "dto", (Node("end", Operator("dto", produce), output_binding=verify),), ()
    )
    history, recorder = record()
    await Invocation(
        graph, input=7, context={"collision": {"$recovery.dto": 2}}, _recovery=recorder
    ).run()
    clone = restore(graph, history, version=VERSION, target=2)
    [item] = (await clone.run()).outputs["end"]
    assert item.model_fields_set == {"value", "nested"}


async def test_counting_recorder_does_not_keep_the_last_consumed_snapshot():
    import weakref

    consumed = asyncio.Event()
    release = asyncio.Event()
    observed = []

    def produce(value: int) -> DTO:
        return DTO(value=value)

    def mapping(ctx: InputMappingContext) -> int:
        payload = ctx.incoming["link"]
        observed.append(weakref.ref(payload))
        return payload.value

    async def run(value: int) -> int:
        consumed.set()
        await release.wait()
        return value

    graph = Workflow(
        "liveness",
        (
            Node("start", Operator("dto", produce)),
            Node("exit", Operator("consumer", run), input_mapping=mapping),
        ),
        (Edge("link", "start", "exit"),),
    )
    kinds = []
    recorder = RecoveryRecorder(
        "delta", VERSION, lambda item: kinds.append(item["kind"])
    )
    driving = asyncio.create_task(Invocation(graph, input=8, _recovery=recorder).run())
    await asyncio.wait_for(consumed.wait(), 1)
    try:
        assert observed[0]() is None
        assert kinds == ["created", "segment_output", "node_settled"]
    finally:
        release.set()
        result = await driving
    assert result.outputs == {"exit": 8}


async def test_cancelled_stream_is_not_reopened_from_a_cancel_request():
    started, closed = asyncio.Event(), asyncio.Event()
    calls = []

    async def stream(value: int) -> AsyncIterator[int]:
        calls.append(value)
        try:
            yield value
            started.set()
            await asyncio.Future()
        finally:
            closed.set()

    graph = Workflow(
        "cancel-stream",
        (Node("end", Operator("stream", stream), stream=Stream(Sum())),),
        (),
    )
    history, recorder = record()
    invocation = Invocation(graph, input=7, _recovery=recorder)
    drive = asyncio.create_task(invocation.run())
    await asyncio.wait_for(started.wait(), 1)
    assert (await invocation.cancel()).state.status == "cancelled"
    assert (await drive).state.status == "cancelled" and closed.is_set()
    index = next(
        index
        for index, item in enumerate(history, 1)
        if read(item)["kind"] == "cancel_requested"
    )
    clone = restore(graph, history, version=VERSION, target=index)
    assert clone.result.state.status == "paused"
    assert (await clone.run()).state.status == "cancelled"
    assert calls == [7]


async def test_pause_boundary_retains_accepted_suspension_for_later_drive():
    graph = Workflow(
        "paused", (Node("end", Operator("ask", ask, continuations={"add": add})),), ()
    )
    history, recorder = record()
    invocation = Invocation(graph, input=2, _recovery=recorder)
    result = await invocation.run()
    [sid] = result.state.suspensions
    assert (await invocation.pause()).state.status == "paused"
    invocation.respond({sid: 4})
    clone = restore(graph, history, version=VERSION)
    assert clone.result.state.status == "paused" and not clone.result.state.suspensions
    assert (await clone.run()).outputs == {"end": 6}
    assert invocation.result.state.status == "paused"


async def test_response_write_failure_exposes_the_last_reliable_suspension():
    graph = Workflow(
        "write-response",
        (Node("end", Operator("ask", ask, continuations={"add": add})),),
        (),
    )
    history = []

    def persist(item):
        if item["kind"] == "responses":
            raise OSError("response transaction rolled back")
        history.append(seal(item))

    invocation = Invocation(
        graph, input=2, _recovery=RecoveryRecorder("hybrid", VERSION, persist)
    )
    parked = await invocation.run()
    [sid] = parked.state.suspensions
    with pytest.raises(RecoveryWriteError):
        invocation.respond({sid: 7})
    assert invocation.result.state.status == "failed"
    assert not invocation.result.state.suspensions
    recovered = restore(graph, history, version=VERSION)
    assert tuple(recovered.result.state.suspensions) == (sid,)
    assert (await recovered.resume({sid: 3})).outputs == {"end": 5}


async def test_restored_continuation_uses_the_remaining_attempt_budget():
    async def begin(value: int) -> Suspension:
        await asyncio.sleep(0.04)
        return ask(value)

    async def finish(value: int, answer: int) -> int:
        await asyncio.sleep(0.07)
        return value + answer

    graph = Workflow(
        "remaining-budget",
        (
            Node(
                "end",
                Operator("ask", begin, continuations={"finish": finish}),
                timeout=TimeoutPolicy(0.095),
            ),
        ),
        (),
    )
    history, recorder = record()
    invocation = Invocation(graph, input=7, _recovery=recorder)
    paused = await invocation.run()
    [sid] = paused.state.suspensions
    recovered = restore(graph, history, version=VERSION)
    result = await recovered.resume({sid: 1})
    assert result.state.status == "failed"
    assert [error.type for error in result.errors] == ["UnitTimeoutError"]


@pytest.mark.parametrize("boundary", ["suspended", "paused"])
async def test_failed_stable_boundary_write_invalidates_live_requests(boundary):
    graph = Workflow(
        "boundary-write",
        (Node("end", Operator("ask", ask, continuations={"add": add})),),
        (),
    )
    history = []

    def persist(item):
        if item["kind"] == "boundary" and item["put"]["progress"][0] == boundary:
            raise OSError("boundary write failed")
        history.append(seal(item))

    invocation = Invocation(
        graph, input=2, _recovery=RecoveryRecorder("delta", VERSION, persist)
    )
    if boundary == "paused":
        assert (await invocation.run()).state.status == "suspended"
    with pytest.raises(RecoveryWriteError):
        if boundary == "paused":
            await invocation.pause()
        else:
            await invocation.run()
    assert invocation.result.state.status == "failed"
    assert not invocation.result.state.suspensions
    restored = restore(graph, history, version=VERSION)
    assert restored.result.state.status in ("suspended", "paused")
    [sid] = restored.result.state.suspensions
    assert (await restored.resume({sid: 3})).outputs == {"end": 5}
