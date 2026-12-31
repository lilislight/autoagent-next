"""Comprehensive behavioral tests for Phase 2 in-process Host runtime."""

from __future__ import annotations

import asyncio
import gc
import threading
import traceback
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import aclosing
from dataclasses import fields
from typing import Any

import pytest

from autoagent.core import (
    ContextPatch,
    ContractError,
    Edge,
    Invocation,
    InvocationControlError,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeAPI,
    Suspension,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)
from autoagent.host import (
    AmbiguousWorkflowVersionError,
    Host,
    HostError,
    HostStateError,
    InvocationAlreadyExistsError,
    InvocationDetail,
    InvocationInfo,
    InvocationNotFoundError,
    WorkflowAlreadyRegisteredError,
    WorkflowInfo,
    WorkflowNotFoundError,
)

TEST_TIMEOUT = 5.0


def _double(value: int) -> int:
    return value * 2


def _inc(value: int) -> int:
    return value + 1


def _answer() -> int:
    return 42


def _accept_none(value: None) -> str:
    return "got-none" if value is None else "not-none"


def _linear(
    workflow_id: str = "calc",
    *,
    version: str = "1",
    first_op: Callable[[int], int] = _double,
) -> Workflow:
    return Workflow(
        id=workflow_id,
        nodes=(
            Node("start", Operator("first", first_op)),
            Node("finish", Operator("inc", _inc)),
        ),
        edges=(Edge("e1", "start", "finish"),),
        version=version,
    )


def _zero_arg(workflow_id: str = "zero", *, version: str = "1") -> Workflow:
    return Workflow(
        id=workflow_id,
        nodes=(Node("exit", Operator("zero", _answer)),),
        edges=(),
        version=version,
    )


def _none_arg(workflow_id: str = "none-arg", *, version: str = "1") -> Workflow:
    return Workflow(
        id=workflow_id,
        nodes=(Node("exit", Operator("none-op", _accept_none)),),
        edges=(),
        version=version,
    )


def _failing_workflow(workflow_id: str = "fail", *, version: str = "1") -> Workflow:
    def boom(value: int) -> int:
        raise ValueError(f"bad value {value}")

    return Workflow(
        id=workflow_id,
        nodes=(Node("exit", Operator("boom", boom)),),
        edges=(),
        version=version,
    )


def _gated_workflow(
    entered: asyncio.Event,
    release: asyncio.Event,
    *,
    workflow_id: str = "gated",
    version: str = "1",
    cleanup_entered: asyncio.Event | None = None,
    cleanup_release: asyncio.Event | None = None,
    cleanup_done: asyncio.Event | None = None,
    on_enter: Callable[[], None] | None = None,
) -> Workflow:
    def commit(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"committed": ctx.output, "shared": {"count": 1}})

    async def wait_gate(value: int) -> int:
        if on_enter is not None:
            on_enter()
        entered.set()
        try:
            await release.wait()
            return value + 10
        finally:
            if cleanup_entered is not None:
                cleanup_entered.set()
            if cleanup_release is not None:
                await cleanup_release.wait()
            if cleanup_done is not None:
                cleanup_done.set()

    return Workflow(
        id=workflow_id,
        nodes=(
            Node("commit", Operator("id", lambda x: x), output_binding=commit),
            Node("wait", Operator("gate", wait_gate)),
            Node("finish", Operator("inc", _inc)),
        ),
        edges=(Edge("e1", "commit", "wait"), Edge("e2", "wait", "finish")),
        version=version,
    )


def _ask_workflow(workflow_id: str = "ask", *, version: str = "1") -> Workflow:
    def ask(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request="approve", output=value)

    def confirm(value: int, approved: bool) -> int:
        return value + 100 if approved else value

    return Workflow(
        id=workflow_id,
        nodes=(Node("exit", Operator("ask", ask, continuations={"confirm": confirm})),),
        edges=(),
        version=version,
    )


def _parallel_approval_workflow(
    branch_entered: asyncio.Event,
    branch_release: asyncio.Event,
    *,
    approval_resumed: asyncio.Event | None = None,
    workflow_id: str = "parallel-approval",
    version: str = "1",
) -> Workflow:
    async def long_branch(value: int) -> int:
        branch_entered.set()
        await branch_release.wait()
        return value * 10

    def ask_branch(value: int) -> Suspension:
        return RuntimeAPI.current().suspend(request="need-approval", output=value)

    def after_approval(value: int, bonus: int) -> int:
        if approval_resumed is not None:
            approval_resumed.set()
        return value + bonus

    return Workflow(
        id=workflow_id,
        nodes=(
            Node("start", Operator("id", lambda x: x)),
            Node("long", Operator("long", long_branch)),
            Node(
                "approve",
                Operator(
                    "approve", ask_branch, continuations={"after": after_approval}
                ),
            ),
        ),
        edges=(
            Edge("e_long", "start", "long"),
            Edge("e_approve", "start", "approve"),
        ),
        version=version,
    )


class _Resource:
    def __init__(self, label: str) -> None:
        self.label = label
        self.uses = 0


def _bindings_workflow(workflow_id: str = "bind", *, version: str = "1") -> Workflow:
    def use(value: int) -> tuple[str, str, int]:
        bindings = RuntimeAPI.current().bindings
        primary: _Resource = bindings["primary"]
        extra: _Resource = bindings["extra"]
        primary.uses += 1
        extra.uses += 1
        return (primary.label, extra.label, value)

    return Workflow(
        id=workflow_id,
        nodes=(Node("exit", Operator("use", use)),),
        edges=(),
        version=version,
    )


