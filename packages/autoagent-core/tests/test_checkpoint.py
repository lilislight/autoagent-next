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
    Codec,
    ConditionContext,
    ContextPatch,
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
    RuntimeEventLevel,
    SerializationError,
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


class Sink:
    def __init__(
        self, level: RuntimeEventLevel | None = "full", *, user: bool = False
    ) -> None:
        self.runtime_event_enabled = level is not None
        self.runtime_level = level
        self.user_event_enabled = user
        self.runtime: list[RuntimeEvent] = []
        self.user: list[UserEvent] = []

    def append_runtime_event(self, event: RuntimeEvent) -> None:
        self.runtime.append(event)

    def append_user_event(self, event: UserEvent) -> None:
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


async def test_checkpoint_unload_load_created_object_and_close_watch() -> None:
    codec = Codec()
    codec.register(
        Payload, type_id="test.payload", encode=lambda p: p.value, decode=Payload
    )
    workflow = Workflow("same", (Node("exit", Operator("identity", identity)),), ())
    payload = Payload(42)
    ref = weakref.ref(payload)
    inv = Invocation(workflow, input=payload)
    del payload
    original_id = inv.id
    saved = inv.checkpoint(codec=codec)
    watchers = inv.watch()
    assert (await anext(watchers)).state.status == "created"
    waiter = asyncio.create_task(anext(watchers))
    await asyncio.sleep(0)
    inv.unload()
    assert ref() is None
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
    with pytest.raises(SerializationError):
        inv.load(saved)
    inv.load(saved, codec=codec)
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(waiter, 1)
    assert inv.id == original_id and inv.result.state.status == "created"
    with pytest.raises(InvocationControlError):
        inv.load(saved, codec=codec)
    assert (await inv.run()).outputs["exit"].value == 42
    with pytest.raises(InvocationControlError):
        inv.checkpoint(codec=codec)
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
    with pytest.raises(SerializationError, match="Invocation ID"):
        inv.load(other)
    with pytest.raises(SerializationError, match="ID or Version"):
        inv.load(saved, workflow=replace(workflow, version="v3"))
    with pytest.raises(SerializationError, match="ID or Version"):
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
    inv.unload()
    inv.load(saved)
    assert set(inv.result.state.suspensions) == {ids[5]}
    with pytest.raises(InvocationControlError):
        inv.respond({ids[2]: 0, ids[5]: 0})
    assert (await inv.resume({ids[5]: 50})).outputs == {"exit": [None, 22, 55]}
    assert seen == [0, 2, 5]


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
    inv = Invocation(workflow, input=4, event_sink=sink)
    [sid] = (await inv.run()).state.suspensions
    saved = inv.checkpoint()
    inv.unload()
    inv.load(saved)
    assert (await inv.resume({sid: 1})).outputs == {"exit": 7}
    assert emitted == [0, 1, 2, 3]
    assert any(event.event_type == "RoutingResolved" for event in sink.runtime)
    assert [
        RuntimeEvent.from_json(event.to_json()) for event in sink.runtime
    ] == sink.runtime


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
        def append_runtime_event(self, event: RuntimeEvent) -> None:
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
    inv = Invocation(workflow, input=4, event_sink=ReleaseAfterExit())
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


async def test_encoding_and_decoding_reentry_cannot_change_target() -> None:
    def entry(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request=Payload(value), output=value)

    workflow = Workflow(
        "reentry",
        (Node("exit", Operator("ask", entry, continuations={"answer": answer})),),
        (),
    )
    inv = Invocation(workflow, input=3)
    [sid] = (await inv.run()).state.suspensions
    other = Invocation(waiting_workflow(), input=1)
    codec = Codec()

    def encode(payload: Payload) -> int:
        assert inv.result.state.status == "suspended"
        assert other.checkpoint()
        with pytest.raises(InvocationControlError):
            inv.respond({sid: 40})
        with pytest.raises(InvocationControlError):
            inv.unload()
        raise ValueError("encoding failure")

    codec.register(Payload, type_id="test.payload", encode=encode, decode=Payload)
    with pytest.raises(SerializationError, match="Could not encode"):
        inv.checkpoint(codec=codec)
    assert set(inv.result.state.suspensions) == {sid}

    normal = Codec()
    normal.register(
        Payload, type_id="test.payload", encode=lambda p: p.value, decode=Payload
    )
    saved = inv.checkpoint(codec=normal)
    inv.unload()
    failing_decoder = Codec()

    def decode(value: int) -> Payload:
        with pytest.raises(InvocationControlError):
            inv.load(saved, codec=normal)
        raise ValueError("decoding failure")

    failing_decoder.register(
        Payload, type_id="test.payload", encode=lambda p: p.value, decode=decode
    )
    with pytest.raises(SerializationError, match="Could not decode"):
        inv.load(saved, codec=failing_decoder)
    with pytest.raises(InvocationControlError):
        _ = inv.result
    inv.load(saved, codec=normal)
    assert (await inv.resume({sid: 40})).outputs == {"exit": 43}


