"""Stable checkpoint, residency and execution continuity contracts."""

import asyncio
import subprocess
import sys
import weakref
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from autoagent.core import (
    AggregationContext,
    CheckpointError,
    ConditionContext,
    ContextPatch,
    Edge,
    ErrorInfo,
    InputMappingContext,
    Invocation,
    InvocationControlError,
    LoopIteration,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    RuntimeEvent,
    RuntimeEventLevel,
    Stream,
    StreamContext,
    Suspension,
    TimeoutPolicy,
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
    WorkflowCompiler,
)
from autoagent.core.runtime import checkpoint as checkpoint_module

from .event_helpers import handlers


class Sink:
    def __init__(
        self, level: RuntimeEventLevel | None = "full", *, user: bool = False
    ) -> None:
        self.collect_runtime = level is not None
        self.runtime_level = level
        self.collect_user = user
        self.runtime: list[RuntimeEvent] = []
        self.user: list[UserEvent] = []

    def record_runtime(self, event: RuntimeEvent) -> None:
        self.runtime.append(event)

    def record_user(self, event: UserEvent) -> None:
        self.user.append(event)


class Payload:
    def __init__(self, value: int) -> None:
        self.value = value


def identity(value: object) -> object:
    return value


def ask(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(request=value, output=value)


def answer(value: int, response: int) -> int:
    return value + response


def waiting_workflow(**options) -> Workflow:
    operator = Operator("ask", ask, continuations={"answer": answer})
    return Workflow("waiting", (Node("exit", operator, **options),), (), version="v2")


def assert_public_structure(value: object) -> None:
    """Inspect fixtures whose business values also use native containers and scalars."""
    if type(value) is dict:
        for key, item in value.items():
            assert_public_structure(key)
            assert_public_structure(item)
    elif type(value) in (tuple, list, set, frozenset):
        for item in value:
            assert_public_structure(item)
    else:
        assert type(value) in (
            str,
            int,
            float,
            bool,
            type(None),
            ErrorInfo,
            LoopIteration,
        )


async def test_checkpoint_unload_load_created_object_and_close_watch() -> None:
    workflow = Workflow("same", (Node("exit", Operator("identity", identity)),), ())
    payload = Payload(42)
    ref = weakref.ref(payload)
    inv = Invocation(workflow, input=payload)
    del payload
    original_id = inv.id
    saved = inv.checkpoint()
    watchers = inv.watch()
    assert (await anext(watchers)).state.status == "created"
    waiter = asyncio.create_task(anext(watchers))
    await asyncio.sleep(0)
    inv.unload()
    assert ref() is saved["input"]
    for control in (
        lambda: inv.result,
        inv.checkpoint,
        inv.unload,
        lambda: inv.respond({"bad": 1}),
    ):
        with pytest.raises(InvocationControlError):
            control()
    for operation in (inv.run, inv.pause, inv.cancel, lambda: inv.resume({"bad": 1})):
        with pytest.raises(InvocationControlError):
            await operation()
    inv.load(saved)
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(waiter, 1)
    assert inv.id == original_id and inv.result.state.status == "created"
    with pytest.raises(InvocationControlError):
        inv.load(saved)
    assert (await inv.run()).outputs["exit"] is ref()
    assert ref().value == 42
    with pytest.raises(InvocationControlError):
        inv.checkpoint()
    with pytest.raises(InvocationControlError):
        inv.unload()


def test_workflow_version_and_identity_are_validated_atomically() -> None:
    workflow = waiting_workflow()
    ir = WorkflowCompiler().compile(workflow)
    assert ir.version == "v2"
    inv = Invocation(ir, invocation_id="original", input=1)
    other = Invocation(ir, invocation_id="other", input=2).checkpoint()
    saved = inv.checkpoint()
    inv.unload()
    with pytest.raises(CheckpointError, match="Invocation ID"):
        inv.load(other)
    with pytest.raises(CheckpointError, match="ID or Version"):
        inv.load(saved, workflow=replace(workflow, version="v3"))
    with pytest.raises(CheckpointError, match="ID or Version"):
        Invocation.from_checkpoint(replace(workflow, id="other"), saved)
    with pytest.raises(InvocationControlError):
        _ = inv.result
    assert inv.load(saved).id == "original"


async def test_parallel_map_preserves_none_slots_and_accepted_responses() -> None:
    seen = []

    async def entry(value: int) -> Suspension | None:
        seen.append(value)
        await asyncio.sleep(0)
        return ask(value) if value else None

    workflow = Workflow(
        "map",
        (
            Node(
                "exit",
                Operator("ask", entry, continuations={"answer": answer}),
                map=Map(3),
            ),
        ),
        (),
    )
    inv = Invocation(workflow, input=[0, 2, 5])
    pending = (await inv.run()).state.suspensions
    ids = {info.request: sid for sid, info in pending.items()}
    inv.respond({ids[2]: 20})
    saved = inv.checkpoint()
    node = saved["executions"]["exit", ()]
    assert node["output_slots"] == {0: None}
    assert node["input_slots"] == {}
    assert_public_structure(saved)
    inv.unload()
    inv.load(saved)
    assert set(inv.result.state.suspensions) == {ids[5]}
    with pytest.raises(InvocationControlError):
        inv.respond({ids[2]: 0, ids[5]: 0})
    assert (await inv.resume({ids[5]: 50})).outputs == {"exit": [None, 22, 55]}
    assert seen == [0, 2, 5]


@pytest.mark.parametrize("version", [None, True, 0, 2, "1"])
def test_checkpoint_rejects_unknown_structure_version_without_loading(version) -> None:
    inv = Invocation(waiting_workflow(), input=7)
    saved = inv.checkpoint()
    inv.unload()
    with pytest.raises(CheckpointError, match="structure version"):
        inv.load({**saved, "version": version})
    with pytest.raises(InvocationControlError):
        _ = inv.result
    assert inv.load(saved).result.state.status == "created"


@pytest.mark.parametrize(
    "bad_budget", [float("inf"), float("-inf"), float("nan"), -0.1]
)
async def test_checkpoint_rejects_non_finite_or_negative_timeout_budget(
    bad_budget: float,
) -> None:
    wf = waiting_workflow(timeout=TimeoutPolicy(1.0))
    inv = Invocation(wf, input=7)
    [sid] = (await inv.run()).state.suspensions
    saved = inv.checkpoint()
    damaged_waiting = {
        sid: {
            **saved["waiting"][sid],
            "unit": {**saved["waiting"][sid]["unit"], "budget": bad_budget},
        }
    }
    damaged = {**saved, "waiting": damaged_waiting}
    inv.unload()
    with pytest.raises(CheckpointError, match="Timeout budget"):
        Invocation.from_checkpoint(wf, damaged)
    with pytest.raises(CheckpointError, match="Timeout budget"):
        inv.load(damaged)
    with pytest.raises(InvocationControlError):
        _ = inv.result
    assert inv.load(saved).result.state.status == "suspended"


async def test_checkpoint_preserves_native_cyclic_and_shared_values() -> None:
    class Native:
        def __reduce__(self):
            pytest.fail("Core must not encode business data.")

        def __deepcopy__(self, memo):
            pytest.fail("Core must not copy business data.")

    token = Native()
    value = [token]
    value.append(value)

    def park(data):
        return RuntimeAPI.current().suspend(request=data, output=data)

    def finish(output, response):
        assert output is value and response is token
        return output

    op = Operator("park", park, continuations={"finish": finish})
    workflow = Workflow("native", (Node("exit", op),), ())
    inv = Invocation(workflow, input=value, context={"shared": token})
    created = inv.checkpoint()
    assert created["input"] is value and created["context"]["shared"] is token
    [sid] = (await inv.run()).state.suspensions
    parked = inv.checkpoint()
    assert "input" not in parked
    waiting = parked["waiting"][sid]
    assert waiting["request"] is waiting["output"] is value
    inv.respond({sid: token})
    ready = inv.checkpoint()
    inv.unload()
    restored = Invocation.from_checkpoint(workflow, ready)
    output = (await restored.run()).outputs["exit"]
    assert output is value and output[1] is output


async def test_checkpoint_distinguishes_missing_input_and_explicit_none() -> None:
    def no_input():
        return None

    absent = Workflow("missing", (Node("exit", Operator("work", no_input)),), ())
    explicit = Workflow("explicit", (Node("exit", Operator("work", identity)),), ())
    missing = Invocation(absent).checkpoint()
    supplied = Invocation(explicit, input=None).checkpoint()
    assert "input" not in missing and supplied["input"] is None
    assert (await Invocation.from_checkpoint(absent, missing).run()).outputs == {
        "exit": None
    }
    assert (await Invocation.from_checkpoint(explicit, supplied).run()).outputs == {
        "exit": None
    }


@pytest.mark.parametrize("fresh", [False, True])
async def test_restored_context_is_live_only_for_the_new_residency(fresh: bool) -> None:
    def bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"answer": ctx.output}, delete=("pending",))

    op = Operator("ask", ask, continuations={"answer": answer})
    workflow = Workflow(
        "twice",
        (Node("first", op), Node("second", op, output_binding=bind)),
        (Edge("next", "first", "second"),),
    )
    value = Payload(3)
    inv = Invocation(workflow, input=3, context={"pending": value})
    old = inv.result
    [first] = (await inv.run()).state.suspensions
    snapshot = await inv.resume({first: 1})
    [sid] = snapshot.state.suspensions
    saved = inv.checkpoint()
    assert saved["context"]["pending"] is value
    inv.unload()
    with pytest.raises(InvocationControlError):
        await anext(inv.watch())
    restored = Invocation.from_checkpoint(workflow, saved) if fresh else inv.load(saved)
    live = restored.result
    assert live.context["pending"] is value
    result = await restored.resume({sid: 5})
    assert live.context is result.context
    assert result.context == {"answer": 9}
    assert old.context == snapshot.context == saved["context"] == {"pending": value}