class _CountingMapping(Mapping[str, Any]):
    """Custom Mapping that counts iterations to prove Host never re-traverses it."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self.iter_calls = 0

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        self.iter_calls += 1
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


async def _wait_for_suspension(host: Host, inv_id: str) -> str:
    async with aclosing(host.watch(inv_id)) as watcher:
        async for obs in watcher:
            if obs.state.suspensions:
                return next(iter(obs.state.suspensions))
    raise AssertionError("Suspension never appeared")


async def _run_in_other_loop(fn: Callable[[], Awaitable[Any]]) -> Any:
    """Run an async callable inside a separate thread with its own event loop."""
    outcome: dict[str, Any] = {}

    def runner() -> None:
        try:
            outcome["value"] = asyncio.run(fn())
        except BaseException as exc:  # noqa: BLE001 - Relay cross-thread error to test.
            outcome["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    await asyncio.to_thread(thread.join, TEST_TIMEOUT)
    assert not thread.is_alive()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


# ---------------------------------------------------------------------------
# 1. Lifecycle, close, concurrency and cross-loop ownership
# ---------------------------------------------------------------------------


async def test_lifecycle_states_and_guards() -> None:
    host = Host([_linear()])
    assert not host.started
    assert not host.running
    assert not host.closed

    # Operations before start() fail with HostStateError without side effects.
    with pytest.raises(HostStateError):
        await host.register(_zero_arg())
    with pytest.raises(HostStateError):
        await host.list_workflows()
    with pytest.raises(HostStateError):
        await host.get_workflow_metadata("calc")
    with pytest.raises(HostStateError):
        await host.create_invocation("calc", input=1)
    with pytest.raises(HostStateError):
        await host.list_invocations()
    with pytest.raises(HostStateError):
        await host.get_invocation("x")
    with pytest.raises(HostStateError):
        await host.get_result("x")
    with pytest.raises(HostStateError):
        await host.run("x")
    with pytest.raises(HostStateError):
        await host.submit("x")
    with pytest.raises(HostStateError):
        await host.resume("x", {"s": 1})
    with pytest.raises(HostStateError):
        await host.respond("x", {"s": 1})
    with pytest.raises(HostStateError):
        await host.pause("x")
    with pytest.raises(HostStateError):
        await host.cancel("x")
    with pytest.raises(HostStateError):
        await host.wait("x")
    with pytest.raises(HostStateError):
        host.watch("x")
    assert not hasattr(host, "registry")

    await host.start()
    assert host.started
    assert host.running
    assert not host.closed
    assert [
        (item.workflow_id, item.version, item.runnable)
        for item in (await host.list_workflows()).items
    ] == [("calc", "1", True)]

    # Duplicate start is rejected.
    with pytest.raises(HostStateError):
        await host.start()

    inv_id = await host.create_invocation("calc", input=2)
    await host.close()
    assert host.started
    assert not host.running
    assert host.closed

    # Idempotent close; restart and new operations rejected.
    await host.close()
    with pytest.raises(HostStateError):
        await host.start()
    with pytest.raises(HostStateError):
        await host.register(_zero_arg())
    with pytest.raises(HostStateError):
        await host.list_workflows()
    with pytest.raises(HostStateError):
        await host.get_workflow_metadata("calc")
    with pytest.raises(HostStateError):
        await host.create_invocation("calc", input=1)
    with pytest.raises(HostStateError):
        await host.submit(inv_id)
    with pytest.raises(HostStateError):
        await host.get_invocation(inv_id)
    with pytest.raises(HostStateError):
        await host.list_invocations()
    with pytest.raises(HostStateError):
        await host.get_result(inv_id)
    with pytest.raises(HostStateError):
        host.watch(inv_id)


async def test_close_without_start_is_idempotent_and_forbids_start() -> None:
    host = Host([_linear()])
    await host.close()
    assert not host.started
    assert not host.running
    assert host.closed
    await host.close()
    with pytest.raises(HostStateError):
        await host.start()


async def test_async_context_manager_and_concurrent_close() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()
    cleanup_done = asyncio.Event()

    host = Host(
        [
            _gated_workflow(
                entered,
                release,
                cleanup_entered=cleanup_entered,
                cleanup_release=cleanup_release,
                cleanup_done=cleanup_done,
            ),
            _linear(),
        ]
    )
    async with host as active:
        assert active is host
        assert host.running
        inv_id = await host.create_invocation("gated", input=7)
        live_result = await host.get_result(inv_id)
        await host.submit(inv_id)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)

        # Two concurrent close() callers must wait on the same cleanup.
        close_a = asyncio.create_task(host.close())
        close_b = asyncio.create_task(host.close())
        await asyncio.wait_for(cleanup_entered.wait(), TEST_TIMEOUT)

        assert not host.running
        assert not host.closed
        assert not close_a.done()
        assert not close_b.done()

        # New business ops are rejected immediately while closing.
        with pytest.raises(HostStateError):
            await host.register(_zero_arg())
        with pytest.raises(HostStateError):
            await host.list_workflows()
        with pytest.raises(HostStateError):
            await host.get_workflow_metadata("calc")
        with pytest.raises(HostStateError):
            await host.create_invocation("calc", input=1)
        with pytest.raises(HostStateError):
            await host.submit(inv_id)
        with pytest.raises(HostStateError):
            await host.list_invocations()
        with pytest.raises(HostStateError):
            host.watch(inv_id)

        cleanup_release.set()
        await asyncio.wait_for(asyncio.gather(close_a, close_b), TEST_TIMEOUT)
        assert cleanup_done.is_set()
        assert host.closed
        assert live_result.state.status == "cancelled"
        assert live_result.context["committed"] == 7


async def test_close_waits_for_already_cancelling_and_preserves_inactive_states() -> (
    None
):
    # Already-cancelling active background drive
    c_entered = asyncio.Event()
    c_release = asyncio.Event()
    c_clean_entered = asyncio.Event()
    c_clean_release = asyncio.Event()
    c_clean_done = asyncio.Event()

    # Pausing drive -> paused before close
    p_entered = asyncio.Event()
    p_release = asyncio.Event()

    # Natural completion race
    nat_entered = asyncio.Event()
    nat_release = asyncio.Event()

    default_res = _Resource("default")
    res_ref = weakref.ref(default_res)

    host = Host(
        [
            _gated_workflow(
                c_entered,
                c_release,
                workflow_id="cancelling-wf",
                cleanup_entered=c_clean_entered,
                cleanup_release=c_clean_release,
                cleanup_done=c_clean_done,
            ),
            _gated_workflow(p_entered, p_release, workflow_id="pause-wf"),
            _gated_workflow(nat_entered, nat_release, workflow_id="nat-wf"),
            _ask_workflow(),
            _linear(),
        ],
        bindings={"res": default_res},
    )
    del default_res

    await host.start()
    created_id = await host.create_invocation("calc", input=1)
    created_live = await host.get_result(created_id)

    paused_id = await host.create_invocation("pause-wf", input=2)
    paused_live = await host.get_result(paused_id)
    await host.submit(paused_id)
    await asyncio.wait_for(p_entered.wait(), TEST_TIMEOUT)
    pause_task = asyncio.create_task(host.pause(paused_id))
    p_release.set()
    paused_boundary = await asyncio.wait_for(pause_task, TEST_TIMEOUT)
    assert paused_boundary.state.status == "paused"

    suspended_id = await host.create_invocation("ask", input=3)
    suspended_live = await host.get_result(suspended_id)
    suspended_boundary = await host.run(suspended_id)
    assert suspended_boundary.state.status == "suspended"

    cancelling_id = await host.create_invocation("cancelling-wf", input=4)
    cancelling_live = await host.get_result(cancelling_id)
    await host.submit(cancelling_id)
    await asyncio.wait_for(c_entered.wait(), TEST_TIMEOUT)
    cancel_caller = asyncio.create_task(host.cancel(cancelling_id))
    await asyncio.wait_for(c_clean_entered.wait(), TEST_TIMEOUT)
    assert (await host.get_invocation(cancelling_id)).status == "cancelling"

    # Natural completion right as close() starts: release gate before close().
    nat_id = await host.create_invocation("nat-wf", input=5)
    nat_live = await host.get_result(nat_id)
    await host.submit(nat_id)
    await asyncio.wait_for(nat_entered.wait(), TEST_TIMEOUT)
    nat_release.set()

    close_task = asyncio.create_task(host.close())
    await asyncio.sleep(0)
    assert not close_task.done()

    c_clean_release.set()
    await asyncio.wait_for(close_task, TEST_TIMEOUT)
    cancel_result = await asyncio.wait_for(cancel_caller, TEST_TIMEOUT)

    assert c_clean_done.is_set()
    assert cancel_result.state.status == "cancelled"
    assert cancelling_live.state.status == "cancelled"

    # Non-active created/paused/suspended invocations were NOT cancelled.
    assert created_live.state.status == "created"
    assert paused_live.state.status == "paused"
    assert suspended_live.state.status == "suspended"

    # Natural completion race settled cleanly per Core without error or rewrite.
    assert nat_live.state.status in ("completed", "cancelled")

    # Default bindings reference was released on close().
    gc.collect()
    assert res_ref() is None


async def test_close_stops_queued_submit_and_cancels_pure_foreground_drives() -> None:
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))

    try:
        # 1. Queued submit must NOT start after close(), even with an active watch.
        queued_calls = 0

        def counted_op(value: int) -> int:
            nonlocal queued_calls
            queued_calls += 1
            return value + 1

        # 2. Pure foreground running drive: close() cancels via Core and waits for
        # cleanup without cancelling the caller's Task.
        fg_entered = asyncio.Event()
        fg_release = asyncio.Event()
        fg_clean_entered = asyncio.Event()
        fg_clean_release = asyncio.Event()
        fg_clean_done = asyncio.Event()

        # 3. Pure foreground already-cancelling drive: close() waits for cleanup.
        fgc_entered = asyncio.Event()
        fgc_release = asyncio.Event()
        fgc_clean_entered = asyncio.Event()
        fgc_clean_release = asyncio.Event()
        fgc_clean_done = asyncio.Event()

        host = Host(
            [
                _linear("queued-wf", first_op=counted_op),
                _gated_workflow(
                    fg_entered,
                    fg_release,
                    workflow_id="fg-run",
                    cleanup_entered=fg_clean_entered,
                    cleanup_release=fg_clean_release,
                    cleanup_done=fg_clean_done,
                ),
                _gated_workflow(
                    fgc_entered,
                    fgc_release,
                    workflow_id="fg-cancelling",
                    cleanup_entered=fgc_clean_entered,
                    cleanup_release=fgc_clean_release,
                    cleanup_done=fgc_clean_done,
                ),
            ]
        )
        await host.start()

        # Set up pure foreground running drive (has_active_drive is False).
        fg_id = await host.create_invocation("fg-run", input=1)
        fg_task = asyncio.create_task(host.run(fg_id))
        await asyncio.wait_for(fg_entered.wait(), TEST_TIMEOUT)
        fg_info = await host.get_invocation(fg_id)
        assert fg_info.status == "running"
        assert fg_info.has_active_drive is False

        # Set up pure foreground already-cancelling drive.
        fgc_id = await host.create_invocation("fg-cancelling", input=2)
        fgc_run_task = asyncio.create_task(host.run(fgc_id))
        await asyncio.wait_for(fgc_entered.wait(), TEST_TIMEOUT)
        fgc_cancel_task = asyncio.create_task(host.cancel(fgc_id))
        await asyncio.wait_for(fgc_clean_entered.wait(), TEST_TIMEOUT)
        assert (await host.get_invocation(fgc_id)).status == "cancelling"
        assert (await host.get_invocation(fgc_id)).has_active_drive is False

        # Set up queued background submit with a blocked watch to ensure watch.aclose()
        # does not yield and let the queued submit start executing.
        queued_id = await host.create_invocation("queued-wf", input=3)
        queued_live = await host.get_result(queued_id)
        watch_ready = asyncio.Event()
        watch_after_loop = False

        async def _blocked_watcher() -> None:
            nonlocal watch_after_loop
            w = host.watch(queued_id)
            assert (await anext(w)).state.status == "created"
            watch_ready.set()
            async for _ in w:
                pass
            watch_after_loop = True

        watcher_task = asyncio.create_task(_blocked_watcher())
        await asyncio.wait_for(watch_ready.wait(), TEST_TIMEOUT)
        await asyncio.sleep(0)

        await host.submit(queued_id)
        queued_info = await host.get_invocation(queued_id)
        assert queued_info.has_active_drive is True
        assert queued_info.status == "created"

        # Begin close() immediately before queued submit can execute (as an awaited
        # host.close() call enters close() synchronously before yielding to the loop).
        close_task = asyncio.Task(host.close(), loop=loop, eager_start=True)
        await asyncio.wait_for(fg_clean_entered.wait(), TEST_TIMEOUT)
        assert not close_task.done()

        fg_clean_release.set()
        fgc_clean_release.set()
        await asyncio.wait_for(close_task, TEST_TIMEOUT)

        # Queued submit never started and remains created; watcher exited cleanly.
        assert queued_calls == 0
        assert queued_live.state.status == "created"
        await asyncio.wait_for(watcher_task, TEST_TIMEOUT)
        assert watch_after_loop is True

        # Pure foreground tasks were NOT cancelled; they received Core's cancelled result.
        fg_res = await asyncio.wait_for(fg_task, TEST_TIMEOUT)
        assert fg_res.state.status == "cancelled"
        assert fg_clean_done.is_set()

        fgc_run_res = await asyncio.wait_for(fgc_run_task, TEST_TIMEOUT)
        fgc_cancel_res = await asyncio.wait_for(fgc_cancel_task, TEST_TIMEOUT)
        assert fgc_run_res.state.status == "cancelled"
        assert fgc_cancel_res.state.status == "cancelled"
        assert fgc_clean_done.is_set()

        # Verify no stray autoagent-host tasks remain and no unhandled exceptions.
        stray = [
            t
            for t in asyncio.all_tasks()
            if not t.done() and t.get_name().startswith("autoagent-host:")
        ]
        assert stray == []

        # Idle Host close retains no _close_task reference.
        idle_host = Host([_linear()])
        await idle_host.start()
        await idle_host.close()
        assert idle_host._close_task is None

        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []
    finally:
        loop.set_exception_handler(prev_handler)


async def test_cross_loop_operations_raise_host_state_error_without_side_effects() -> (
    None
):
    entered = asyncio.Event()
    release = asyncio.Event()
    async with Host([_gated_workflow(entered, release), _linear()]) as host:
        inv_id = await host.create_invocation("gated", input=5)
        await host.submit(inv_id)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)
        watcher = host.watch(inv_id)
        first_obs = await asyncio.wait_for(anext(watcher), TEST_TIMEOUT)
        assert first_obs.state.status == "running"

        async def probe_from_other_loop() -> None:
            with pytest.raises(HostStateError):
                await host.register(_zero_arg())
            with pytest.raises(HostStateError):
                await host.create_invocation("calc", input=1)
            with pytest.raises(HostStateError):
                await host.get_invocation(inv_id)
            with pytest.raises(HostStateError):
                await host.list_invocations()
            with pytest.raises(HostStateError):
                await host.get_result(inv_id)
            with pytest.raises(HostStateError):
                await host.run(inv_id)
            with pytest.raises(HostStateError):
                await host.submit(inv_id)
            with pytest.raises(HostStateError):
                await host.resume(inv_id, {"s": 1})
            with pytest.raises(HostStateError):
                await host.respond(inv_id, {"s": 1})
            with pytest.raises(HostStateError):
                await host.pause(inv_id)
            with pytest.raises(HostStateError):
                await host.cancel(inv_id)
            with pytest.raises(HostStateError):
                await host.wait(inv_id)
            with pytest.raises(HostStateError):
                host.watch(inv_id)
            with pytest.raises(HostStateError):
                await anext(watcher)
            with pytest.raises(HostStateError):
                await host.list_workflows()
            with pytest.raises(HostStateError):
                await host.get_workflow_metadata("calc")
            with pytest.raises(HostStateError):
                await host.close()

        await _run_in_other_loop(probe_from_other_loop)

        # Zero side effects on owning loop: Host still running, registry & drive intact.
        assert host.running
        assert len((await host.list_workflows()).items) == 2
        info = await host.get_invocation(inv_id)
        assert info.status == "running"
        assert info.has_active_drive is True

        release.set()
        result = await asyncio.wait_for(host.wait(inv_id), TEST_TIMEOUT)
        assert result.state.status == "completed"
        assert dict(result.outputs) == {"finish": 16}

        # Sync watch outside any running event loop also raises HostStateError.
        def sync_watch_no_loop() -> None:
            with pytest.raises(HostStateError):
                host.watch(inv_id)

        await asyncio.to_thread(sync_watch_no_loop)


# ---------------------------------------------------------------------------
# 2. Registration & version resolution
# ---------------------------------------------------------------------------


async def test_registration_and_version_resolution() -> None:
    wf_v1 = _linear("pipe", version="1", first_op=_double)
    wf_v2 = _linear("pipe", version="2", first_op=_inc)
    ir_single = WorkflowCompiler().compile(_linear("single", version="1.0"))

    async with Host([wf_v1]) as host:
        # Single version auto-resolves when version is omitted.
        inv_auto = await host.create_invocation("pipe", input=4)
        res_auto = await host.run(inv_auto)
        assert dict(res_auto.outputs) == {"finish": 9}
        assert (await host.get_invocation(inv_auto)).workflow_version == "1"

        # Runtime dynamic register accepts Workflow or WorkflowIR and returns None.
        assert await host.register(wf_v2) is None
        assert (await host.get_workflow_metadata("pipe", "2"))["version"] == "2"
        assert await host.register(ir_single) is None
        assert (await host.get_workflow_metadata("single", "1.0"))[
            "workflow_id"
        ] == "single"

        # Duplicate registration fails.
        with pytest.raises(WorkflowAlreadyRegisteredError):
            await host.register(wf_v1)

        # Multiple versions registered -> omitting version raises AmbiguousWorkflowVersionError.
        with pytest.raises(AmbiguousWorkflowVersionError) as exc_info:
            await host.create_invocation("pipe", input=4)
        assert isinstance(exc_info.value, HostError)
        assert exc_info.value.workflow_id == "pipe"
        assert exc_info.value.versions == ("1", "2")

        # Explicit versions coexist and execute independently.
        id_v1 = await host.create_invocation("pipe", version="1", input=4)
        id_v2 = await host.create_invocation("pipe", version="2", input=4)
        r1, r2 = await asyncio.gather(host.run(id_v1), host.run(id_v2))
        assert dict(r1.outputs) == {"finish": 9}
        assert dict(r2.outputs) == {"finish": 6}

        # Unknown workflow (omitted or explicit version) raises WorkflowNotFoundError.
        with pytest.raises(WorkflowNotFoundError) as missing_exc:
            await host.create_invocation("unknown", input=1)
        assert missing_exc.value.workflow_id == "unknown"
        assert missing_exc.value.version is None
        with pytest.raises(WorkflowNotFoundError) as missing_ver:
            await host.create_invocation("pipe", version="999", input=1)
        assert missing_ver.value.version == "999"


def test_host_hides_internal_components_and_rejects_registry_kwarg() -> None:
    with pytest.raises(TypeError):
        Host(registry=object())  # type: ignore[call-arg]
    host = Host([_linear("ext", version="1")])
    for hidden in ("registry", "storage", "codec", "history"):
        assert not hasattr(host, hidden)
    assert WorkflowInfo is not None


# ---------------------------------------------------------------------------
# 3. Creation, bindings (DEC-042), UNSET vs None, failure atomicity
# ---------------------------------------------------------------------------


async def test_creation_ids_bindings_merge_unset_and_rollback() -> None:
    # Invalid Host bindings rejected at construction.
    with pytest.raises(ContractError):
        Host(bindings={1: "bad"})  # type: ignore[dict-item]
    with pytest.raises(ContractError):
        Host(bindings=["not-a-mapping"])  # type: ignore[arg-type]

    default_primary = _Resource("default-primary")
    default_extra = _Resource("default-extra")
    override_primary = _Resource("override-primary")
    raw_host_bindings = {"primary": default_primary, "extra": default_extra}

    async with Host(
        [_bindings_workflow(), _zero_arg(), _none_arg(), _linear()],
        bindings=raw_host_bindings,
    ) as host:
        # Mutating caller dict after Host construction does not affect Host defaults.
        raw_host_bindings["primary"] = _Resource("mutated")

        # Global default bindings used as-is.
        inv_default = await host.create_invocation("bind", input=1)
        res_default = await host.run(inv_default)
        assert dict(res_default.outputs) == {
            "exit": ("default-primary", "default-extra", 1)
        }
        assert default_primary.uses == 1
        assert default_extra.uses == 1

        # Per-invocation shallow merge overrides matching key and borrows values.
        inv_override = await host.create_invocation(
            "bind",
            invocation_id="explicit-id",
            input=2,
            bindings={"primary": override_primary},
        )
        assert inv_override == "explicit-id"
        res_override = await host.run(inv_override)
        assert dict(res_override.outputs) == {
            "exit": ("override-primary", "default-extra", 2)
        }
        assert override_primary.uses == 1
        assert default_extra.uses == 2

        # Duplicate invocation_id rejected with InvocationAlreadyExistsError.
        with pytest.raises(InvocationAlreadyExistsError) as dup_exc:
            await host.create_invocation("calc", invocation_id="explicit-id", input=1)
        assert isinstance(dup_exc.value, HostError)
        assert dup_exc.value.invocation_id == "explicit-id"

        # Omitted input works for zero-arg workflow; explicit None passes through.
        inv_zero = await host.create_invocation("zero")
        assert dict((await host.run(inv_zero)).outputs) == {"exit": 42}
        with pytest.raises(ContractError):
            await host.create_invocation("zero", input=None)

        inv_none = await host.create_invocation("none-arg", input=None)
        assert dict((await host.run(inv_none)).outputs) == {"exit": "got-none"}

        # Construction failures roll back atomically (no partial residency entries).
        before_count = len((await host.list_invocations()).items)
        with pytest.raises(ValueError):
            await host.create_invocation("calc", invocation_id="bad-entry", entry="no")
        with pytest.raises(ContractError):
            await host.create_invocation(
                "calc",
                invocation_id="bad-bind",
                input=1,
                bindings={123: "bad"},  # type: ignore[dict-item]
            )
        with pytest.raises(ValueError):
            await host.create_invocation("calc", invocation_id="   ", input=1)

        assert len((await host.list_invocations()).items) == before_count
        with pytest.raises(InvocationNotFoundError):
            await host.get_invocation("bad-entry")
        with pytest.raises(InvocationNotFoundError):
            await host.get_invocation("bad-bind")

        # Multi-entry workflow passes explicit entry through to Core.
        multi_entry = Workflow(
            id="multi-entry",
            nodes=(
                Node("e1", Operator("d", _double)),
                Node("e2", Operator("i", _inc)),
            ),
            edges=(),
            version="1",
        )
        await host.register(multi_entry)
        inv_e2 = await host.create_invocation("multi-entry", input=10, entry="e2")
        res_e2 = await host.run(inv_e2)
        assert dict(res_e2.outputs) == {"e2": 11}


# ---------------------------------------------------------------------------
# 4. Submit, deduplication, concurrency, boundaries & eager tasks
# ---------------------------------------------------------------------------


async def test_submit_api_dedup_concurrency_and_boundaries() -> None:
    assert not hasattr(Host, "launch")

    entered_a = asyncio.Event()
    release_a = asyncio.Event()
    entered_b = asyncio.Event()
    release_b = asyncio.Event()
    entered_dedup = asyncio.Event()
    release_dedup = asyncio.Event()
    dedup_runs = 0

    def count_dedup() -> None:
        nonlocal dedup_runs
        dedup_runs += 1

    async with Host(
        [
            _gated_workflow(entered_a, release_a, workflow_id="ga"),
            _gated_workflow(entered_b, release_b, workflow_id="gb"),
            _gated_workflow(
                entered_dedup,
                release_dedup,
                workflow_id="dedup",
                on_enter=count_dedup,
            ),
            _linear(),
            _failing_workflow(),
        ]
    ) as host:
        # submit returns None and rejects responses kwarg.
        inv_a = await host.create_invocation("ga", input=1)
        with pytest.raises(TypeError):
            await host.submit(inv_a, responses={})  # type: ignore[call-arg]

        # True concurrency across different IDs.
        inv_b = await host.create_invocation("gb", input=2)
        assert await host.submit(inv_a) is None
        assert await host.submit(inv_b) is None
        await asyncio.wait_for(
            asyncio.gather(entered_a.wait(), entered_b.wait()), TEST_TIMEOUT
        )
        assert (await host.get_invocation(inv_a)).has_active_drive is True
        assert (await host.get_invocation(inv_b)).has_active_drive is True

        # Duplicate submits while QUEUED (sequential & concurrent) reuse the same Task
        # and run the operator exactly once; has_active_drive=True while status=created.
        inv_dedup = await host.create_invocation("dedup", input=3)
        assert await host.submit(inv_dedup) is None
        queued_info = await host.get_invocation(inv_dedup)
        assert queued_info.has_active_drive is True
        assert queued_info.status == "created"

        queued_results = await asyncio.gather(
            host.submit(inv_dedup),
            host.submit(inv_dedup),
            host.submit(inv_dedup),
        )
        assert queued_results == [None, None, None]

        # Duplicate submits while RUNNING also reuse the unfinished Task (no queuing).
        await asyncio.wait_for(entered_dedup.wait(), TEST_TIMEOUT)
        assert await host.submit(inv_dedup) is None
        assert await host.submit(inv_dedup) is None
        release_dedup.set()
        dedup_res = await asyncio.wait_for(host.wait(inv_dedup), TEST_TIMEOUT)
        assert dedup_res.state.status == "completed"
        assert dict(dedup_res.outputs) == {"finish": 14}
        assert dedup_runs == 1

        # Duplicate submits while PAUSING reuse the unfinished Task (no queuing).
        pause_task = asyncio.create_task(host.pause(inv_a))
        await asyncio.sleep(0)
        assert (await host.get_invocation(inv_a)).status == "pausing"
        assert await host.submit(inv_a) is None
        release_a.set()
        paused = await asyncio.wait_for(pause_task, TEST_TIMEOUT)
        assert paused.state.status == "paused"
        paused_info = await host.get_invocation(inv_a)
        assert paused_info.status == "paused"
        assert paused_info.has_active_drive is False

        assert await host.submit(inv_a) is None
        res_a = await asyncio.wait_for(host.wait(inv_a), TEST_TIMEOUT)
        assert res_a.state.status == "completed"
        assert dict(res_a.outputs) == {"finish": 12}

        release_b.set()
        res_b = await asyncio.wait_for(host.wait(inv_b), TEST_TIMEOUT)
        assert res_b.state.status == "completed"

        # Immediate completion & normal failed result via submit + wait.
        inv_fast = await host.create_invocation("calc", input=3)
        assert await host.submit(inv_fast) is None
        fast_res = await asyncio.wait_for(host.wait(inv_fast), TEST_TIMEOUT)
        assert fast_res.state.status == "completed"
        assert dict(fast_res.outputs) == {"finish": 7}

        inv_fail = await host.create_invocation("fail", input=1)
        assert await host.submit(inv_fail) is None
        fail_res = await asyncio.wait_for(host.wait(inv_fail), TEST_TIMEOUT)
        assert fail_res.state.status == "failed"
        assert len(fail_res.errors) == 1

        inv_cancel = await host.create_invocation("calc", input=4)
        cancelled = await host.cancel(inv_cancel)
        assert cancelled.state.status == "cancelled"

        # Re-submitting terminal invocations: submit returns None, wait raises Core error.
        for terminal_id in (inv_fast, inv_fail, inv_cancel):
            assert await host.submit(terminal_id) is None
            with pytest.raises(InvocationControlError):
                await asyncio.wait_for(host.wait(terminal_id), TEST_TIMEOUT)
            with pytest.raises(InvocationControlError):
                await host.run(terminal_id)


async def test_submit_done_before_callback_and_eager_task_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()

    # 1. Resubmit when previous Task is already done() but its done callback has NOT
    # run yet: old callback must not overwrite the new task, error, or updated_at.
    entered = asyncio.Event()
    release = asyncio.Event()
    async with Host([_gated_workflow(entered, release), _linear()]) as host:
        inv_id = await host.create_invocation("gated", input=5)
        await host.submit(inv_id)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)
        old_task = host._invocations[inv_id].drive_task
        assert old_task is not None

        # Pause the invocation so old_task reaches paused boundary.
        pause_task = asyncio.create_task(host.pause(inv_id))
        release.set()
        paused_res = await asyncio.wait_for(pause_task, TEST_TIMEOUT)
        assert paused_res.state.status == "paused"
        assert old_task.done()

        # Submit immediately before letting old callbacks run, and verify even an
        # out-of-order replay of the old callback cannot disturb the new task/state.
        await host.submit(inv_id)
        new_task = host._invocations[inv_id].drive_task
        assert new_task is not None and new_task is not old_task
        ts_before = host._invocations[inv_id].updated_at

        # Simulate stale callback arriving after the new task was registered.
        host._on_drive_done(host._invocations[inv_id], old_task)
        assert host._invocations[inv_id].drive_task is new_task
        assert host._invocations[inv_id].updated_at == ts_before

        final_res = await asyncio.wait_for(host.wait(inv_id), TEST_TIMEOUT)
        assert final_res.state.status == "completed"
        assert dict(final_res.outputs) == {"finish": 16}

        # Error during loop.create_task propagates from submit() and does not clobber
        # existing last_drive_error.
        await host.submit(inv_id)  # terminal -> records InvocationControlError
        with pytest.raises(InvocationControlError):
            await host.wait(inv_id)
        recorded_err = host._invocations[inv_id].last_drive_error
        assert isinstance(recorded_err, InvocationControlError)

        def _broken_create_task(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("task factory broken")

        monkeypatch.setattr(loop, "create_task", _broken_create_task)
        with pytest.raises(RuntimeError, match="task factory broken"):
            await host.submit(inv_id)
        monkeypatch.undo()
        assert host._invocations[inv_id].last_drive_error is recorded_err

    # 2. Under eager_task_factory, tasks may complete immediately inside submit();
    # submit() still returns None and Core errors still surface at wait().
    prev_factory = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        async with Host([_linear(), _failing_workflow()]) as eager_host:
            ok_id = await eager_host.create_invocation("calc", input=4)
            assert await eager_host.submit(ok_id) is None
            ok_res = await eager_host.wait(ok_id)
            assert ok_res.state.status == "completed"
            assert dict(ok_res.outputs) == {"finish": 9}

            fail_id = await eager_host.create_invocation("fail", input=1)
            assert await eager_host.submit(fail_id) is None
            fail_res = await eager_host.wait(fail_id)
            assert fail_res.state.status == "failed"

            # Terminal resubmit fails immediately inside eager Task: submit returns
            # None, wait propagates InvocationControlError with bounded traceback.
            assert await eager_host.submit(ok_id) is None
            depths = set()
            first_exc: BaseException | None = None
            for _ in range(100):
                try:
                    await eager_host.wait(ok_id)
                except InvocationControlError as exc:
                    if first_exc is None:
                        first_exc = exc
                    assert exc is first_exc
                    depths.add(len(traceback.extract_tb(exc.__traceback__)))
                else:
                    raise AssertionError("Expected InvocationControlError")
            assert len(depths) == 1
    finally:
        loop.set_task_factory(prev_factory)


# ---------------------------------------------------------------------------
# 5. Query, Result Context (DEC-041), & Watch
# ---------------------------------------------------------------------------


async def test_query_lightweight_summary_and_result_context_semantics() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async with Host([_gated_workflow(entered, release), _linear()]) as host:
        id1 = await host.create_invocation("gated", invocation_id="inv-1", input=10)
        id2 = await host.create_invocation("calc", invocation_id="inv-2", input=2)
        await host.run(id2)

        # InvocationInfo has strictly the 10 lightweight summary fields; InvocationDetail adds 2.
        info = await host.get_invocation(id2)
        assert isinstance(info, InvocationDetail)
        assert isinstance(info, InvocationInfo)
        assert tuple(f.name for f in fields(InvocationInfo)) == (
            "invocation_id",
            "workflow_id",
            "workflow_version",
            "status",
            "has_active_drive",
            "suspension_count",
            "error_count",
            "created_at",
            "updated_at",
            "resident",
        )
        assert info.status == "completed"
        assert info.has_active_drive is False
        assert info.suspension_count == 0
        assert info.error_count == 0
        assert info.resident is True
        assert info.last_save_error is None
        assert info.data is None
        assert info.updated_at >= info.created_at

        # Filtering & (created_at DESC, invocation_id DESC) Page order.
        all_page = await host.list_invocations()
        assert all_page.next_cursor is None
        assert [item.invocation_id for item in all_page.items] == [id2, id1]
        assert all(type(item) is InvocationInfo for item in all_page.items)
        assert [
            item.invocation_id
            for item in (await host.list_invocations(workflow_id="calc")).items
        ] == [id2]
        assert [
            item.invocation_id
            for item in (await host.list_invocations(status="created")).items
        ] == [id1]
        assert (
            await host.list_invocations(workflow_id="calc", status="created")
        ).items == []

        # Non-terminal get_result and idle wait return Live View; drive wait returns boundary.
        live_before = await host.get_result(id1)
        idle_wait_before = await host.wait(id1)
        assert live_before.state.status == "created"
        assert idle_wait_before.state.status == "created"

        await host.submit(id1)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)
        # Live views reflect committed context immediately.
        assert live_before.context["committed"] == 10
        assert idle_wait_before.context["committed"] == 10

        pause_task = asyncio.create_task(host.pause(id1))
        release.set()
        paused_boundary = await asyncio.wait_for(pause_task, TEST_TIMEOUT)
        assert paused_boundary.state.status == "paused"
        assert paused_boundary.context["committed"] == 10

        # DEC-041 nested value sharing preserved without extra deep copy.
        live_after_pause = await host.get_result(id1)
        assert paused_boundary.context["shared"] is live_after_pause.context["shared"]

        final = await host.run(id1)
        assert final.state.status == "completed"
        assert dict(final.outputs) == {"finish": 21}

        # Terminal invocation stays queryable until close(); watch delivers final result.
        terminal_info = await host.get_invocation(id1)
        assert terminal_info.status == "completed"
        assert terminal_info.has_active_drive is False
        terminal_res = await host.get_result(id1)
        assert terminal_res.state.status == "completed"
        assert dict(terminal_res.outputs) == {"finish": 21}
        terminal_watch = [obs async for obs in host.watch(id1)]
        assert len(terminal_watch) == 1
        assert terminal_watch[0].state.status == "completed"


async def test_watch_delivery_close_behavior_and_subscriber_isolation() -> None:
    # 1. Normal completion + single subscriber cancellation isolation.
    entered = asyncio.Event()
    release = asyncio.Event()
    async with Host([_gated_workflow(entered, release)]) as host:
        inv_id = await host.create_invocation("gated", input=3)
        w1 = host.watch(inv_id)
        w2 = host.watch(inv_id)

        first_1 = await asyncio.wait_for(anext(w1), TEST_TIMEOUT)
        first_2 = await asyncio.wait_for(anext(w2), TEST_TIMEOUT)
        assert first_1.state.status == "created"
        assert first_2.state.status == "created"

        # Cancel w1's consumer task; w2 and execution remain unaffected.
        w1_task = asyncio.create_task(anext(w1))
        await asyncio.sleep(0)
        w1_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w1_task

        # Also test explicit aclose on another watch.
        async with aclosing(host.watch(inv_id)) as w3:
            assert (await anext(w3)).state.status == "created"

        await host.submit(inv_id)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)
        release.set()

        seen = [first_2]
        async for obs in w2:
            seen.append(obs)
        assert seen[-1].state.status == "completed"
        assert dict(seen[-1].outputs) == {"finish": 14}

    # 2. On created, paused, and suspended: both unstarted and blocked watches end on close().
    p_entered = asyncio.Event()
    p_release = asyncio.Event()
    host = Host([_linear(), _gated_workflow(p_entered, p_release), _ask_workflow()])
    await host.start()

    created_id = await host.create_invocation("calc", input=1)

    paused_id = await host.create_invocation("gated", input=2)
    await host.submit(paused_id)
    await asyncio.wait_for(p_entered.wait(), TEST_TIMEOUT)
    p_task = asyncio.create_task(host.pause(paused_id))
    p_release.set()
    assert (await asyncio.wait_for(p_task, TEST_TIMEOUT)).state.status == "paused"

    suspended_id = await host.create_invocation("ask", input=3)
    assert (await host.run(suspended_id)).state.status == "suspended"

    unstarted_watches = []
    blocked_tasks = []
    for target_id, expected_status in (
        (created_id, "created"),
        (paused_id, "paused"),
        (suspended_id, "suspended"),
    ):
        unstarted = host.watch(target_id)
        unstarted_watches.append(unstarted)

        active_watch = host.watch(target_id)
        initial = await asyncio.wait_for(anext(active_watch), TEST_TIMEOUT)
        assert initial.state.status == expected_status

        async def _drain(iterator: Any) -> list[Any]:
            return [item async for item in iterator]

        blocked_tasks.append(asyncio.create_task(_drain(active_watch)))

    await asyncio.sleep(0)
    await asyncio.wait_for(host.close(), TEST_TIMEOUT)

    for task in blocked_tasks:
        trailing = await asyncio.wait_for(task, TEST_TIMEOUT)
        assert trailing == []

    for unstarted in unstarted_watches:
        with pytest.raises(StopAsyncIteration):
            await anext(unstarted)


# ---------------------------------------------------------------------------
# 6. Foreground controls, ordering, approvals & single-pass Mapping
# ---------------------------------------------------------------------------


async def test_foreground_run_wait_cancellation_and_submit_control_ordering() -> None:
    fg_entered = asyncio.Event()
    fg_release = asyncio.Event()
    cancel_entered = asyncio.Event()
    cancel_release = asyncio.Event()
    order_entered = asyncio.Event()
    order_release = asyncio.Event()

    async with Host(
        [
            _gated_workflow(fg_entered, fg_release, workflow_id="fg"),
            _gated_workflow(cancel_entered, cancel_release, workflow_id="fg-cancel"),
            _gated_workflow(order_entered, order_release, workflow_id="order"),
            _linear(),
        ]
    ) as host:
        # 1. Pure foreground run(): has_active_drive is False and wait() immediately
        # reads Core's Live View without waiting for foreground completion.
        fg_id = await host.create_invocation("fg", input=2)
        fg_task = asyncio.create_task(host.run(fg_id))
        await asyncio.wait_for(fg_entered.wait(), TEST_TIMEOUT)

        fg_info = await host.get_invocation(fg_id)
        assert fg_info.status == "running"
        assert fg_info.has_active_drive is False

        live_wait = await asyncio.wait_for(host.wait(fg_id), TEST_TIMEOUT)
        assert live_wait.state.status == "running"
        assert live_wait.context["committed"] == 2
        assert not fg_task.done()

        fg_release.set()
        fg_res = await asyncio.wait_for(fg_task, TEST_TIMEOUT)
        assert fg_res.state.status == "completed"
        assert dict(fg_res.outputs) == {"finish": 13}

        # 2. Cancelling a pure foreground run() follows Core native cancellation.
        c_id = await host.create_invocation("fg-cancel", input=3)
        c_task = asyncio.create_task(host.run(c_id))
        await asyncio.wait_for(cancel_entered.wait(), TEST_TIMEOUT)
        c_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await c_task
        assert (await host.get_invocation(c_id)).status == "cancelled"
        assert (await host.get_result(c_id)).state.status == "cancelled"

        # 3. Real ordering when controls arrive right after submit() before the queued
        # background Task starts executing:
        # 3a. submit -> immediate cancel: cancel wins on created; queued run fails at wait.
        ord_cancel = await host.create_invocation("calc", input=1)
        await host.submit(ord_cancel)
        cancelled = await host.cancel(ord_cancel)
        assert cancelled.state.status == "cancelled"
        with pytest.raises(InvocationControlError):
            await asyncio.wait_for(host.wait(ord_cancel), TEST_TIMEOUT)

        # 3b. submit -> immediate pause: pause hits created (Core rejects), queued run
        # still proceeds and completes cleanly.
        ord_pause = await host.create_invocation("calc", input=2)
        await host.submit(ord_pause)
        with pytest.raises(InvocationControlError):
            await host.pause(ord_pause)
        pause_after = await asyncio.wait_for(host.wait(ord_pause), TEST_TIMEOUT)
        assert pause_after.state.status == "completed"
        assert dict(pause_after.outputs) == {"finish": 5}

        # 3c. submit -> immediate foreground run: foreground run arrives at Core first
        # (before queued submit executes), queued submit sees running/completed state
        # and raises InvocationControlError at wait().
        ord_run = await host.create_invocation("order", input=4)
        await host.submit(ord_run)
        fg_winner = asyncio.Task(
            host.run(ord_run), loop=asyncio.get_running_loop(), eager_start=True
        )
        await asyncio.wait_for(order_entered.wait(), TEST_TIMEOUT)
        with pytest.raises(InvocationControlError):
            await asyncio.wait_for(host.wait(ord_run), TEST_TIMEOUT)
        order_release.set()
        winner_res = await asyncio.wait_for(fg_winner, TEST_TIMEOUT)
        assert winner_res.state.status == "completed"
        assert dict(winner_res.outputs) == {"finish": 15}


async def test_parallel_approval_single_pass_mapping_and_atomic_vs_two_step() -> None:
    entered_1 = asyncio.Event()
    release_1 = asyncio.Event()
    resumed_1 = asyncio.Event()

    entered_2 = asyncio.Event()
    release_2 = asyncio.Event()
    resumed_2 = asyncio.Event()

    entered_p = asyncio.Event()
    release_p = asyncio.Event()
    resumed_p = asyncio.Event()

    # Measure Core baseline iteration counts for single-pass Mapping verification.
    base_ask_1 = Invocation(_ask_workflow())
    base_s1 = await base_ask_1.run()
    [base_sid_1] = base_s1.state.suspensions
    core_resume_map = _CountingMapping({base_sid_1: True})
    await base_ask_1.resume(core_resume_map)

    base_ask_2 = Invocation(_ask_workflow())
    base_s2 = await base_ask_2.run()
    [base_sid_2] = base_s2.state.suspensions
    core_respond_map = _CountingMapping({base_sid_2: True})
    base_ask_2.respond(core_respond_map)

    async with Host(
        [
            _parallel_approval_workflow(
                entered_1, release_1, approval_resumed=resumed_1, workflow_id="p1"
            ),
            _parallel_approval_workflow(
                entered_2, release_2, approval_resumed=resumed_2, workflow_id="p2"
            ),
            _parallel_approval_workflow(
                entered_p, release_p, approval_resumed=resumed_p, workflow_id="p3"
            ),
            _ask_workflow(),
            _zero_arg(),
        ]
    ) as host:
        # 1. Parallel approval via foreground resume waits on original drive boundary,
        # and Host never performs extra Mapping traversal.
        id1 = await host.create_invocation("p1", input=2)
        await host.submit(id1)
        await asyncio.wait_for(entered_1.wait(), TEST_TIMEOUT)
        sid1 = await asyncio.wait_for(_wait_for_suspension(host, id1), TEST_TIMEOUT)
        assert (await host.get_invocation(id1)).status == "running"
        assert (await host.get_invocation(id1)).suspension_count == 1

        host_resume_map = _CountingMapping({sid1: 5})
        resume_task = asyncio.create_task(host.resume(id1, host_resume_map))
        await asyncio.wait_for(resumed_1.wait(), TEST_TIMEOUT)
        assert host_resume_map.iter_calls == core_resume_map.iter_calls
        assert not resume_task.done()

        # Duplicate / invalid payloads rejected by Core without harming active drive.
        for bad_payload in ({sid1: 99}, None, {}, {"unknown": 1}):
            with pytest.raises(InvocationControlError):
                await host.resume(id1, bad_payload)  # type: ignore[arg-type]

        # Cancelling the running-approval resume waiter follows Core (preserves response
        # and active drive).
        resume_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await resume_task

        release_1.set()
        res1 = await asyncio.wait_for(host.wait(id1), TEST_TIMEOUT)
        assert res1.state.status == "completed"
        assert dict(res1.outputs) == {"long": 20, "approve": 7}

        # 2. Parallel approval via respond: does not start a second drive, single-pass
        # Mapping untouched by Host, duplicate fails cleanly.
        id2 = await host.create_invocation("p2", input=4)
        await host.submit(id2)
        await asyncio.wait_for(entered_2.wait(), TEST_TIMEOUT)
        sid2 = await asyncio.wait_for(_wait_for_suspension(host, id2), TEST_TIMEOUT)

        host_respond_map = _CountingMapping({sid2: 6})
        await host.respond(id2, host_respond_map)
        assert host_respond_map.iter_calls == core_respond_map.iter_calls
        await asyncio.wait_for(resumed_2.wait(), TEST_TIMEOUT)
        with pytest.raises(InvocationControlError):
            await host.respond(id2, {sid2: 6})

        release_2.set()
        res2 = await asyncio.wait_for(host.wait(id2), TEST_TIMEOUT)
        assert res2.state.status == "completed"
        assert dict(res2.outputs) == {"long": 40, "approve": 10}

        # 3. Pausing state: resume is rejected by Core, while paused resume succeeds.
        id3 = await host.create_invocation("p3", input=2)
        await host.submit(id3)
        await asyncio.wait_for(entered_p.wait(), TEST_TIMEOUT)
        sid3 = await asyncio.wait_for(_wait_for_suspension(host, id3), TEST_TIMEOUT)
        pause_task = asyncio.create_task(host.pause(id3))
        await asyncio.sleep(0)
        assert (await host.get_invocation(id3)).status == "pausing"
        with pytest.raises(InvocationControlError):
            await host.resume(id3, {sid3: 1})
        assert not resumed_p.is_set()
        release_p.set()
        paused_p = await asyncio.wait_for(pause_task, TEST_TIMEOUT)
        assert paused_p.state.status == "paused"
        done_p = await host.resume(id3, {sid3: 8})
        assert done_p.state.status == "completed"
        assert dict(done_p.outputs) == {"long": 20, "approve": 10}

        # 4. Atomic resume vs non-atomic respond + submit (allows intervening control).
        atomic_id = await host.create_invocation("ask", input=5)
        atomic_susp = await host.run(atomic_id)
        [atomic_sid] = atomic_susp.state.suspensions
        for bad in (None, {}, {"unknown": True}):
            with pytest.raises(InvocationControlError):
                await host.resume(atomic_id, bad)  # type: ignore[arg-type]
            with pytest.raises(InvocationControlError):
                await host.respond(atomic_id, bad)  # type: ignore[arg-type]
        atomic_done = await host.resume(atomic_id, {atomic_sid: True})
        assert atomic_done.state.status == "completed"
        assert dict(atomic_done.outputs) == {"exit": 105}

        two_step_id = await host.create_invocation("ask", input=6)
        two_susp = await host.run(two_step_id)
        [two_sid] = two_susp.state.suspensions
        await host.respond(two_step_id, {two_sid: True})
        # respond does not drive; another control (pause) can intervene before submit.
        assert (await host.get_invocation(two_step_id)).status == "suspended"
        intervened = await host.pause(two_step_id)
        assert intervened.state.status == "paused"
        await host.submit(two_step_id)
        two_done = await asyncio.wait_for(host.wait(two_step_id), TEST_TIMEOUT)
        assert two_done.state.status == "completed"
        assert dict(two_done.outputs) == {"exit": 106}

        # 5. resume(None) on created zero-arg workflow matches Core and never runs it.
        zero_id = await host.create_invocation("zero")
        with pytest.raises(InvocationControlError):
            await host.resume(zero_id, None)  # type: ignore[arg-type]
        assert (await host.get_invocation(zero_id)).status == "created"

        # 6. Cancelling a foreground resume() that owns the drive from suspended follows
        # Core native cancellation (cancels the invocation).
        susp_cancel_entered = asyncio.Event()
        susp_cancel_release = asyncio.Event()

        def _ask_then_block(value: int) -> Suspension:
            return RuntimeAPI.current().suspend(request="go", output=value)

        async def _block_after_resume(value: int, ok: bool) -> int:
            susp_cancel_entered.set()
            await susp_cancel_release.wait()
            return value if ok else 0

        await host.register(
            Workflow(
                id="ask-block",
                nodes=(
                    Node(
                        "exit",
                        Operator(
                            "ab",
                            _ask_then_block,
                            continuations={"cont": _block_after_resume},
                        ),
                    ),
                ),
                edges=(),
                version="1",
            )
        )
        sc_id = await host.create_invocation("ask-block", input=9)
        sc_susp = await host.run(sc_id)
        [sc_sid] = sc_susp.state.suspensions
        sc_resume = asyncio.create_task(host.resume(sc_id, {sc_sid: True}))
        await asyncio.wait_for(susp_cancel_entered.wait(), TEST_TIMEOUT)
        sc_resume.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sc_resume
        assert (await host.get_invocation(sc_id)).status == "cancelled"


# ---------------------------------------------------------------------------
# 7. Wait cancellation isolation, task cancellation, interleaving & exceptions
# ---------------------------------------------------------------------------


async def test_wait_cancellation_isolation_and_task_vs_waiter_cancellation() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    t_entered = asyncio.Event()
    t_release = asyncio.Event()

    async with Host(
        [
            _gated_workflow(entered, release, workflow_id="g1"),
            _gated_workflow(t_entered, t_release, workflow_id="g2"),
        ]
    ) as host:
        # 1. Cancelling one wait() does not cancel the background Task or other waiters.
        inv_id = await host.create_invocation("g1", input=4)
        await host.submit(inv_id)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)

        waiter_cancelled = asyncio.create_task(host.wait(inv_id))
        waiter_survivor = asyncio.create_task(host.wait(inv_id))
        await asyncio.sleep(0)

        waiter_cancelled.cancel("caller-timeout")
        with pytest.raises(asyncio.CancelledError):
            await waiter_cancelled

        assert (await host.get_invocation(inv_id)).has_active_drive is True
        release.set()
        survivor_res = await asyncio.wait_for(waiter_survivor, TEST_TIMEOUT)
        assert survivor_res.state.status == "completed"
        assert dict(survivor_res.outputs) == {"finish": 15}

        # 2. Background Task self-cancellation is distinguished from waiter cancellation:
        # both active waiter and subsequent wait() see CancelledError, get_result reads
        # Core result, and a fresh submit() resets the stored cancellation.
        bg_id = await host.create_invocation("g2", input=7)
        await host.submit(bg_id)
        await asyncio.wait_for(t_entered.wait(), TEST_TIMEOUT)
        bg_task = host._invocations[bg_id].drive_task
        assert bg_task is not None

        bg_waiter = asyncio.create_task(host.wait(bg_id))
        await asyncio.sleep(0)

        bg_task.cancel("bg-task-aborted")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(bg_waiter, TEST_TIMEOUT)

        # Subsequent wait() after slot clearance also raises CancelledError.
        with pytest.raises(asyncio.CancelledError):
            await host.wait(bg_id)

        # get_result() still reads Core's native cancelled result.
        assert (await host.get_result(bg_id)).state.status == "cancelled"

        # A fresh submit() clears the recorded CancelledError and propagates the new
        # Core InvocationControlError (cannot run terminal invocation) at wait().
        await host.submit(bg_id)
        with pytest.raises(InvocationControlError):
            await asyncio.wait_for(host.wait(bg_id), TEST_TIMEOUT)


async def test_old_waiter_and_new_submit_interleaving() -> None:
    # 1. Success interleaving: old waiter bound to task1 still gets task1's paused
    # boundary even when task2 is submitted before old waiter wakes up.
    entered = asyncio.Event()
    release = asyncio.Event()

    async with Host([_gated_workflow(entered, release), _ask_workflow()]) as host:
        inv_id = await host.create_invocation("gated", input=5)
        await host.submit(inv_id)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)

        old_waiter = asyncio.create_task(host.wait(inv_id))
        await asyncio.sleep(0)

        pause_task = asyncio.create_task(host.pause(inv_id))
        release.set()
        paused_res = await asyncio.wait_for(pause_task, TEST_TIMEOUT)
        assert paused_res.state.status == "paused"

        # Immediately submit task2 while old_waiter is still resuming from task1.
        await host.submit(inv_id)
        new_waiter = asyncio.create_task(host.wait(inv_id))

        old_res = await asyncio.wait_for(old_waiter, TEST_TIMEOUT)
        new_res = await asyncio.wait_for(new_waiter, TEST_TIMEOUT)
        assert old_res.state.status == "paused"
        assert new_res.state.status == "completed"
        assert dict(new_res.outputs) == {"finish": 16}

        # 2. Error-reset interleaving: task1 fails (InvocationControlError on running
        # foreground drive), then after pause a new submit succeeds and clears old error.
        entered2 = asyncio.Event()
        release2 = asyncio.Event()
        await host.register(_gated_workflow(entered2, release2, workflow_id="g-reset"))
        inv2 = await host.create_invocation("g-reset", input=1)
        fg_run = asyncio.create_task(host.run(inv2))
        await asyncio.wait_for(entered2.wait(), TEST_TIMEOUT)

        # Background submit while foreground run is active fails with Core error.
        await host.submit(inv2)
        with pytest.raises(InvocationControlError):
            await asyncio.wait_for(host.wait(inv2), TEST_TIMEOUT)

        # Pause foreground run, then submit again: old error is cleared and new submit
        # succeeds cleanly.
        pause2 = asyncio.create_task(host.pause(inv2))
        release2.set()
        await asyncio.wait_for(asyncio.gather(fg_run, pause2), TEST_TIMEOUT)

        await host.submit(inv2)
        res2 = await asyncio.wait_for(host.wait(inv2), TEST_TIMEOUT)
        assert res2.state.status == "completed"
        assert dict(res2.outputs) == {"finish": 12}


async def test_drive_exception_bounded_traceback_reset_and_no_unretrieved_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoagent.core.runtime.runtime as core_runtime

    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))

    class _FaultError(RuntimeError):
        pass

    async def _wait_once(host: Host, inv_id: str) -> tuple[BaseException, list[str]]:
        try:
            await host.wait(inv_id)
        except BaseException as exc:  # noqa: BLE001 - Inspect exact raised fault.
            frames = [frame.name for frame in traceback.extract_tb(exc.__traceback__)]
            return exc, frames
        raise AssertionError("Expected fault exception from wait()")

    try:
        entered = asyncio.Event()
        release = asyncio.Event()
        fault_box: list[_FaultError] = [_FaultError("async-fault")]
        injected_ref = weakref.ref(fault_box[0])
        real_settle = core_runtime._settle_slot

        def _faulty_settle(*args: Any, **kwargs: Any) -> Any:
            raise fault_box[0]

        host = Host(
            [
                _gated_workflow(entered, release),
                _failing_workflow(),
                _linear(),
            ]
        )
        await host.start()

        # Normal operator failure returns failed result without raising.
        normal_fail_id = await host.create_invocation("fail", input=1)
        assert (await host.run(normal_fail_id)).state.status == "failed"
        assert (await host.wait(normal_fail_id)).state.status == "failed"

        # Asynchronous background fault: 5 concurrent waiters + 100 repeated waits.
        inv_id = await host.create_invocation("gated", input=1)
        await host.submit(inv_id)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)

        concurrent_waiters = [
            asyncio.create_task(_wait_once(host, inv_id)) for _ in range(5)
        ]
        await asyncio.sleep(0)

        monkeypatch.setattr(core_runtime, "_settle_slot", _faulty_settle)
        release.set()
        concurrent_results = await asyncio.wait_for(
            asyncio.gather(*concurrent_waiters), TEST_TIMEOUT
        )
        monkeypatch.setattr(core_runtime, "_settle_slot", real_settle)

        concurrent_depths = set()
        for caught, frame_names in concurrent_results:
            assert caught is fault_box[0]
            assert "_faulty_settle" in frame_names
            concurrent_depths.add(len(frame_names))
        assert len(concurrent_depths) == 1

        repeated_depths = set()
        for _ in range(100):
            caught, frame_names = await _wait_once(host, inv_id)
            assert caught is fault_box[0]
            assert "_faulty_settle" in frame_names
            repeated_depths.add(len(frame_names))
        assert len(repeated_depths) == 1

        # Foreground error does not overwrite stored background fault; get_result reads
        # Core's native result without raising.
        with pytest.raises(InvocationControlError):
            await host.run(inv_id)
        caught_after, frame_names_after = await _wait_once(host, inv_id)
        assert caught_after is fault_box[0]
        assert len(frame_names_after) in repeated_depths
        assert (await host.get_result(inv_id)).state.status == "failed"

        # Unwatched background fault is retrieved without event-loop warnings.
        entered2 = asyncio.Event()
        release2 = asyncio.Event()
        await host.register(_gated_workflow(entered2, release2, workflow_id="gated2"))
        fault_id_2 = await host.create_invocation("gated2", input=2)
        await host.submit(fault_id_2)
        await asyncio.wait_for(entered2.wait(), TEST_TIMEOUT)
        monkeypatch.setattr(core_runtime, "_settle_slot", _faulty_settle)
        release2.set()
        async with aclosing(host.watch(fault_id_2)) as watcher:
            async for obs in watcher:
                if obs.state.status == "failed":
                    break
        monkeypatch.setattr(core_runtime, "_settle_slot", real_settle)

        # Synchronous fault before first yield also propagates at wait() with bounded depth.
        sync_fault = _FaultError("sync-fault")
        real_start_node = core_runtime._start_node

        def _faulty_start_node(*args: Any, **kwargs: Any) -> Any:
            raise sync_fault

        sync_id = await host.create_invocation("calc", input=1)
        monkeypatch.setattr(core_runtime, "_start_node", _faulty_start_node)
        try:
            await host.submit(sync_id)
            await asyncio.sleep(0)
        finally:
            monkeypatch.setattr(core_runtime, "_start_node", real_start_node)

        sync_depths = set()
        for _ in range(100):
            caught_sync, frame_names_sync = await _wait_once(host, sync_id)
            assert caught_sync is sync_fault
            assert "_faulty_start_node" in frame_names_sync
            sync_depths.add(len(frame_names_sync))
        assert len(sync_depths) == 1

        # Close releases stored exception and traceback references.
        await host.close()
        fault_box.clear()
        concurrent_results.clear()
        concurrent_waiters.clear()
        del caught, caught_after
        gc.collect()
        await asyncio.sleep(0)
        assert injected_ref() is None
        assert unhandled == []
    finally:
        loop.set_exception_handler(previous_handler)


async def test_discarded_watches_are_garbage_collected_while_live_ones_survive() -> (
    None
):
    entered = asyncio.Event()
    release = asyncio.Event()
    host = Host([_gated_workflow(entered, release), _linear()])
    await host.start()
    inv_id = await host.create_invocation("calc", input=1)

    # 1. Unstarted watches dropped by caller are collected while Host stays running.
    unstarted_refs: list[weakref.ReferenceType[Any]] = []
    for _ in range(100):
        watcher = host.watch(inv_id)
        unstarted_refs.append(weakref.ref(watcher))
        del watcher
    gc.collect()
    assert all(ref() is None for ref in unstarted_refs)

    # 2. Early-break watches dropped by caller are collected while Host stays running.
    broken_refs: list[weakref.ReferenceType[Any]] = []
    for _ in range(100):
        watcher = host.watch(inv_id)
        broken_refs.append(weakref.ref(watcher))
        async for obs in watcher:
            assert obs.state.status == "created"
            break
        del watcher
    gc.collect()
    assert all(ref() is None for ref in broken_refs)

    # 3. Caller-held watch after break can continue iterating and receive updates.
    gated_id = await host.create_invocation("gated", input=4)
    retained = host.watch(gated_id)
    async for obs in retained:
        assert obs.state.status == "created"
        break
    gc.collect()
    await host.submit(gated_id)
    await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)
    release.set()
    rest = [obs async for obs in retained]
    assert rest[-1].state.status == "completed"
    assert dict(rest[-1].outputs) == {"finish": 15}

    # 4. In-flight blocked watch is not lost and wakes up cleanly on Host.close().
    blocked_entered = asyncio.Event()
    after_loop = False

    async def _blocked_consumer() -> list[Any]:
        nonlocal after_loop
        local_watch = host.watch(inv_id)
        first = await anext(local_watch)
        assert first.state.status == "created"
        blocked_entered.set()
        items = [obs async for obs in local_watch]
        after_loop = True
        return items

    consumer_task = asyncio.create_task(_blocked_consumer())
    await asyncio.wait_for(blocked_entered.wait(), TEST_TIMEOUT)
    await asyncio.sleep(0)
    gc.collect()

    await asyncio.wait_for(host.close(), TEST_TIMEOUT)
    assert await asyncio.wait_for(consumer_task, TEST_TIMEOUT) == []
    assert after_loop is True


async def test_watch_aclose_consumer_isolation_and_external_caller_cancellation() -> (
    None
):
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))

    try:
        entered = asyncio.Event()
        release = asyncio.Event()
        host = Host([_gated_workflow(entered, release), _linear()])
        await host.start()
        inv_id = await host.create_invocation("calc", input=2)

        # 1. Explicit aclose() while consumer is blocked ends loop cleanly so post-loop
        # code runs (consumer Task is NOT cancelled).
        w1 = host.watch(inv_id)
        first_seen = asyncio.Event()
        after_loop_ran = False

        async def _consumer() -> list[Any]:
            nonlocal after_loop_ran
            collected = []
            async for obs in w1:
                collected.append(obs)
                if len(collected) == 1:
                    first_seen.set()
            after_loop_ran = True
            return collected

        consumer_task = asyncio.create_task(_consumer())
        await asyncio.wait_for(first_seen.wait(), TEST_TIMEOUT)
        await asyncio.sleep(0)

        await asyncio.wait_for(w1.aclose(), TEST_TIMEOUT)
        await asyncio.wait_for(w1.aclose(), TEST_TIMEOUT)

        collected = await asyncio.wait_for(consumer_task, TEST_TIMEOUT)
        assert len(collected) == 1
        assert after_loop_ran is True
        with pytest.raises(StopAsyncIteration):
            await anext(w1)

        # 2. Cancelling the caller of watch.aclose() completes cleanup and propagates
        # the external CancelledError (never swallowed by internal next_task cancel).
        # 2a. Same-tick cancellation on a real Core watch blocked in __anext__.
        w_ext = host.watch(inv_id)
        ext_ready = asyncio.Event()
        ext_after_loop = False

        async def _ext_consumer() -> None:
            nonlocal ext_after_loop
            assert (await anext(w_ext)).state.status == "created"
            ext_ready.set()
            async for _ in w_ext:
                pass
            ext_after_loop = True

        ext_consumer_task = asyncio.create_task(_ext_consumer())
        await asyncio.wait_for(ext_ready.wait(), TEST_TIMEOUT)
        await asyncio.sleep(0)

        # Start aclose() eagerly so it cancels next_task and suspends on awaiting it,
        # then cancel the aclose() caller on the same tick.
        aclose_task = asyncio.Task(w_ext.aclose(), loop=loop, eager_start=True)
        aclose_task.cancel("external-aclose-cancel")
        with pytest.raises(asyncio.CancelledError) as cancel_info:
            await asyncio.wait_for(aclose_task, TEST_TIMEOUT)
        assert cancel_info.value.args == ("external-aclose-cancel",)

        # Consumer still ended cleanly with StopAsyncIteration (not cancelled).
        await asyncio.wait_for(ext_consumer_task, TEST_TIMEOUT)
        assert ext_after_loop is True
        with pytest.raises(StopAsyncIteration):
            await anext(w_ext)

        # 2b. Controlled slow cleanup in core iterator: aclose() waits for both
        # next_task cancellation and core_iter.aclose() before propagating CancelledError.
        cleanup_entered = asyncio.Event()
        allow_cleanup = asyncio.Event()
        next_cleaned = False
        iter_closed = False

        async def _slow_core_iter() -> AsyncIterator[Any]:
            nonlocal next_cleaned, iter_closed
            try:
                yield (await host.get_result(inv_id))
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cleanup_entered.set()
                    await allow_cleanup.wait()
                    next_cleaned = True
                    raise
            finally:
                iter_closed = True

        w_slow = host.watch(inv_id)
        w_slow._core_iter = _slow_core_iter()  # type: ignore[attr-defined]
        assert (await anext(w_slow)).state.status == "created"
        slow_consumer_after = False
        slow_blocked = asyncio.Event()

        async def _slow_consumer() -> None:
            nonlocal slow_consumer_after
            slow_blocked.set()
            async for _ in w_slow:
                pass
            slow_consumer_after = True

        slow_consumer_task = asyncio.create_task(_slow_consumer())
        await asyncio.wait_for(slow_blocked.wait(), TEST_TIMEOUT)
        await asyncio.sleep(0)

        slow_aclose = asyncio.create_task(w_slow.aclose())
        await asyncio.wait_for(cleanup_entered.wait(), TEST_TIMEOUT)
        slow_aclose.cancel("slow-cancel")
        await asyncio.sleep(0)
        assert not slow_aclose.done()

        allow_cleanup.set()
        with pytest.raises(asyncio.CancelledError) as slow_cancel_info:
            await asyncio.wait_for(slow_aclose, TEST_TIMEOUT)
        assert slow_cancel_info.value.args == ("slow-cancel",)
        assert next_cleaned is True
        assert iter_closed is True
        await asyncio.wait_for(slow_consumer_task, TEST_TIMEOUT)
        assert slow_consumer_after is True

        # 3. Sibling watch, external consumer cancel, and terminal delivery once.
        gated_id = await host.create_invocation("gated", input=6)
        sibling = host.watch(gated_id)
        ext_watch = host.watch(gated_id)
        ext_watch_ready = asyncio.Event()

        async def _ext_cancel_consumer() -> None:
            await anext(ext_watch)
            ext_watch_ready.set()
            await anext(ext_watch)

        ext_task = asyncio.create_task(_ext_cancel_consumer())
        await asyncio.wait_for(ext_watch_ready.wait(), TEST_TIMEOUT)
        await asyncio.sleep(0)
        ext_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ext_task

        await host.submit(gated_id)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)
        release.set()
        sibling_statuses = [obs.state.status async for obs in sibling]
        assert sibling_statuses.count("completed") == 1
        assert sibling_statuses[-1] == "completed"
        with pytest.raises(StopAsyncIteration):
            await anext(sibling)

        # 4. Race between explicit aclose() and host.close() on a blocked watch.
        race_watch = host.watch(inv_id)
        race_ready = asyncio.Event()
        race_after = False

        async def _race_consumer() -> None:
            nonlocal race_after
            await anext(race_watch)
            race_ready.set()
            async for _ in race_watch:
                pass
            race_after = True

        race_task = asyncio.create_task(_race_consumer())
        await asyncio.wait_for(race_ready.wait(), TEST_TIMEOUT)
        await asyncio.sleep(0)

        await asyncio.wait_for(
            asyncio.gather(race_watch.aclose(), host.close()), TEST_TIMEOUT
        )
        await asyncio.wait_for(race_task, TEST_TIMEOUT)
        assert race_after is True

        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []
    finally:
        loop.set_exception_handler(prev_handler)


# ---------------------------------------------------------------------------
# 8. Initial batch local failure atomicity
# ---------------------------------------------------------------------------


async def test_initial_batch_local_failure_does_not_start_or_publish() -> None:
    wf_b = _linear("B", version="1")
    wf_broken = Workflow(
        id="broken",
        nodes=(
            Node("entry", Operator("d", _double)),
            Node("island", Operator("i", _inc)),
        ),
        edges=(Edge("loop", "island", "island"),),
        version="1",
    )

    # Compile failure after preparing B
    host_err = Host([wf_b, wf_broken])
    with pytest.raises(WorkflowCompileError):
        await host_err.start()
    assert not host_err.started
    assert not host_err.running
    assert host_err._registry.keys_snapshot() == set()

    # Duplicate within the initial batch itself
    host_self_dup = Host([wf_b, _linear("B", version="1")])
    with pytest.raises(WorkflowAlreadyRegisteredError):
        await host_self_dup.start()
    assert not host_self_dup.started
    assert not host_self_dup.running
    assert host_self_dup._registry.keys_snapshot() == set()


# ---------------------------------------------------------------------------
# 9. Non-scope guardrails
# ---------------------------------------------------------------------------


def test_phase2_non_scope_symbols_not_exported() -> None:
    import autoagent.host as host_pkg

    assert not hasattr(Host, "launch")
    for forbidden in (
        "WorkflowRegistry",
        "EventSubscription",
        "HostInvocation",
        "DatabaseStorage",
        "ArtifactStore",
        "BlobStorage",
        "BackgroundDriveActiveError",
        "HostNotStartedError",
        "HostClosedError",
        "InvocationIdConflictError",
    ):
        assert not hasattr(host_pkg, forbidden)


# ---------------------------------------------------------------------------
# 10. Regression tests for R6 and R7
# ---------------------------------------------------------------------------


async def test_r6_close_waits_for_cancelling_foreground_even_with_queued_submit() -> (
    None
):
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))

    try:
        entered = asyncio.Event()
        release = asyncio.Event()
        cleanup_entered = asyncio.Event()
        cleanup_release = asyncio.Event()
        cleanup_done = asyncio.Event()

        p_entered = asyncio.Event()
        p_release = asyncio.Event()
        queued_calls = 0

        def counted_op(value: int) -> int:
            nonlocal queued_calls
            queued_calls += 1
            return value + 1

        host = Host(
            [
                _gated_workflow(
                    entered,
                    release,
                    workflow_id="r6-fg",
                    cleanup_entered=cleanup_entered,
                    cleanup_release=cleanup_release,
                    cleanup_done=cleanup_done,
                ),
                _gated_workflow(p_entered, p_release, workflow_id="r6-pause"),
                _ask_workflow(workflow_id="r6-ask"),
                _linear("r6-queued", first_op=counted_op),
            ]
        )
        await host.start()

        # Inactive invocations that must keep their state across close().
        created_id = await host.create_invocation("r6-queued", input=1)
        created_live = await host.get_result(created_id)

        paused_id = await host.create_invocation("r6-pause", input=2)
        paused_live = await host.get_result(paused_id)
        await host.submit(paused_id)
        await asyncio.wait_for(p_entered.wait(), TEST_TIMEOUT)
        pause_task = asyncio.create_task(host.pause(paused_id))
        p_release.set()
        assert (await asyncio.wait_for(pause_task, TEST_TIMEOUT)).state.status == (
            "paused"
        )

        suspended_id = await host.create_invocation("r6-ask", input=3)
        suspended_live = await host.get_result(suspended_id)
        assert (await host.run(suspended_id)).state.status == "suspended"

        # Exact R6 scenario:
        # 1. Foreground run() enters operator.
        # 2. cancel() transitions invocation to cancelling and blocks in cleanup.
        # 3. submit() queues a background Task (drive_task is not None).
        # 4. Concurrent close() must wait for cleanup_release before closing.
        fg_id = await host.create_invocation("r6-fg", input=4)
        fg_live = await host.get_result(fg_id)
        run_task = asyncio.create_task(host.run(fg_id))
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)

        cancel_task = asyncio.create_task(host.cancel(fg_id))
        await asyncio.wait_for(cleanup_entered.wait(), TEST_TIMEOUT)
        assert (await host.get_invocation(fg_id)).status == "cancelling"

        # Queue background submits on both the cancelling foreground invocation and
        # the idle created invocation right before closing.
        await host.submit(fg_id)
        await host.submit(created_id)
        assert (await host.get_invocation(fg_id)).has_active_drive is True
        assert (await host.get_invocation(created_id)).has_active_drive is True

        close_a = asyncio.Task(host.close(), loop=loop, eager_start=True)
        close_b = asyncio.create_task(host.close())
        # Give either caller a chance to return early while cleanup is blocked.
        # A fixed number of loop turns can miss the queued task's done callbacks.
        try:
            finished, _ = await asyncio.wait(
                {close_a, close_b}, timeout=0.05, return_when=asyncio.FIRST_COMPLETED
            )
            assert not finished, "close() returned before foreground cleanup finished"
            assert not host.closed
            assert not cleanup_done.is_set()
            assert not run_task.done()
            assert not cancel_task.done()
        finally:
            cleanup_release.set()
            await asyncio.wait_for(asyncio.gather(close_a, close_b), TEST_TIMEOUT)
        assert host.closed
        assert cleanup_done.is_set()
        assert fg_live.state.status == "cancelled"

        # External caller tasks were NOT cancelled; both received Core's result.
        run_res = await asyncio.wait_for(run_task, TEST_TIMEOUT)
        cancel_res = await asyncio.wait_for(cancel_task, TEST_TIMEOUT)
        assert run_res.state.status == "cancelled"
        assert cancel_res.state.status == "cancelled"

        # Queued submit on created did not start; inactive states remained intact.
        assert queued_calls == 0
        assert created_live.state.status == "created"
        assert paused_live.state.status == "paused"
        assert suspended_live.state.status == "suspended"

        # close() remains idempotent.
        await host.close()

        stray = [
            t
            for t in asyncio.all_tasks()
            if not t.done() and t.get_name().startswith("autoagent-host:")
        ]
        assert stray == []
        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []
    finally:
        loop.set_exception_handler(prev_handler)


async def test_r7_foreground_and_control_updated_at_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoagent.core.runtime.runtime as core_runtime
    import autoagent.host.host as host_module

    ticks = iter(range(1_000, 100_000, 1_000))
    monkeypatch.setattr(host_module, "_now_us", lambda: next(ticks))

    class _FaultError(RuntimeError):
        pass

    real_settle = core_runtime._settle_slot

    def _faulty_settle(*args: Any, **kwargs: Any) -> Any:
        raise _FaultError("injected fault")

    def _ask_then_block_wf(
        workflow_id: str,
        cont_entered: asyncio.Event,
        cont_release: asyncio.Event,
    ) -> Workflow:
        def ask(value: int) -> Suspension:
            return RuntimeAPI.current().suspend(request="go", output=value)

        async def cont(value: int, ok: bool) -> int:
            cont_entered.set()
            await cont_release.wait()
            return value + 10 if ok else value

        return Workflow(
            id=workflow_id,
            nodes=(Node("exit", Operator("ab", ask, continuations={"c": cont})),),
            edges=(),
            version="1",
        )

    run_ok_entered = asyncio.Event()
    run_ok_release = asyncio.Event()
    run_cancel_entered = asyncio.Event()
    run_cancel_release = asyncio.Event()
    run_err_entered = asyncio.Event()
    run_err_release = asyncio.Event()
    res_ok_entered = asyncio.Event()
    res_ok_release = asyncio.Event()
    res_cancel_entered = asyncio.Event()
    res_cancel_release = asyncio.Event()
    res_err_entered = asyncio.Event()
    res_err_release = asyncio.Event()
    ctrl_entered = asyncio.Event()
    ctrl_release = asyncio.Event()
    ctrl_clean_entered = asyncio.Event()
    ctrl_clean_release = asyncio.Event()

    async with Host(
        [
            _gated_workflow(run_ok_entered, run_ok_release, workflow_id="r7-run-ok"),
            _gated_workflow(
                run_cancel_entered, run_cancel_release, workflow_id="r7-run-cancel"
            ),
            _gated_workflow(run_err_entered, run_err_release, workflow_id="r7-run-err"),
            _ask_then_block_wf("r7-res-ok", res_ok_entered, res_ok_release),
            _ask_then_block_wf("r7-res-cancel", res_cancel_entered, res_cancel_release),
            _ask_then_block_wf("r7-res-err", res_err_entered, res_err_release),
            _gated_workflow(
                ctrl_entered,
                ctrl_release,
                workflow_id="r7-ctrl",
                cleanup_entered=ctrl_clean_entered,
                cleanup_release=ctrl_clean_release,
            ),
            _ask_workflow(workflow_id="r7-ask"),
        ]
    ) as host:
        # 1. Foreground run(): updated while running and again on normal completion.
        id_ok = await host.create_invocation("r7-run-ok", input=1)
        info_created = await host.get_invocation(id_ok)
        assert info_created.updated_at == info_created.created_at

        t_ok = asyncio.create_task(host.run(id_ok))
        await asyncio.wait_for(run_ok_entered.wait(), TEST_TIMEOUT)
        info_running = await host.get_invocation(id_ok)
        assert info_running.status == "running"
        assert info_running.created_at == info_created.created_at
        assert info_running.updated_at > info_created.updated_at

        run_ok_release.set()
        res_ok = await asyncio.wait_for(t_ok, TEST_TIMEOUT)
        assert res_ok.state.status == "completed"
        info_done = await host.get_invocation(id_ok)
        assert info_done.created_at == info_created.created_at
        assert info_done.updated_at > info_running.updated_at

        # 2. Foreground run(): updated while running and again on external cancel.
        id_cancel = await host.create_invocation("r7-run-cancel", input=2)
        c_created = await host.get_invocation(id_cancel)
        t_cancel = asyncio.create_task(host.run(id_cancel))
        await asyncio.wait_for(run_cancel_entered.wait(), TEST_TIMEOUT)
        c_running = await host.get_invocation(id_cancel)
        assert c_running.created_at == c_created.created_at
        assert c_running.updated_at > c_created.updated_at

        t_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_cancel
        c_after = await host.get_invocation(id_cancel)
        assert c_after.status == "cancelled"
        assert c_after.created_at == c_created.created_at
        assert c_after.updated_at > c_running.updated_at

        # 3. Foreground run(): updated while running and again on non-cancel exception.
        id_err = await host.create_invocation("r7-run-err", input=3)
        e_created = await host.get_invocation(id_err)
        t_err = asyncio.create_task(host.run(id_err))
        await asyncio.wait_for(run_err_entered.wait(), TEST_TIMEOUT)
        e_running = await host.get_invocation(id_err)
        assert e_running.created_at == e_created.created_at
        assert e_running.updated_at > e_created.updated_at

        monkeypatch.setattr(core_runtime, "_settle_slot", _faulty_settle)
        try:
            run_err_release.set()
            with pytest.raises(_FaultError, match="injected fault"):
                await asyncio.wait_for(t_err, TEST_TIMEOUT)
        finally:
            monkeypatch.setattr(core_runtime, "_settle_slot", real_settle)
        e_after = await host.get_invocation(id_err)
        assert e_after.status == "failed"
        assert e_after.created_at == e_created.created_at
        assert e_after.updated_at > e_running.updated_at

        # 4. Foreground resume(): normal completion, cancellation, and exception exit.
        id_rok = await host.create_invocation("r7-res-ok", input=4)
        rok_created = (await host.get_invocation(id_rok)).created_at
        rok_susp = await host.run(id_rok)
        [rok_sid] = rok_susp.state.suspensions
        rok_ts_susp = (await host.get_invocation(id_rok)).updated_at

        t_rok = asyncio.create_task(host.resume(id_rok, {rok_sid: True}))
        await asyncio.wait_for(res_ok_entered.wait(), TEST_TIMEOUT)
        rok_running = await host.get_invocation(id_rok)
        assert rok_running.created_at == rok_created
        assert rok_running.updated_at > rok_ts_susp
        res_ok_release.set()
        assert (await asyncio.wait_for(t_rok, TEST_TIMEOUT)).state.status == "completed"
        rok_done = await host.get_invocation(id_rok)
        assert rok_done.created_at == rok_created
        assert rok_done.updated_at > rok_running.updated_at

        id_rc = await host.create_invocation("r7-res-cancel", input=5)
        rc_created = (await host.get_invocation(id_rc)).created_at
        rc_susp = await host.run(id_rc)
        [rc_sid] = rc_susp.state.suspensions
        rc_ts_susp = (await host.get_invocation(id_rc)).updated_at

        t_rc = asyncio.create_task(host.resume(id_rc, {rc_sid: True}))
        await asyncio.wait_for(res_cancel_entered.wait(), TEST_TIMEOUT)
        rc_running = await host.get_invocation(id_rc)
        assert rc_running.created_at == rc_created
        assert rc_running.updated_at > rc_ts_susp
        t_rc.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_rc
        rc_after = await host.get_invocation(id_rc)
        assert rc_after.status == "cancelled"
        assert rc_after.created_at == rc_created
        assert rc_after.updated_at > rc_running.updated_at

        id_re = await host.create_invocation("r7-res-err", input=6)
        re_created = (await host.get_invocation(id_re)).created_at
        re_susp = await host.run(id_re)
        [re_sid] = re_susp.state.suspensions
        re_ts_susp = (await host.get_invocation(id_re)).updated_at

        t_re = asyncio.create_task(host.resume(id_re, {re_sid: True}))
        await asyncio.wait_for(res_err_entered.wait(), TEST_TIMEOUT)
        re_running = await host.get_invocation(id_re)
        assert re_running.created_at == re_created
        assert re_running.updated_at > re_ts_susp
        monkeypatch.setattr(core_runtime, "_settle_slot", _faulty_settle)
        try:
            res_err_release.set()
            with pytest.raises(_FaultError, match="injected fault"):
                await asyncio.wait_for(t_re, TEST_TIMEOUT)
        finally:
            monkeypatch.setattr(core_runtime, "_settle_slot", real_settle)
        re_after = await host.get_invocation(id_re)
        assert re_after.status == "failed"
        assert re_after.created_at == re_created
        assert re_after.updated_at > re_running.updated_at

        # 5. Control primitives: pause, cancel, and respond maintain updated_at while
        # preserving created_at.
        id_ctrl = await host.create_invocation("r7-ctrl", input=7)
        ctrl_created = (await host.get_invocation(id_ctrl)).created_at
        t_ctrl_run = asyncio.create_task(host.run(id_ctrl))
        await asyncio.wait_for(ctrl_entered.wait(), TEST_TIMEOUT)
        ts_ctrl_run = (await host.get_invocation(id_ctrl)).updated_at

        t_pause = asyncio.create_task(host.pause(id_ctrl))
        await asyncio.sleep(0)
        pausing_info = await host.get_invocation(id_ctrl)
        assert pausing_info.status == "pausing"
        assert pausing_info.created_at == ctrl_created
        assert pausing_info.updated_at > ts_ctrl_run

        t_cancel_ctrl = asyncio.create_task(host.cancel(id_ctrl))
        await asyncio.wait_for(ctrl_clean_entered.wait(), TEST_TIMEOUT)
        cancelling_info = await host.get_invocation(id_ctrl)
        assert cancelling_info.status == "cancelling"
        assert cancelling_info.created_at == ctrl_created
        assert cancelling_info.updated_at > pausing_info.updated_at

        ctrl_clean_release.set()
        await asyncio.wait_for(
            asyncio.gather(t_ctrl_run, t_pause, t_cancel_ctrl), TEST_TIMEOUT
        )
        ctrl_done = await host.get_invocation(id_ctrl)
        assert ctrl_done.status == "cancelled"
        assert ctrl_done.created_at == ctrl_created
        assert ctrl_done.updated_at > cancelling_info.updated_at

        id_resp = await host.create_invocation("r7-ask", input=8)
        resp_created = (await host.get_invocation(id_resp)).created_at
        resp_susp = await host.run(id_resp)
        [resp_sid] = resp_susp.state.suspensions
        ts_before_resp = (await host.get_invocation(id_resp)).updated_at
        await host.respond(id_resp, {resp_sid: True})
        resp_after = await host.get_invocation(id_resp)
        assert resp_after.created_at == resp_created
        assert resp_after.updated_at > ts_before_resp