async def test_stable_status_does_not_allow_management_during_boundary_or_response() -> (
    None
):
    seen = []

    class ReenteringSink(Sink):
        def append_runtime_event(self, event: RuntimeEvent) -> None:
            if event.event_type in {"InvocationSuspended", "SuspensionResponded"}:
                for action in (inv.checkpoint, inv.unload):
                    with pytest.raises(InvocationControlError):
                        action()
                assert RuntimeEvent.from_json(event.to_json()) == event
                seen.append(event.event_type)

    inv = Invocation(waiting_workflow(), input=3, event_sink=ReenteringSink())
    [sid] = (await inv.run()).state.suspensions
    inv.respond({sid: 40})
    assert seen == ["InvocationSuspended", "SuspensionResponded"]
    assert inv.checkpoint()


async def test_load_changes_event_configuration_and_recovers_segment_and_sequences() -> (
    None
):
    def again(value: int, response: bool) -> int | Suspension:
        return value if response else ask(value)

    def message(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("progress", ctx.value)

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
    off = inv.checkpoint()
    inv.unload()
    first_sink = Sink(user=True)
    inv.load(off, event_sink=first_sink)
    [third_id] = (await inv.resume({second_id: False})).state.suspensions
    assert [event.sequence for event in first_sink.runtime] == list(range(1, 6))
    assert first_sink.user[0].phase == "responded"
    assert (first_sink.user[0].segment_index, first_sink.user[0].handler_name) == (
        2,
        "again",
    )
    assert [
        event.payload["segment_index"]
        for event in first_sink.runtime
        if event.event_type.startswith("OperatorCall")
    ] == [3, 3]

    data = inv.checkpoint()
    inv.unload()
    inv.load(data)
    inv.respond({third_id: True})
    data = inv.checkpoint()
    inv.unload()
    final_sink = Sink(user=True)
    inv.load(data, event_sink=final_sink)
    assert (await inv.run()).outputs == {"exit": 7}
    assert final_sink.runtime[0].sequence == first_sink.runtime[-1].sequence + 1
    assert final_sink.user[0].sequence == first_sink.user[-1].sequence + 1
    assert final_sink.user[0].segment_index == 4
    assert all(event.event_type != "NodeStarted" for event in final_sink.runtime)
    assert final_sink.runtime[-1].timing.elapsed_ns is None


async def test_load_rebases_elapsed_and_qualified_queue_without_reducing_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 20_000_000_000
    monkeypatch.setattr(checkpoint_module, "time_ns", lambda: now)
    inv = Invocation(
        waiting_workflow(timeout=TimeoutPolicy(1)), input=6, event_sink=Sink()
    )
    [sid] = (await inv.run()).state.suspensions
    inv.respond({sid: 7})
    saved = inv.checkpoint()
    inv.unload()
    now += 60_000_000_000
    sink = Sink()
    inv.load(saved, event_sink=sink)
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
    inv = Invocation(workflow, input=3, event_sink=Sink("basic"))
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
    inv.load(saved, event_sink=sink)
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
        path.write_text(inv.checkpoint(), encoding="utf-8")
        inv.unload()
    else:
        inv = Invocation.from_checkpoint(workflow, path.read_text(encoding="utf-8"))
        assert inv.id == "logical-id" and inv.result.state.status == "suspended"
        assert (await inv.run()).outputs == {"exit": 42}

asyncio.run(main())
"""
    path = tmp_path / "portable.json"
    for mode in ("save", "load"):
        subprocess.run(
            [sys.executable, "-c", source, mode, str(path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