def test_unload_keeps_business_value_only_in_external_checkpoint() -> None:
    workflow = Workflow("native", (Node("exit", Operator("work", identity)),), ())
    value = Payload(7)
    ref = weakref.ref(value)
    context_value = Payload(8)
    context_ref = weakref.ref(context_value)
    inv = Invocation(workflow, input=value, context={"kept": context_value})
    del value, context_value
    saved = inv.checkpoint()
    inv.unload()
    assert ref() is saved["input"]
    assert context_ref() is saved["context"]["kept"]
    del saved
    assert ref() is None and context_ref() is None


@pytest.mark.parametrize("mapped", [False, True], ids=["direct", "input-mapping"])
async def test_checkpoint_preserves_native_map_input_subclass(mapped: bool) -> None:
    class MapInput(list[int]):
        pass

    def prepare(ctx: InputMappingContext) -> MapInput:
        return MapInput(ctx.invocation_input)

    def aggregate(ctx: AggregationContext) -> tuple:
        return ctx.inputs, ctx.outputs

    async def run(reload: bool) -> tuple[tuple, list[int]]:
        entries = []

        def entry(value: int) -> int | Suspension:
            entries.append(value)
            return ask(value) if value else 0

        workflow = Workflow(
            "map-list-subclass",
            (
                Node(
                    "exit",
                    Operator("ask", entry, continuations={"answer": answer}),
                    input_mapping=prepare if mapped else None,
                    map=Map(2, aggregate=aggregate),
                ),
            ),
            (),
        )
        inv = Invocation(workflow, input=[0, 7] if mapped else MapInput([0, 7]))
        [sid] = (await inv.run()).state.suspensions
        original_inputs = inv._state.executions["exit", ()].inputs
        if reload:
            saved = inv.checkpoint()
            key = ("exit", ())
            saved_node = saved["executions"][key]
            assert saved_node["input"] is original_inputs
            damaged_node = saved_node.copy()
            del damaged_node["input"]
            inv.unload()
            with pytest.raises(CheckpointError, match="invalid mapped input"):
                inv.load({**saved, "executions": {key: damaged_node}})
            inv.load(saved)
        inputs = inv._state.executions["exit", ()].inputs
        assert (
            inputs is original_inputs and type(inputs) is MapInput and inputs == [0, 7]
        )
        result = await inv.resume({sid: 5})
        return result.outputs["exit"], entries

    assert (
        await run(reload=True) == await run(reload=False) == (((0, 7), (0, 12)), [0, 7])
    )


