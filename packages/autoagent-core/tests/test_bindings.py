"""Invocation-local dependencies, segment ownership and nested invocation boundaries."""

import asyncio
import threading
import weakref
from collections.abc import AsyncIterator, Callable
from types import MappingProxyType
from typing import Any

import pytest

from autoagent.core import (
    AggregationContext,
    CheckpointError,
    ConditionContext,
    ContractError,
    Edge,
    InputMappingContext,
    Invocation,
    InvocationControlError,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeAPI,
    RuntimeEvent,
    Stream,
    StreamContext,
    SubWorkflow,
    Suspension,
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
    WorkflowCompiler,
)


def single(
    entry: Callable[..., Any], finish: Callable[..., Any] | None = None, **options: Any
) -> Workflow:
    continuations = {"finish": finish} if finish else {}
    op = Operator("work", entry, continuations=continuations)
    return Workflow("single", (Node("exit", op, **options),), ())


class Service:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls = 0

    def close(self) -> None:
        pytest.fail("Only the owner may close the service.")


def ask(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(
        request=value, output=value, continuation="finish"
    )


def answer(value: int, reply: int) -> int:
    return value + reply


async def test_top_level_copy_shared_empty_and_explicit_business_output() -> None:
    def expose() -> object:
        return RuntimeAPI.current().bindings

    workflow = single(expose)
    empty = (await Invocation(workflow).run()).outputs["exit"]
    assert isinstance(empty, MappingProxyType) and not empty
    for bindings in (None, {}):
        assert (await Invocation(workflow, bindings=bindings).run()).outputs[
            "exit"
        ] is empty

    service = Service()
    source = {"service": service, "": None}
    inv = Invocation(workflow, bindings=source)
    source.clear()
    service.calls += 1
    view = (await inv.run()).outputs["exit"]
    assert isinstance(view, MappingProxyType)
    assert view["service"] is service and view["service"].calls == 1
    assert view[""] is None
    with pytest.raises(TypeError):
        view["service"] = None


class Name(str):
    pass


@pytest.mark.parametrize("invalid", [[], 1, {1: None}, {Name("key"): None}])
async def test_invalid_bindings_are_rejected_before_publication(invalid: Any) -> None:
    wf = single(ask, answer)
    with pytest.raises(ContractError):
        Invocation(wf, input=1, bindings=invalid)
    inv = Invocation(wf, input=1)
    saved = inv.checkpoint()
    inv.unload()
    with pytest.raises(ContractError):
        Invocation.from_checkpoint(wf, saved, bindings=invalid)
    with pytest.raises(ContractError):
        inv.load(saved, bindings=invalid)
    with pytest.raises(InvocationControlError):
        _ = inv.result
    service = Service()
    ref = weakref.ref(service)
    with pytest.raises(CheckpointError):
        inv.load({**saved, "version": 42}, bindings={"service": service})
    del service
    assert ref() is None
    inv.load(saved)
    assert (await inv.run()).state.status == "suspended"


async def test_concurrent_invocations_share_ir_and_subworkflow_but_not_bindings() -> (
    None
):
    barrier = asyncio.Barrier(4)

    async def nested() -> int:
        await barrier.wait()
        return RuntimeAPI.current().bindings["offset"]

    async def work(value: int) -> int:
        api = RuntimeAPI.current()
        offset = await nested()
        assert RuntimeAPI.current() is api
        return value + offset

    child = single(work, map=Map(2))
    ir = WorkflowCompiler().compile(
        Workflow("root", (SubWorkflow("child", child),), ())
    )
    async with asyncio.timeout(3):
        a, b = await asyncio.gather(
            *(
                Invocation(ir, input=[1, 2], bindings={"offset": offset}).run()
                for offset in (10, 20)
            )
        )
    assert a.outputs == {"child/exit": [11, 12]}
    assert b.outputs == {"child/exit": [21, 22]}


async def test_loop_reuses_one_view_across_segments() -> None:
    views = []

    def advance(value: int) -> int:
        views.append(RuntimeAPI.current().bindings)
        return value + views[-1]["increment"]

    def identity(value: int) -> int:
        return value

    op = Operator("id", identity)
    wf = Workflow(
        "loop",
        (Node("start", op), Node("step", Operator("step", advance)), Node("end", op)),
        (
            Edge("enter", "start", "step"),
            Edge("back", "step", "step", lambda ctx: ctx.output < 3),
            Edge("leave", "step", "end", lambda ctx: ctx.output >= 3),
        ),
    )
    result = await Invocation(wf, input=0, bindings={"increment": 1}).run()
    assert result.outputs == {"end": 3}
    assert len(views) == 3 and all(view is views[0] for view in views)


async def test_stream_hooks_and_chunk_delivery_share_stream_access() -> None:
    seen = []

    def check(phase: str) -> None:
        api = RuntimeAPI.current()
        assert api.bindings["stream"] == 7
        with pytest.raises(ContractError, match="streaming"):
            api.suspend(request=1, output=1)
        seen.append((phase, api))

    async def generate() -> AsyncIterator[int]:
        await asyncio.sleep(0)
        check("generate")
        yield 5

    class Last:
        def initial(self, ctx: StreamContext) -> int:
            check("initial")
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            check("add")
            return chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            check("finish")
            return state

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        check("mapper")
        return UserEventSpec("item", ctx.value)

    def handler(event: UserEvent) -> None:
        check("handler")

    wf = single(generate, stream=Stream(Last()), user_events=UserEvents(chunk=mapper))
    result = await Invocation(
        wf, bindings={"stream": 7}, user_event_handler=handler
    ).run()
    assert result.outputs == {"exit": 5}
    assert [phase for phase, _ in seen] == [
        "initial",
        "generate",
        "mapper",
        "handler",
        "add",
        "finish",
    ]
    assert all(api is seen[0][1] for _, api in seen)


@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize("rebind", [False, True])
async def test_restore_rebinds_only_the_new_residency(
    fresh: bool, rebind: bool
) -> None:
    retained = []

    def start(value: int) -> Suspension:
        api = RuntimeAPI.current()
        api.bindings["service"].calls += 1
        suspension = ask(value)
        retained.extend((api, suspension))
        return suspension

    def finish(value: int, reply: int) -> int:
        with pytest.raises(ContractError):
            _ = retained[0].bindings
        bindings = RuntimeAPI.current().bindings
        if not rebind:
            assert not bindings
            return value
        return value + bindings["offset"] + reply

    wf = single(start, finish)
    service = Service()
    ref = weakref.ref(service)
    inv = Invocation(wf, input=1, bindings={"service": service})
    del service
    old = inv.result
    created = inv.checkpoint()
    boundary = await inv.run()
    suspended = inv.checkpoint()
    assert ref().calls == 1
    [sid] = boundary.state.suspensions
    with pytest.raises(ContractError):
        _ = retained[0].bindings
    await inv.pause()
    saved = inv.checkpoint()
    for checkpoint in (created, suspended, saved):
        assert "bindings" not in checkpoint and checkpoint["version"] == 1
    inv.unload()
    assert ref() is None
    assert old.state.status == "paused" and boundary.state.status == "suspended"
    kwargs = {"bindings": {"offset": 10}} if rebind else {}
    restored = (
        Invocation.from_checkpoint(wf, saved, **kwargs)
        if fresh
        else inv.load(saved, **kwargs)
    )
    if rebind:
        kwargs["bindings"].clear()
    assert (await restored.resume({sid: 2})).outputs == {"exit": 13 if rebind else 1}


async def test_background_task_and_expired_api_cannot_retain_access_or_service() -> (
    None
):
    release = asyncio.Event()
    checked = asyncio.Event()
    tasks = []

    async def child(api: RuntimeAPI) -> None:
        with pytest.raises(ContractError):
            RuntimeAPI.current()
        with pytest.raises(ContractError):
            _ = api.bindings
        checked.set()
        await release.wait()
        with pytest.raises(ContractError):
            _ = api.bindings

    async def parent() -> int:
        api = RuntimeAPI.current()
        tasks.append(asyncio.create_task(child(api)))
        await checked.wait()
        return api.bindings["service"].calls

    service = Service()
    ref = weakref.ref(service)
    inv = Invocation(single(parent), bindings={"service": service})
    del service
    try:
        async with asyncio.timeout(3):
            result = await inv.run()
        assert result.outputs == {"exit": 0}
        assert not tasks[0].done()
        assert ref() is None
    finally:
        release.set()
        await asyncio.gather(*tasks)


@pytest.mark.parametrize("path", ["completed", "failed", "cancel", "native"])
async def test_terminal_release_with_observers_and_full_events(path: str) -> None:
    entered = asyncio.Event()
    retained = []
    runtime_events = []
    user_events = []

    async def work(value: int) -> int:
        api = RuntimeAPI.current()
        retained.append(api)
        api.bindings["service"].calls += 1
        if path == "failed":
            raise ValueError("business failure")
        if path in ("cancel", "native"):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                retained.append(api.bindings["service"].calls)
        return value

    def message(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("output", ctx.value)

    service = Service()
    ref = weakref.ref(service)
    inv = Invocation(
        single(work, user_events=UserEvents(node_output=message)),
        input=5,
        context={"public": True},
        bindings={"service": service},
        runtime_event_handler=runtime_events.append,
        runtime_event_level="full",
        user_event_handler=user_events.append,
    )
    del service
    watch = inv.watch()
    old = await anext(watch)
    async with asyncio.timeout(3):
        drive = asyncio.create_task(inv.run())
        if path in ("cancel", "native"):
            await entered.wait()
            if path == "native":
                drive.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await drive
            else:
                assert await inv.cancel() is await drive
            assert retained[1] == 1
        else:
            assert await drive is inv.result
    final = await anext(watch)
    assert final is inv.result
    assert (
        final.state.status
        == old.state.status
        == ("cancelled" if path in ("native", "cancel") else path)
    )
    assert ref() is None
    with pytest.raises(ContractError):
        _ = retained[0].bindings
    assert not hasattr(final, "bindings")
    assert final.context == {"public": True}
    assert runtime_events[0].data == {"input": 5, "context": {"public": True}}
    assert [e.data for e in user_events] == ([5] if path == "completed" else [])
    await watch.aclose()


async def test_nested_drive_isolates_hooks_and_events_but_not_observation() -> None:
    seen = set()

    def isolated(label: str) -> None:
        with pytest.raises(ContractError):
            RuntimeAPI.current()
        with pytest.raises(ContractError):
            _ = outer_api.bindings
        with pytest.raises(ContractError):
            outer_api.suspend(request=1, output=1)
        seen.add(label)

    def record(event: RuntimeEvent) -> None:
        isolated(event.event_type)

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        isolated(ctx.phase)
        return UserEventSpec(ctx.phase, ctx.value)

    def deliver(event: UserEvent) -> None:
        isolated("user:" + event.type)

    def prepare(ctx: InputMappingContext) -> list[int]:
        isolated("input")
        return [ctx.invocation_input]

    def aggregate(ctx: AggregationContext) -> int:
        isolated("aggregate")
        return sum(ctx.outputs)

    def bind(ctx: OutputBindingContext) -> None:
        isolated("binding")

    def condition(ctx: ConditionContext) -> bool:
        isolated("condition")
        return True

    def inner(value: int) -> int:
        return value + RuntimeAPI.current().bindings["offset"]

    def last(value: int) -> int:
        return value

    workflow = Workflow(
        "inner",
        (
            Node(
                "mapped",
                Operator("inner", inner),
                map=Map(1, aggregate=aggregate),
                input_mapping=prepare,
                output_binding=bind,
                user_events=UserEvents(node_output=mapper),
            ),
            Node("last", Operator("last", last)),
        ),
        (Edge("next", "mapped", "last", condition),),
    )
    outer_api: RuntimeAPI

    async def outer(value: int) -> int:
        nonlocal outer_api
        outer_api = RuntimeAPI.current()
        inv = Invocation(
            workflow,
            input=value,
            bindings={"offset": 10},
            runtime_event_handler=record,
            user_event_handler=deliver,
        )
        watch = inv.watch()
        assert (await anext(watch)).state.status == inv.result.state.status == "created"
        assert RuntimeAPI.current() is outer_api
        result = await inv.run()
        assert RuntimeAPI.current() is outer_api
        assert await anext(watch) is result
        assert outer_api.bindings["offset"] == 100
        await watch.aclose()
        return result.outputs["last"]

    result = await Invocation(single(outer), input=1, bindings={"offset": 100}).run()
    assert result.outputs == {"exit": 11}, result.errors
    assert {
        "InvocationCreated",
        "InvocationCompleted",
        "input",
        "aggregate",
        "binding",
        "condition",
        "node_output",
        "user:node_output",
    } <= seen


@pytest.mark.parametrize("control", ["respond", "resume", "cancel"])
async def test_nested_controls_and_recovery_restore_outer_suspension(
    control: str,
) -> None:
    seen = []

    def isolated(label: str) -> None:
        with pytest.raises(ContractError):
            RuntimeAPI.current()
        seen.append(label)

    class CheckedMapping(dict):
        def items(self):
            isolated("mapping")
            return super().items()

    def start(value: int) -> Suspension:
        assert not RuntimeAPI.current().bindings
        return ask(value)

    def finish(value: int, reply: int) -> int:
        assert RuntimeAPI.current().bindings == {"inner": True}
        return value + reply

    def responded(ctx: UserEventContext) -> UserEventSpec:
        isolated("mapper")
        return UserEventSpec("reply", ctx.value)

    def record(event: RuntimeEvent) -> None:
        isolated(event.event_type)

    def deliver(event: UserEvent) -> None:
        isolated("handler")

    wf = single(start, finish, user_events=UserEvents(responded=responded))
    handlers = {"runtime_event_handler": record, "user_event_handler": deliver}

    async def outer(value: int) -> Suspension:
        api = RuntimeAPI.current()
        inv = Invocation(wf, input=value, **handlers)
        [sid] = (await inv.run()).state.suspensions
        await inv.pause()
        saved = inv.checkpoint()
        inv.unload()
        with pytest.raises(ContractError):
            inv.load(saved, bindings={0: 1})
        assert RuntimeAPI.current() is api
        inv.load(saved, bindings=CheckedMapping(inner=True), **handlers)
        other = Invocation.from_checkpoint(
            wf, saved, bindings=CheckedMapping(inner=True), **handlers
        )
        await other.cancel()
        batch = CheckedMapping({sid: 1})
        if control == "cancel":
            await inv.cancel()
        else:
            if control == "respond":
                inv.respond(batch)
                result = await inv.run()
            else:
                result = await inv.resume(batch)
            assert result.outputs == {"exit": value + 1}
        assert RuntimeAPI.current() is api
        return api.suspend(request=api.bindings["outer"], output=value)

    inv = Invocation(single(outer, answer), input=2, bindings={"outer": 42})
    result = await inv.run()
    [info] = result.state.suspensions.values()
    assert info.request == 42
    assert (await inv.resume({info.id: 1})).outputs == {"exit": 3}
    assert "InvocationPaused" in seen and "InvocationCancelled" in seen
    assert seen.count("mapping") == (2 if control == "cancel" else 3)
    if control != "cancel":
        assert {"SuspensionResponded", "mapper", "handler"} <= set(seen)


async def test_outer_access_survives_nested_failure_and_native_cancellation() -> None:
    def fail() -> int:
        assert not RuntimeAPI.current().bindings
        raise ValueError("inner failure")

    async def blocked() -> int:
        await asyncio.Event().wait()
        return 1

    async def outer() -> int:
        api = RuntimeAPI.current()
        with pytest.raises(ContractError):
            Invocation(single(fail), bindings=[])
        assert RuntimeAPI.current() is api
        failed = await Invocation(single(fail)).run()
        assert failed.errors[0].message == "inner failure"
        assert RuntimeAPI.current() is api
        inner = Invocation(single(blocked))
        task = asyncio.current_task()
        asyncio.get_running_loop().call_soon(task.cancel)
        with pytest.raises(asyncio.CancelledError):
            await inner.run()
        task.uncancel()
        assert inner.result.state.status == "cancelled"
        assert RuntimeAPI.current() is api
        return api.bindings["value"]

    async with asyncio.timeout(3):
        result = await Invocation(single(outer), bindings={"value": 9}).run()
    assert result.outputs == {"exit": 9}, result.errors


async def test_nested_checkpoint_capture_and_unload_hide_outer_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autoagent.core.runtime import checkpoint

    capture = checkpoint.capture
    observations = []

    def observe(operation: str) -> None:
        try:
            RuntimeAPI.current()
        except ContractError:
            observations.append(operation)

    def checked_capture(*args: Any) -> dict[str, Any]:
        observe("capture")
        return capture(*args)

    monkeypatch.setattr(checkpoint, "capture", checked_capture)

    async def outer() -> int:
        api = RuntimeAPI.current()
        service = Service()
        ref = weakref.ref(service, lambda _: observe("unload"))
        inner = Invocation(single(ask, answer), input=1, bindings={"service": service})
        del service
        saved = inner.checkpoint()
        assert RuntimeAPI.current() is api and saved["version"] == 1
        inner.unload()
        assert ref() is None and RuntimeAPI.current() is api
        return 1

    result = await Invocation(single(outer)).run()
    assert result.outputs == {"exit": 1}
    assert observations == ["capture", "unload"]