async def test_checkpoint_retains_redundant_runnable_after_reentrant_response() -> None:
    async def run(reload: bool) -> tuple:
        visited = []
        pause = None

        def entry(value: int) -> Suspension:
            visited.append(("entry", value))
            return ask(value)

        async def continuation(value: int, response: int) -> int | Suspension:
            nonlocal pause
            visited.append(("continuation", response))
            if response == 1:
                # Admit Pause before the drive can consume the runnable hint.
                pause = asyncio.eager_task_factory(
                    asyncio.get_running_loop(), inv.pause()
                )
                assert inv.result.state.status == "pausing"
                return ask(value + response)
            return value + response

        class RespondFirst(Sink):
            def record_runtime(self, event: RuntimeEvent) -> None:
                super().record_runtime(event)
                if (
                    event.event_type == "OperatorCallSuspended"
                    and event.payload["segment_index"] == 1
                ):
                    inv.respond({event.payload["suspension_id"]: 1})

        workflow = Workflow(
            "reentrant-runnable",
            (
                Node(
                    "exit",
                    Operator("ask", entry, continuations={"again": continuation}),
                ),
            ),
            (),
        )
        sink = RespondFirst()
        inv = Invocation(workflow, input=6, **handlers(sink))
        paused = await asyncio.wait_for(inv.run(), 1)
        assert paused.state.status == "paused"
        assert (await pause).state.status == "paused"
        [sid] = paused.state.suspensions
        assert paused.state.suspensions[sid].request == 7
        key = ("exit", ())
        assert list(inv._state.runnable) == [key]
        assert not inv._state.executions[key].pending
        if reload:
            saved = inv.checkpoint()
            inv.unload()
            inv.load(saved, **handlers(sink))
            assert list(inv.result.state.suspensions) == [sid]
            assert list(inv._state.runnable) == [key]
        result = await inv.resume({sid: 5})
        segments = [
            event.payload["segment_index"]
            for event in sink.runtime
            if event.event_type == "OperatorCallStarted"
        ]
        return result.outputs, visited, segments

    assert (
        await run(reload=True)
        == await run(reload=False)
        == (
            {"exit": 12},
            [("entry", 6), ("continuation", 1), ("continuation", 5)],
            [1, 2, 3],
        )
    )


async def test_checkpoint_rejects_missing_runnable_for_pending_response() -> None:
    inv = Invocation(waiting_workflow(), input=3)
    [sid] = (await inv.run()).state.suspensions
    inv.respond({sid: 2})
    malformed = {**inv.checkpoint(), "runnable": ()}
    inv.unload()
    with pytest.raises(CheckpointError, match="runnable"):
        inv.load(malformed)


@pytest.mark.parametrize("level", [None, "basic"], ids=["off", "basic"])
async def test_downgrade_releases_consumed_timing_before_next_checkpoint(
    level: RuntimeEventLevel | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 60_000_000_000
    monkeypatch.setattr(checkpoint_module, "time_ns", lambda: now)
    count = 160
    pause = None

    async def finish(value: int, response: int) -> int:
        nonlocal pause
        if value == count - 2:
            pause = asyncio.eager_task_factory(asyncio.get_running_loop(), inv.pause())
        return value + response

    def ask_peer() -> Suspension:
        return RuntimeAPI.current().suspend(request="peer", output=20)

    def message(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("response", ctx.value)

    workflow = Workflow(
        "release-parked-timing",
        (
            Node("start", Operator("identity", identity)),
            Node(
                "map",
                Operator("ask", ask, continuations={"finish": finish}),
                map=Map(1),
                user_events=UserEvents(responded=message, call_output=message),
            ),
            Node("peer", Operator("ask", ask_peer, continuations={"finish": answer})),
        ),
        (Edge("map", "start", "map"), Edge("peer", "start", "peer")),
    )
    full = Sink(user=True)
    inv = Invocation(workflow, input=list(range(count + 1)), **handlers(full))
    pending = (await inv.run()).state.suspensions
    ids = {info.request: sid for sid, info in pending.items()}
    inv.respond({ids["peer"]: 2, **{ids[index]: 5 for index in range(count)}})
    data = inv.checkpoint()
    inv.unload()
    downgraded = None if level is None else Sink(level)
    inv.load(data, **handlers(downgraded))
    state = inv._state
    key = ("map", ())
    assert len(state.parked_events.nodes[key].unit_queue) == count
    assert set(state.parked_events.nodes) == {key, ("peer", ())}
    parked = await asyncio.wait_for(inv.run(), 1)
    assert (await pause).state.status == parked.state.status == "paused"
    assert parked.outputs == {"peer": 22}
    assert set(parked.state.suspensions) == {ids[count]}
    remaining_timing = {
        node: set(timing.unit_queue)
        for node, timing in state.parked_events.nodes.items()
    }
    assert remaining_timing == {key: {count - 1}}

    # The remaining suspended Unit becomes eligible while detailed timing is off.
    inv.respond({ids[count]: 5})
    saved = inv.checkpoint()
    inv.unload()
    now += 3_000_000_000
    restored = Sink(user=True)
    inv.load(saved, **handlers(restored))
    result = await inv.run()
    assert result.outputs == {"map": list(range(5, count + 6)), "peer": 22}
    started = [
        event for event in restored.runtime if event.event_type == "OperatorCallStarted"
    ]
    assert [event.payload["unit_index"] for event in started] == [count - 1, count]
    assert all(event.payload["segment_index"] == 2 for event in started)
    assert started[0].timing.queue_ns >= 3_000_000_000
    assert started[1].timing is None
    assert [event.event_type for event in restored.runtime] == [
        "InvocationResumed",
        "OperatorCallStarted",
        "OperatorCallCompleted",
        "OperatorCallStarted",
        "OperatorCallCompleted",
        "NodeCompleted",
        "InvocationCompleted",
    ]
    last_runtime = full.runtime[-1] if downgraded is None else downgraded.runtime[-1]
    assert restored.runtime[0].sequence == last_runtime.sequence + 1
    assert restored.user[0].sequence == full.user[-1].sequence + 1


async def test_downgrade_releases_ready_timing_when_node_starts() -> None:
    pause = None

    async def start(value: int) -> int:
        nonlocal pause
        pause = asyncio.eager_task_factory(asyncio.get_running_loop(), inv.pause())
        return value

    workflow = Workflow(
        "release-ready-timing",
        (
            Node("start", Operator("start", start)),
            Node("exit", Operator("ask", ask, continuations={"finish": answer})),
        ),
        (Edge("next", "start", "exit"),),
    )
    inv = Invocation(workflow, input=6, **handlers(Sink()))
    assert (await asyncio.wait_for(inv.run(), 1)).state.status == "paused"
    await pause
    saved = inv.checkpoint()
    inv.unload()
    inv.load(saved)
    assert set(inv._state.parked_events.ready) == {("exit", ())}
    assert (await inv.run()).state.status == "suspended"
    assert inv._state.parked_events.ready == {}


async def test_basic_interval_preserves_queue_clock_for_unclaimed_map_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 60_000_000_000
    monkeypatch.setattr(checkpoint_module, "time_ns", lambda: now)
    pause = None

    async def wait(value: int) -> Suspension:
        nonlocal pause
        if value < 2:
            pause = asyncio.eager_task_factory(asyncio.get_running_loop(), inv.pause())
        return ask(value)

    workflow = Workflow(
        "fresh-map-queue",
        (
            Node(
                "exit",
                Operator("wait", wait, continuations={"finish": answer}),
                map=Map(1),
            ),
        ),
        (),
    )
    inv = Invocation(workflow, input=[0, 1, 2], **handlers(Sink()))
    for sink in (Sink("basic"), Sink("full")):
        assert (await asyncio.wait_for(inv.run(), 1)).state.status == "paused"
        await pause
        saved = inv.checkpoint()
        inv.unload()
        now += 2_000_000_000
        inv.load(saved, **handlers(sink))
    assert (await inv.run()).state.status == "suspended"
    [started] = [
        event for event in sink.runtime if event.event_type == "OperatorCallStarted"
    ]
    assert started.payload["unit_index"] == 2
    assert started.timing.queue_ns >= 4_000_000_000


async def test_checkpoint_rebuilds_join_consumers_and_live_context() -> None:
    steps = []

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        steps.append("bind")
        return ContextPatch(set={"increment": ctx.output + 1}, delete=("old",))

    def join(ctx: InputMappingContext) -> tuple:
        assert "old" not in ctx.context
        return (
            ctx.incoming["left-join"],
            ctx.incoming["right-join"],
            ctx.context["increment"],
        )

    echo = Operator("echo", identity)
    workflow = Workflow(
        "join",
        (
            Node("start", echo, output_binding=bind),
            Node("left", echo),
            Node("right", Operator("ask", ask, continuations={"answer": answer})),
            Node("exit", echo, input_mapping=join),
        ),
        (
            Edge("left", "start", "left"),
            Edge("right", "start", "right"),
            Edge("left-join", "left", "exit"),
            Edge("right-join", "right", "exit"),
        ),
    )
    inv = Invocation(workflow, input=4, context={"old": 10})
    [sid] = (await inv.run()).state.suspensions
    restored = Invocation.from_checkpoint(workflow, inv.checkpoint())
    inv.unload()
    assert (await restored.resume({sid: 10})).outputs == {"exit": (4, 14, 5)}
    assert steps == ["bind"]


async def test_completed_stream_product_and_route_survive_later_suspension() -> None:
    emitted = []

    def stream(count: int) -> Iterator[int]:
        for item in range(count):
            emitted.append(item)
            yield item

    class Sum:
        def initial(self, ctx: StreamContext) -> int:
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            return state + chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    def accepts(ctx: ConditionContext) -> bool:
        return ctx.output >= 0

    workflow = Workflow(
        "stream-checkpoint",
        (
            Node("stream", Operator("stream", stream), stream=Stream(Sum())),
            Node("exit", Operator("ask", ask, continuations={"answer": answer})),
        ),
        (Edge("wait", "stream", "exit", accepts),),
    )
    sink = Sink()
    inv = Invocation(workflow, input=4, **handlers(sink))
    [sid] = (await inv.run()).state.suspensions
    saved = inv.checkpoint()
    inv.unload()
    inv.load(saved)
    assert (await inv.resume({sid: 1})).outputs == {"exit": 7}
    assert emitted == [0, 1, 2, 3]
    assert any(event.event_type == "RoutingResolved" for event in sink.runtime)


@pytest.mark.parametrize(
    "failure_policy", ["continue_running_branch", "continue_running_node"]
)
async def test_checkpoint_preserves_committed_exit_and_failed_work(
    failure_policy: str,
) -> None:
    let_fail = asyncio.Event()

    async def waiting(value: int) -> Suspension:
        await let_fail.wait()
        return ask(value)

    def fail(value: int) -> int:
        raise ValueError("failed peer")

    class ReleaseAfterExit(Sink):
        def record_runtime(self, event: RuntimeEvent) -> None:
            if event.event_type == "NodeFailed":
                let_fail.set()

    echo = Operator("echo", identity)
    workflow = Workflow(
        "completed-peer",
        (
            Node("start", echo),
            Node("finished", echo),
            Node("failed", Operator("fail", fail)),
            Node(
                "pending", Operator("wait", waiting, continuations={"answer": answer})
            ),
        ),
        (
            Edge("done", "start", "finished"),
            Edge("wait", "start", "pending"),
            Edge("failure", "start", "failed"),
        ),
        failure_policy=failure_policy,
    )
    inv = Invocation(workflow, input=4, **handlers(ReleaseAfterExit()))
    result = await asyncio.wait_for(inv.run(), 1)
    [sid] = result.state.suspensions
    assert result.outputs == {"finished": 4} and result.errors[0].node_id == "failed"
    saved = inv.checkpoint()
    inv.unload()
    inv.load(saved)
    assert inv.result.outputs == {"finished": 4}
    assert inv.result.errors == result.errors
    final = await inv.resume({sid: 2})
    assert final.state.status == "failed" and final.errors == result.errors
    assert final.outputs == {"finished": 4, "pending": 6}


async def test_nested_loop_checkpoint_keeps_scope_progress_and_prior_failure() -> None:
    visits = []

    def enter(value: int) -> Suspension:
        visits.append(value)
        return ask(value)

    def inner(ctx: ConditionContext) -> bool:
        return ctx.output % 3 != 0

    def outer(ctx: ConditionContext) -> bool:
        return ctx.output % 3 == 0 and ctx.output < 6

    def done(ctx: ConditionContext) -> bool:
        return ctx.output == 6

    def fail(value: int) -> int:
        raise ValueError("failed sibling")

    echo = Operator("echo", identity)
    workflow = Workflow(
        "nested-checkpoint",
        (
            Node("start", echo),
            Node("outer", echo),
            Node("inner", Operator("ask", enter, continuations={"answer": answer})),
            Node("end", echo),
            Node("broken", Operator("fail", fail)),
        ),
        (
            Edge("enter", "start", "outer"),
            Edge("inner", "outer", "inner"),
            Edge("repeat-inner", "inner", "inner", inner),
            Edge("repeat-outer", "inner", "outer", outer),
            Edge("end", "inner", "end", done),
            Edge("failure", "start", "broken"),
        ),
        failure_policy="continue_running_branch",
    )
    inv = Invocation(workflow, input=0)
    result = await inv.run()
    for _ in range(6):
        assert result.state.status == "suspended"
        assert [(error.node_id, error.message) for error in result.errors] == [
            ("broken", "failed sibling"),
        ]
        [sid] = result.state.suspensions
        saved = inv.checkpoint()
        inv.unload()
        inv.load(saved)
        result = await inv.resume({sid: 1})
    assert result.state.status == "failed"
    assert result.outputs == {"end": 6} and visits == list(range(6))


async def test_checkpoint_management_reentry_and_failure_are_atomic(
    monkeypatch,
) -> None:
    inv = Invocation(waiting_workflow(), input=3)
    [sid] = (await inv.run()).state.suspensions
    other = Invocation(waiting_workflow(), input=1)
    saved = inv.checkpoint()

    def fail_capture(*args):
        assert inv.result.state.status == "suspended"
        assert other.checkpoint()["status"] == "created"
        with pytest.raises(InvocationControlError):
            inv.respond({sid: 40})
        with pytest.raises(InvocationControlError):
            inv.unload()
        raise CheckpointError("capture failure")

    with monkeypatch.context() as patch:
        capture = checkpoint_module.capture
        patch.setattr(
            checkpoint_module,
            "capture",
            lambda *args: fail_capture(*args) if args[2] == inv.id else capture(*args),
        )
        with pytest.raises(CheckpointError, match="capture failure"):
            inv.checkpoint()
    assert set(inv.result.state.suspensions) == {sid}

    inv.unload()

    def fail_restore(*args):
        with pytest.raises(InvocationControlError):
            inv.load(saved)
        raise CheckpointError("restore failure")

    with monkeypatch.context() as patch:
        patch.setattr(checkpoint_module, "restore", fail_restore)
        with pytest.raises(CheckpointError, match="restore failure"):
            inv.load(saved)
    with pytest.raises(InvocationControlError):
        _ = inv.result
    inv.load(saved)
    assert (await inv.resume({sid: 40})).outputs == {"exit": 43}


async def test_stable_status_does_not_allow_management_during_boundary_or_response() -> (
    None
):
    seen = []

    class ReenteringSink(Sink):
        def record_runtime(self, event: RuntimeEvent) -> None:
            if event.event_type in {"InvocationSuspended", "SuspensionResponded"}:
                for action in (inv.checkpoint, inv.unload):
                    with pytest.raises(InvocationControlError):
                        action()
                seen.append(event.event_type)

    inv = Invocation(waiting_workflow(), input=3, **handlers(ReenteringSink()))
    [sid] = (await inv.run()).state.suspensions
    inv.respond({sid: 40})
    assert seen == ["InvocationSuspended", "SuspensionResponded"]
    assert inv.checkpoint()


async def test_load_changes_event_configuration_and_recovers_segment_and_sequences() -> (
    None
):
    contexts: list[UserEventContext] = []

    def again(value: int, response: bool) -> int | Suspension:
        return value if response else ask(value)

    def message(ctx: UserEventContext) -> UserEventSpec:
        contexts.append(ctx)
        return UserEventSpec("progress", ctx.value, persist=ctx.phase == "call_output")

    workflow = Workflow(
        "event-progress",
        (
            Node(
                "exit",
                Operator("ask", ask, continuations={"again": again}),
                user_events=UserEvents(
                    responded=message, suspended=message, call_output=message
                ),
            ),
        ),
        (),
    )
    inv = Invocation(workflow, input=7)
    [first_id] = (await inv.run()).state.suspensions
    [second_id] = (await inv.resume({first_id: False})).state.suspensions
    assert not contexts
    off = inv.checkpoint()
    inv.unload()
    first_sink = Sink(user=True)
    inv.load(off, **handlers(first_sink))
    [third_id] = (await inv.resume({second_id: False})).state.suspensions
    assert [event.sequence for event in first_sink.runtime] == list(range(1, 6))
    assert [(event.sequence, event.type) for event in first_sink.user] == [
        (1, "progress"),
        (2, "progress"),
    ]
    assert all(event.persist is False for event in first_sink.user)
    accepted = contexts[0]
    assert (accepted.phase, accepted.segment_index, accepted.handler_name) == (
        "responded",
        2,
        "again",
    )
    assert accepted.suspension_id == second_id and accepted.value is False
    assert [
        event.payload["segment_index"]
        for event in first_sink.runtime
        if event.event_type.startswith("OperatorCall")
    ] == [3, 3]

    data = inv.checkpoint()
    assert_public_structure(data)
    inv.unload()
    inv.load(data)
    inv.respond({third_id: True})
    assert len(contexts) == 2
    data = inv.checkpoint()
    inv.unload()
    final_sink = Sink(user=True)
    inv.load(data, **handlers(final_sink))
    assert (await inv.run()).outputs == {"exit": 7}
    assert final_sink.runtime[0].sequence == first_sink.runtime[-1].sequence + 1
    assert final_sink.user[0].sequence == first_sink.user[-1].sequence + 1
    [last_event] = final_sink.user
    assert last_event.persist is True
    assert (last_event.invocation_id, last_event.type, last_event.data) == (
        inv.id,
        "progress",
        7,
    )
    assert (
        contexts[-1].phase,
        contexts[-1].segment_index,
        contexts[-1].handler_name,
    ) == (
        "call_output",
        4,
        "again",
    )
    assert all(event.event_type != "NodeStarted" for event in final_sink.runtime)
    assert final_sink.runtime[-1].timing.elapsed_ns is None


async def test_load_rebases_elapsed_and_qualified_queue_without_reducing_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 20_000_000_000
    monkeypatch.setattr(checkpoint_module, "time_ns", lambda: now)
    inv = Invocation(
        waiting_workflow(timeout=TimeoutPolicy(1)), input=6, **handlers(Sink())
    )
    [sid] = (await inv.run()).state.suspensions
    inv.respond({sid: 7})
    saved = inv.checkpoint()
    inv.unload()
    now += 60_000_000_000
    sink = Sink()
    inv.load(saved, **handlers(sink))
    assert (await inv.run()).outputs == {"exit": 13}
    [started] = [
        event for event in sink.runtime if event.event_type == "OperatorCallStarted"
    ]
    [completed] = [
        event for event in sink.runtime if event.event_type == "OperatorCallCompleted"
    ]
    assert started.timing.queue_ns >= 60_000_000_000
    assert 0 <= completed.timing.execution_ns < 1_000_000_000
    assert sink.runtime[-1].timing.elapsed_ns >= 60_000_000_000
    assert sink.runtime[-1].timing.event_overhead_ns < 1_000_000_000


@pytest.mark.parametrize("wall_change", [-10, 31])
async def test_restore_retry_wait_qualification_after_clock_jump(
    monkeypatch: pytest.MonkeyPatch,
    wall_change: int,
) -> None:
    now = 50_000_000_000
    monkeypatch.setattr(checkpoint_module, "time_ns", lambda: now)
    entered = asyncio.Event()
    release = asyncio.Event()
    attempts = 0

    async def work(value: int) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            entered.set()
            await release.wait()
            raise ValueError("retry")
        return value

    workflow = Workflow(
        "retry",
        (Node("exit", Operator("work", work), retry=RetryPolicy(2, 30)),),
        (),
    )
    inv = Invocation(workflow, input=3, **handlers(Sink("basic")))
    driving = asyncio.create_task(inv.run())
    await asyncio.wait_for(entered.wait(), 1)
    pausing = asyncio.create_task(inv.pause())
    await asyncio.sleep(0)
    release.set()
    assert (await asyncio.wait_for(pausing, 1)).state.status == "paused"
    await driving
    saved = inv.checkpoint()
    inv.unload()
    now += wall_change * 1_000_000_000
    sink = Sink("standard")
    inv.load(saved, **handlers(sink))
    if wall_change < 0:
        driving = asyncio.create_task(inv.run())
        await asyncio.sleep(0)
        assert (await inv.pause()).state.status == "paused"
        assert attempts == 1
        await driving
    else:
        assert (await asyncio.wait_for(inv.run(), 1)).outputs == {"exit": 3}
        [started] = [
            event for event in sink.runtime if event.event_type == "OperatorCallStarted"
        ]
        assert 1_000_000_000 <= started.timing.queue_ns < 2_000_000_000
        assert started.payload["attempt"] == 2


def test_checkpoint_file_is_portable_across_processes(tmp_path: Path) -> None:
    source = """
import asyncio
import pickle
import sys
from pathlib import Path
from autoagent.core import Invocation, Node, Operator, RuntimeAPI, Workflow

def ask(value):
    return RuntimeAPI.current().suspend(request=None, output=value)

def answer(value, reply):
    return value + reply

workflow = Workflow("portable", (Node("exit", Operator("ask", ask,
    continuations={"answer": answer})),), (), version="2")

async def main():
    path = Path(sys.argv[2])
    if sys.argv[1] == "save":
        inv = Invocation(workflow, invocation_id="logical-id", input=40)
        [sid] = (await inv.run()).state.suspensions
        inv.respond({sid: 2})
        path.write_bytes(pickle.dumps(inv.checkpoint()))
        inv.unload()
    else:
        inv = Invocation.from_checkpoint(workflow, pickle.loads(path.read_bytes()))
        assert inv.id == "logical-id" and inv.result.state.status == "suspended"
        assert (await inv.run()).outputs == {"exit": 42}

asyncio.run(main())
"""
    path = tmp_path / "portable.pickle"
    for mode in ("save", "load"):
        subprocess.run(
            [sys.executable, "-c", source, mode, str(path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
