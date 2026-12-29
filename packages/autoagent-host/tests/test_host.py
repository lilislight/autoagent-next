"""Comprehensive behavioral tests for Phase 2 in-process Host runtime."""

from __future__ import annotations

import asyncio
import gc
import threading
import traceback
import weakref
from collections.abc import Awaitable, Callable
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
    InvocationInfo,
    InvocationNotFoundError,
    WorkflowAlreadyRegisteredError,
    WorkflowNotFoundError,
    WorkflowRegistry,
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
) -> Workflow:
    def commit(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"committed": ctx.output, "shared": {"count": 1}})

    async def wait_gate(value: int) -> int:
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
        await host.launch("x")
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
    assert len(host.registry) == 0

    await host.start()
    assert host.started
    assert host.running
    assert not host.closed
    assert len(host.registry) == 1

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
        await host.create_invocation("calc", input=1)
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
        await host.launch(inv_id)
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
            await host.create_invocation("calc", input=1)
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
    # Already-cancelling active drive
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
    await host.launch(paused_id)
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
    await host.launch(cancelling_id)
    await asyncio.wait_for(c_entered.wait(), TEST_TIMEOUT)
    cancel_caller = asyncio.create_task(host.cancel(cancelling_id))
    await asyncio.wait_for(c_clean_entered.wait(), TEST_TIMEOUT)
    assert (await host.get_invocation(cancelling_id)).status == "cancelling"

    # Natural completion right as close() starts: release gate before close().
    nat_id = await host.create_invocation("nat-wf", input=5)
    nat_live = await host.get_result(nat_id)
    await host.launch(nat_id)
    await asyncio.wait_for(nat_entered.wait(), TEST_TIMEOUT)
    nat_release.set()

    close_task = asyncio.create_task(host.close())
    # Give close a tick while cancelling_wf is still held in cleanup.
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


async def test_cross_loop_operations_raise_host_state_error_without_side_effects() -> (
    None
):
    entered = asyncio.Event()
    release = asyncio.Event()
    async with Host([_gated_workflow(entered, release), _linear()]) as host:
        inv_id = await host.create_invocation("gated", input=5)
        await host.launch(inv_id)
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
                await host.launch(inv_id)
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
                await host.close()

        await _run_in_other_loop(probe_from_other_loop)

        # Zero side effects on owning loop: Host still running, registry & drive intact.
        assert host.running
        assert len(host.registry) == 2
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

        # Runtime dynamic register accepts Workflow or WorkflowIR.
        returned_v2 = await host.register(wf_v2)
        assert returned_v2 is host.registry.get_ir("pipe", "2")
        returned_ir = await host.register(ir_single)
        assert returned_ir is ir_single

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


async def test_registry_property_allows_direct_sync_access() -> None:
    external = WorkflowRegistry([_linear("ext", version="1")])
    host = Host(registry=external)
    assert host.registry is external
    # Direct sync calls on host.registry bypass Host lifecycle checks.
    assert host.registry.get_ir("ext", "1").workflow_id == "ext"
    await host.start()
    await host.close()
    assert len(host.registry) == 1
    assert host.registry.get_ir("ext", "1").workflow_id == "ext"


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
        before_count = len(await host.list_invocations())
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

        assert len(await host.list_invocations()) == before_count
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
# 4. Driving, admission, concurrency, boundaries & timestamps
# ---------------------------------------------------------------------------


async def test_concurrent_drives_admission_and_boundaries() -> None:
    entered_a = asyncio.Event()
    release_a = asyncio.Event()
    entered_b = asyncio.Event()
    release_b = asyncio.Event()

    async with Host(
        [
            _gated_workflow(entered_a, release_a, workflow_id="ga"),
            _gated_workflow(entered_b, release_b, workflow_id="gb"),
            _ask_workflow(),
            _linear(),
            _failing_workflow(),
        ]
    ) as host:
        # True concurrency: both operators enter before either is released.
        inv_a = await host.create_invocation("ga", input=1)
        inv_b = await host.create_invocation("gb", input=2)
        await host.launch(inv_a)
        await host.launch(inv_b)
        await asyncio.wait_for(
            asyncio.gather(entered_a.wait(), entered_b.wait()), TEST_TIMEOUT
        )
        assert (await host.get_invocation(inv_a)).has_active_drive is True
        assert (await host.get_invocation(inv_b)).has_active_drive is True

        # Concurrent duplicate launch: only one admitted, the other fails immediately.
        inv_race = await host.create_invocation("ga", input=3)
        entered_a.clear()
        t1 = asyncio.create_task(host.launch(inv_race))
        t2 = asyncio.create_task(host.launch(inv_race))
        outcomes = await asyncio.gather(t1, t2, return_exceptions=True)
        assert outcomes.count(None) == 1
        errors = [o for o in outcomes if isinstance(o, BaseException)]
        assert len(errors) == 1
        assert isinstance(errors[0], InvocationControlError)

        # Immediately after launch returns, pause/cancel work (proving admission).
        inv_cancel = await host.create_invocation("gb", input=9)
        await host.launch(inv_cancel)
        cancelled = await host.cancel(inv_cancel)
        assert cancelled.state.status == "cancelled"

        # Pause boundary resets has_active_drive while keeping invocation resumable.
        pause_task = asyncio.create_task(host.pause(inv_a))
        release_a.set()
        paused = await asyncio.wait_for(pause_task, TEST_TIMEOUT)
        assert paused.state.status == "paused"
        paused_info = await host.get_invocation(inv_a)
        assert paused_info.status == "paused"
        assert paused_info.has_active_drive is False

        # Re-run from paused boundary to completion.
        res_a = await host.run(inv_a)
        assert res_a.state.status == "completed"
        assert dict(res_a.outputs) == {"finish": 12}

        release_b.set()
        res_b = await asyncio.wait_for(host.wait(inv_b), TEST_TIMEOUT)
        assert res_b.state.status == "completed"
        await asyncio.wait_for(host.wait(inv_race), TEST_TIMEOUT)

        # Suspension boundary resets has_active_drive; resume/respond work.
        inv_ask = await host.create_invocation("ask", input=5)
        info_created = await host.get_invocation(inv_ask)
        assert isinstance(info_created.created_at, int)
        assert info_created.updated_at >= info_created.created_at

        suspended = await host.run(inv_ask)
        assert suspended.state.status == "suspended"
        susp_info = await host.get_invocation(inv_ask)
        assert susp_info.status == "suspended"
        assert susp_info.has_active_drive is False
        assert susp_info.suspension_count == 1
        assert susp_info.updated_at >= info_created.updated_at

        # Empty mapping and unknown suspension ID rejected by Core immediately.
        with pytest.raises(InvocationControlError):
            await host.launch(inv_ask, responses={})
        with pytest.raises(InvocationControlError):
            await host.resume(inv_ask, {})
        with pytest.raises(InvocationControlError):
            await host.respond(inv_ask, {})
        with pytest.raises(InvocationControlError):
            await host.launch(inv_ask, responses={"unknown-id": True})

        [sid] = suspended.state.suspensions
        await host.launch(inv_ask, responses={sid: True})
        final_ask = await host.wait(inv_ask)
        assert final_ask.state.status == "completed"
        assert dict(final_ask.outputs) == {"exit": 105}

        # Immediate completion & immediate failed result are both admitted by launch.
        inv_fast = await host.create_invocation("calc", input=3)
        await host.launch(inv_fast)
        fast_res = await host.wait(inv_fast)
        assert fast_res.state.status == "completed"
        assert dict(fast_res.outputs) == {"finish": 7}

        inv_fail = await host.create_invocation("fail", input=1)
        await host.launch(inv_fail)
        fail_res = await host.wait(inv_fail)
        assert fail_res.state.status == "failed"
        assert len(fail_res.errors) == 1

        # Restarting terminal invocations fails immediately at launch/run.
        for terminal_id in (inv_fast, inv_fail, inv_cancel):
            with pytest.raises(InvocationControlError):
                await host.launch(terminal_id)
            with pytest.raises(InvocationControlError):
                await host.run(terminal_id)


# ---------------------------------------------------------------------------
# 5. Query, Result Context (DEC-041), & Watch
# ---------------------------------------------------------------------------


async def test_query_lightweight_summary_and_result_context_semantics() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async with Host([_gated_workflow(entered, release), _linear()]) as host:
        id1 = await host.create_invocation("gated", input=10)
        id2 = await host.create_invocation("calc", input=2)
        await host.run(id2)

        # InvocationInfo has strictly the 8 lightweight metadata fields.
        info = await host.get_invocation(id2)
        assert isinstance(info, InvocationInfo)
        assert tuple(f.name for f in fields(InvocationInfo)) == (
            "invocation_id",
            "workflow_id",
            "workflow_version",
            "status",
            "has_active_drive",
            "suspension_count",
            "created_at",
            "updated_at",
        )
        assert info.status == "completed"
        assert info.has_active_drive is False
        assert info.suspension_count == 0

        # Filtering & creation order.
        all_infos = await host.list_invocations()
        assert [item.invocation_id for item in all_infos] == [id1, id2]
        assert [
            item.invocation_id
            for item in await host.list_invocations(workflow_id="calc")
        ] == [id2]
        assert [
            item.invocation_id for item in await host.list_invocations(status="created")
        ] == [id1]
        assert await host.list_invocations(workflow_id="calc", status="created") == []

        # Non-terminal get_result and idle wait return Live View; drive wait returns boundary.
        live_before = await host.get_result(id1)
        idle_wait_before = await host.wait(id1)
        assert live_before.state.status == "created"
        assert idle_wait_before.state.status == "created"

        await host.launch(id1)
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

        await host.launch(inv_id)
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
    await host.launch(paused_id)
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

        async def _drain(
            iterator: Any,
        ) -> list[Any]:
            return [item async for item in iterator]

        blocked_tasks.append(asyncio.create_task(_drain(active_watch)))

    # Let blocked tasks enter Core watch wait before closing.
    await asyncio.sleep(0)
    await asyncio.wait_for(host.close(), TEST_TIMEOUT)

    # Blocked consumers wake up and finish cleanly (no CancelledError, no forged terminal).
    for task in blocked_tasks:
        trailing = await asyncio.wait_for(task, TEST_TIMEOUT)
        assert trailing == []

    # Unstarted watches also end immediately with StopAsyncIteration.
    for unstarted in unstarted_watches:
        with pytest.raises(StopAsyncIteration):
            await anext(unstarted)


# ---------------------------------------------------------------------------
# 6. Parallel approval (running suspension)
# ---------------------------------------------------------------------------


async def test_parallel_approval_resume_launch_respond_and_duplicate_rejection() -> (
    None
):
    # 6a. Foreground resume waits on original drive boundary.
    entered_1 = asyncio.Event()
    release_1 = asyncio.Event()
    resumed_1 = asyncio.Event()

    # 6b. Background launch with responses returns BEFORE blocked branch is released.
    entered_2 = asyncio.Event()
    release_2 = asyncio.Event()
    resumed_2 = asyncio.Event()

    # 6c. respond does not start a second drive; duplicate response fails without harming drive.
    entered_3 = asyncio.Event()
    release_3 = asyncio.Event()
    resumed_3 = asyncio.Event()

    async with Host(
        [
            _parallel_approval_workflow(
                entered_1, release_1, approval_resumed=resumed_1, workflow_id="p1"
            ),
            _parallel_approval_workflow(
                entered_2, release_2, approval_resumed=resumed_2, workflow_id="p2"
            ),
            _parallel_approval_workflow(
                entered_3, release_3, approval_resumed=resumed_3, workflow_id="p3"
            ),
        ]
    ) as host:

        async def _wait_for_suspension(inv_id: str) -> str:
            async with aclosing(host.watch(inv_id)) as watcher:
                async for obs in watcher:
                    if obs.state.suspensions:
                        return next(iter(obs.state.suspensions))
            raise AssertionError("Suspension never appeared")

        # 6a: foreground resume on running invocation
        id1 = await host.create_invocation("p1", input=2)
        await host.launch(id1)
        await asyncio.wait_for(entered_1.wait(), TEST_TIMEOUT)
        sid1 = await asyncio.wait_for(_wait_for_suspension(id1), TEST_TIMEOUT)
        assert (await host.get_invocation(id1)).status == "running"
        assert (await host.get_invocation(id1)).suspension_count == 1

        resume_task = asyncio.create_task(host.resume(id1, {sid1: 5}))
        await asyncio.wait_for(resumed_1.wait(), TEST_TIMEOUT)
        assert not resume_task.done()  # Still waiting for original drive boundary!
        release_1.set()
        res1 = await asyncio.wait_for(resume_task, TEST_TIMEOUT)
        assert res1.state.status == "completed"
        assert dict(res1.outputs) == {"long": 20, "approve": 7}

        # 6b: launch(id, responses=...) returns immediately before blocked branch finishes
        id2 = await host.create_invocation("p2", input=3)
        await host.launch(id2)
        await asyncio.wait_for(entered_2.wait(), TEST_TIMEOUT)
        sid2 = await asyncio.wait_for(_wait_for_suspension(id2), TEST_TIMEOUT)

        await asyncio.wait_for(host.launch(id2, responses={sid2: 10}), TEST_TIMEOUT)
        await asyncio.wait_for(resumed_2.wait(), TEST_TIMEOUT)
        assert (await host.get_invocation(id2)).status == "running"
        assert (await host.get_invocation(id2)).has_active_drive is True

        # Duplicate submission for the already-consumed suspension ID fails cleanly.
        with pytest.raises(InvocationControlError):
            await host.launch(id2, responses={sid2: 99})
        with pytest.raises(InvocationControlError):
            await host.resume(id2, {sid2: 99})

        release_2.set()
        res2 = await asyncio.wait_for(host.wait(id2), TEST_TIMEOUT)
        assert res2.state.status == "completed"
        assert dict(res2.outputs) == {"long": 30, "approve": 13}

        # 6c: respond submits without starting a drive, duplicate fails once only
        id3 = await host.create_invocation("p3", input=4)
        await host.launch(id3)
        await asyncio.wait_for(entered_3.wait(), TEST_TIMEOUT)
        sid3 = await asyncio.wait_for(_wait_for_suspension(id3), TEST_TIMEOUT)

        await host.respond(id3, {sid3: 6})
        await asyncio.wait_for(resumed_3.wait(), TEST_TIMEOUT)
        with pytest.raises(InvocationControlError):
            await host.respond(id3, {sid3: 6})

        release_3.set()
        res3 = await asyncio.wait_for(host.wait(id3), TEST_TIMEOUT)
        assert res3.state.status == "completed"
        assert dict(res3.outputs) == {"long": 40, "approve": 10}


# ---------------------------------------------------------------------------
# 7. Cancellation isolation & exception visibility
# ---------------------------------------------------------------------------


async def test_caller_cancellation_does_not_cancel_admitted_drive() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    p_entered = asyncio.Event()
    p_release = asyncio.Event()
    p_resumed = asyncio.Event()

    async with Host(
        [
            _gated_workflow(entered, release),
            _parallel_approval_workflow(
                p_entered, p_release, approval_resumed=p_resumed
            ),
        ]
    ) as host:
        # Cancel outer run() and one concurrent wait(); another wait() gets result.
        inv_id = await host.create_invocation("gated", input=4)
        run_caller = asyncio.create_task(host.run(inv_id))
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)

        waiter_cancelled = asyncio.create_task(host.wait(inv_id))
        waiter_survivor = asyncio.create_task(host.wait(inv_id))
        await asyncio.sleep(0)

        run_caller.cancel()
        waiter_cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_caller
        with pytest.raises(asyncio.CancelledError):
            await waiter_cancelled

        assert (await host.get_invocation(inv_id)).has_active_drive is True
        release.set()
        survivor_res = await asyncio.wait_for(waiter_survivor, TEST_TIMEOUT)
        assert survivor_res.state.status == "completed"
        assert dict(survivor_res.outputs) == {"finish": 15}

        # Cancel outer resume(): committed response is NOT rolled back and drive finishes.
        p_id = await host.create_invocation("parallel-approval", input=5)
        await host.launch(p_id)
        await asyncio.wait_for(p_entered.wait(), TEST_TIMEOUT)
        async with aclosing(host.watch(p_id)) as watcher:
            async for obs in watcher:
                if obs.state.suspensions:
                    sid = next(iter(obs.state.suspensions))
                    break

        resume_caller = asyncio.create_task(host.resume(p_id, {sid: 7}))
        await asyncio.wait_for(p_resumed.wait(), TEST_TIMEOUT)
        resume_caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await resume_caller

        p_release.set()
        final_p = await asyncio.wait_for(host.wait(p_id), TEST_TIMEOUT)
        assert final_p.state.status == "completed"
        assert dict(final_p.outputs) == {"long": 50, "approve": 12}


async def test_drive_exception_visibility_and_no_unretrieved_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))

    try:
        entered = asyncio.Event()
        release = asyncio.Event()

        class _InjectedFault(RuntimeError):
            pass

        injected = _InjectedFault("controlled runtime fault")

        import autoagent.core.runtime.runtime as core_runtime

        real_settle = core_runtime._settle_slot

        def _faulty_settle(*args: Any, **kwargs: Any) -> Any:
            raise injected

        async with Host(
            [_gated_workflow(entered, release), _failing_workflow()]
        ) as host:
            # Normal operator failure returns failed InvocationResult without raising.
            normal_fail_id = await host.create_invocation("fail", input=1)
            normal_res = await host.run(normal_fail_id)
            assert normal_res.state.status == "failed"
            assert (await host.wait(normal_fail_id)).state.status == "failed"

            # Controllable post-admission fault: waiter during drive AND wait after slot
            # clearance both receive the exact same exception; get_result reads Core result.
            fault_id = await host.create_invocation("gated", input=1)
            await host.launch(fault_id)
            await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)

            active_waiter = asyncio.create_task(host.wait(fault_id))
            await asyncio.sleep(0)

            monkeypatch.setattr(core_runtime, "_settle_slot", _faulty_settle)
            release.set()

            with pytest.raises(_InjectedFault) as during_exc:
                await asyncio.wait_for(active_waiter, TEST_TIMEOUT)
            assert during_exc.value is injected

            monkeypatch.setattr(core_runtime, "_settle_slot", real_settle)

            info = await host.get_invocation(fault_id)
            assert info.has_active_drive is False
            assert info.status == "failed"

            # Subsequent wait() after slot clearance still raises the exact same fault.
            with pytest.raises(_InjectedFault) as after_exc:
                await host.wait(fault_id)
            assert after_exc.value is injected

            # Admission errors only return to that caller and do NOT overwrite last_drive_error.
            with pytest.raises(InvocationControlError):
                await host.run(fault_id)
            with pytest.raises(_InjectedFault) as after_admit_exc:
                await host.wait(fault_id)
            assert after_admit_exc.value is injected

            # Admission error on a healthy invocation does NOT poison subsequent wait().
            healthy_id = await host.create_invocation("fail", input=2)
            with pytest.raises(InvocationControlError):
                await host.launch(healthy_id, responses={})
            assert (await host.wait(healthy_id)).state.status == "created"

            # get_result() always reads Core's result without raising the drive exception.
            core_res = await host.get_result(fault_id)
            assert core_res.state.status == "failed"

            # Unwatched background launch fault is retrieved without warnings.
            entered2 = asyncio.Event()
            release2 = asyncio.Event()
            await host.register(
                _gated_workflow(entered2, release2, workflow_id="gated2")
            )
            fault_id_2 = await host.create_invocation("gated2", input=2)
            await host.launch(fault_id_2)
            await asyncio.wait_for(entered2.wait(), TEST_TIMEOUT)
            monkeypatch.setattr(core_runtime, "_settle_slot", _faulty_settle)
            release2.set()
            # Wait for Core status to settle via watch, without calling wait().
            async with aclosing(host.watch(fault_id_2)) as watcher:
                async for obs in watcher:
                    if obs.state.status == "failed":
                        break
            monkeypatch.setattr(core_runtime, "_settle_slot", real_settle)
            with pytest.raises(_InjectedFault):
                await host.wait(fault_id_2)

        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []
    finally:
        loop.set_exception_handler(previous_handler)


# ---------------------------------------------------------------------------
# 8. Initial batch rollback on external Registry
# ---------------------------------------------------------------------------


async def test_initial_batch_failure_rolls_back_external_registry() -> None:
    wf_a = _linear("A", version="1")
    wf_b = _linear("B", version="1")
    wf_a_dup = _linear("A", version="1", first_op=_inc)
    wf_broken = Workflow(
        id="broken",
        nodes=(
            Node("entry", Operator("d", _double)),
            Node("island", Operator("i", _inc)),
        ),
        edges=(Edge("loop", "island", "island"),),
        version="1",
    )

    # Duplicate collision after registering B
    registry_dup = WorkflowRegistry([wf_a])
    orig_ir_a = registry_dup.get_ir("A", "1")
    host_dup = Host([wf_b, wf_a_dup], registry=registry_dup)
    with pytest.raises(WorkflowAlreadyRegisteredError):
        await host_dup.start()
    assert not host_dup.started
    assert not host_dup.running
    assert host_dup.registry is registry_dup
    assert len(registry_dup) == 1
    assert registry_dup.get_ir("A", "1") is orig_ir_a
    with pytest.raises(WorkflowNotFoundError):
        registry_dup.get_ir("B", "1")

    # Compile failure after registering B
    registry_err = WorkflowRegistry([wf_a])
    orig_ir_a2 = registry_err.get_ir("A", "1")
    host_err = Host([wf_b, wf_broken], registry=registry_err)
    with pytest.raises(WorkflowCompileError):
        await host_err.start()
    assert not host_err.started
    assert not host_err.running
    assert host_err.registry is registry_err
    assert len(registry_err) == 1
    assert registry_err.get_ir("A", "1") is orig_ir_a2
    with pytest.raises(WorkflowNotFoundError):
        registry_err.get_ir("B", "1")

    # Duplicate within the initial batch itself
    registry_self_dup = WorkflowRegistry([wf_a])
    host_self_dup = Host([wf_b, _linear("B", version="1")], registry=registry_self_dup)
    with pytest.raises(WorkflowAlreadyRegisteredError):
        await host_self_dup.start()
    assert not host_self_dup.started
    assert len(registry_self_dup) == 1
    assert registry_self_dup.get_ir("A", "1") is registry_self_dup.get_ir("A", "1")


# ---------------------------------------------------------------------------
# 9. Non-scope guardrails
# ---------------------------------------------------------------------------


def test_phase2_non_scope_symbols_not_exported() -> None:
    import autoagent.host as host_pkg

    for forbidden in (
        "EventSubscription",
        "HostInvocation",
        "Storage",
        "MemoryStorage",
        "DatabaseStorage",
        "Codec",
        "BackgroundDriveActiveError",
        "HostNotStartedError",
        "HostClosedError",
        "InvocationIdConflictError",
    ):
        assert not hasattr(host_pkg, forbidden)


# ---------------------------------------------------------------------------
# 10. Review regression tests (R1 - R5 & cleanup invariants)
# ---------------------------------------------------------------------------


async def test_r1_resume_none_matches_core_and_never_triggers_run() -> None:
    calls = 0

    def counted_zero() -> int:
        nonlocal calls
        calls += 1
        return 42

    zero_wf = Workflow(
        id="counted-zero",
        nodes=(Node("exit", Operator("z", counted_zero)),),
        edges=(),
        version="1",
    )

    # Core baseline: Invocation.resume(None) raises InvocationControlError.
    with pytest.raises(InvocationControlError):
        await Invocation(zero_wf).resume(None)  # type: ignore[arg-type]
    assert calls == 0

    p_entered = asyncio.Event()
    p_release = asyncio.Event()
    r_entered = asyncio.Event()
    r_release = asyncio.Event()

    async with Host(
        [
            zero_wf,
            _gated_workflow(p_entered, p_release, workflow_id="pause-r1"),
            _gated_workflow(r_entered, r_release, workflow_id="run-r1"),
            _ask_workflow(),
        ]
    ) as host:
        # 1. created state (zero-arg workflow): resume(None) must fail and NOT run.
        created_id = await host.create_invocation("counted-zero")
        with pytest.raises(InvocationControlError):
            await host.resume(created_id, None)  # type: ignore[arg-type]
        assert calls == 0
        created_info = await host.get_invocation(created_id)
        assert created_info.status == "created"
        assert created_info.has_active_drive is False

        # launch(id, responses=None) still runs the workflow as designed.
        await host.launch(created_id, responses=None)
        assert dict((await host.wait(created_id)).outputs) == {"exit": 42}
        assert calls == 1

        # 2. paused state: resume(None) fails, keeps paused without starting drive.
        paused_id = await host.create_invocation("pause-r1", input=2)
        await host.launch(paused_id)
        await asyncio.wait_for(p_entered.wait(), TEST_TIMEOUT)
        pause_task = asyncio.create_task(host.pause(paused_id))
        p_release.set()
        assert (await asyncio.wait_for(pause_task, TEST_TIMEOUT)).state.status == (
            "paused"
        )
        with pytest.raises(InvocationControlError):
            await host.resume(paused_id, None)  # type: ignore[arg-type]
        paused_info = await host.get_invocation(paused_id)
        assert paused_info.status == "paused"
        assert paused_info.has_active_drive is False

        # 3. suspended state: resume(None), empty {}, unknown ID all fail without
        # consuming suspension or starting a drive; valid response still works.
        susp_id = await host.create_invocation("ask", input=5)
        suspended = await host.run(susp_id)
        [sid] = suspended.state.suspensions
        for bad_payload in (None, {}, {"unknown": True}):
            with pytest.raises(InvocationControlError):
                await host.resume(susp_id, bad_payload)  # type: ignore[arg-type]
            info = await host.get_invocation(susp_id)
            assert info.status == "suspended"
            assert info.suspension_count == 1
            assert info.has_active_drive is False
        resumed = await host.resume(susp_id, {sid: True})
        assert dict(resumed.outputs) == {"exit": 105}

        # 4. active running drive: resume(None) fails without harming original drive.
        run_id = await host.create_invocation("run-r1", input=3)
        await host.launch(run_id)
        await asyncio.wait_for(r_entered.wait(), TEST_TIMEOUT)
        with pytest.raises(InvocationControlError):
            await host.resume(run_id, None)  # type: ignore[arg-type]
        assert (await host.get_invocation(run_id)).status == "running"
        assert (await host.get_invocation(run_id)).has_active_drive is True
        r_release.set()
        done_res = await asyncio.wait_for(host.wait(run_id), TEST_TIMEOUT)
        assert done_res.state.status == "completed"
        assert dict(done_res.outputs) == {"finish": 14}


async def test_r2_discarded_watches_are_garbage_collected_while_live_ones_survive() -> (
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
    await host.launch(gated_id)
    await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)
    release.set()
    rest = [obs async for obs in retained]
    assert rest[-1].state.status == "completed"
    assert dict(rest[-1].outputs) == {"finish": 15}

    # 4. In-flight blocked watch (even without external variable) is not lost and
    # wakes up cleanly when Host closes.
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


async def test_r3_explicit_watch_aclose_ends_consumer_without_cancelling_it() -> None:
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
        # Repeated aclose() is idempotent.
        await asyncio.wait_for(w1.aclose(), TEST_TIMEOUT)

        collected = await asyncio.wait_for(consumer_task, TEST_TIMEOUT)
        assert len(collected) == 1
        assert after_loop_ran is True
        with pytest.raises(StopAsyncIteration):
            await anext(w1)

        # 2. Sibling watch and external consumer cancellation remain independent, and
        # normal completion delivers terminal state exactly once.
        gated_id = await host.create_invocation("gated", input=6)
        sibling = host.watch(gated_id)
        ext_watch = host.watch(gated_id)
        ext_ready = asyncio.Event()

        async def _ext_consumer() -> None:
            await anext(ext_watch)
            ext_ready.set()
            await anext(ext_watch)

        ext_task = asyncio.create_task(_ext_consumer())
        await asyncio.wait_for(ext_ready.wait(), TEST_TIMEOUT)
        await asyncio.sleep(0)
        ext_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ext_task

        await host.launch(gated_id)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)
        release.set()
        sibling_statuses = [obs.state.status async for obs in sibling]
        assert sibling_statuses.count("completed") == 1
        assert sibling_statuses[-1] == "completed"
        with pytest.raises(StopAsyncIteration):
            await anext(sibling)

        # 3. Race between explicit aclose() and host.close() on a blocked watch.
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


async def test_r4_repeated_wait_keeps_bounded_traceback_and_same_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoagent.core.runtime.runtime as core_runtime

    class _FaultError(RuntimeError):
        pass

    async def _wait_once(host: Host, inv_id: str) -> tuple[BaseException, list[str]]:
        try:
            await host.wait(inv_id)
        except BaseException as exc:  # noqa: BLE001 - Inspect exact raised fault.
            frames = [frame.name for frame in traceback.extract_tb(exc.__traceback__)]
            return exc, frames
        raise AssertionError("Expected fault exception from wait()")

    # 1. Asynchronous post-admission fault: concurrent waiters + 100 repeated waits.
    entered = asyncio.Event()
    release = asyncio.Event()
    fault_box: list[_FaultError] = [_FaultError("async-fault")]
    injected_ref = weakref.ref(fault_box[0])
    real_settle = core_runtime._settle_slot

    def _faulty_settle(*args: Any, **kwargs: Any) -> Any:
        raise fault_box[0]

    host = Host([_gated_workflow(entered, release), _failing_workflow(), _linear()])
    await host.start()

    inv_id = await host.create_invocation("gated", input=1)
    await host.launch(inv_id)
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

    # 100 consecutive waits from the same call site keep bounded constant depth.
    repeated_depths = set()
    for _ in range(100):
        caught, frame_names = await _wait_once(host, inv_id)
        assert caught is fault_box[0]
        assert "_faulty_settle" in frame_names
        repeated_depths.add(len(frame_names))
    assert len(repeated_depths) == 1

    # Admission failure does not overwrite stored fault; get_result reads Core result.
    with pytest.raises(InvocationControlError):
        await host.run(inv_id)
    caught_after, frame_names_after = await _wait_once(host, inv_id)
    assert caught_after is fault_box[0]
    assert len(frame_names_after) in repeated_depths
    assert (await host.get_result(inv_id)).state.status == "failed"

    # Normal operator failure returns failed result without raising.
    normal_fail_id = await host.create_invocation("fail", input=1)
    assert (await host.run(normal_fail_id)).state.status == "failed"
    assert (await host.wait(normal_fail_id)).state.status == "failed"

    # 2. Synchronous post-admission fault (before first yield) shares identical rule.
    sync_fault = _FaultError("sync-fault")
    real_start_node = core_runtime._start_node

    def _faulty_start_node(*args: Any, **kwargs: Any) -> Any:
        raise sync_fault

    sync_id = await host.create_invocation("calc", input=1)
    monkeypatch.setattr(core_runtime, "_start_node", _faulty_start_node)
    try:
        await host.launch(sync_id)
    finally:
        monkeypatch.setattr(core_runtime, "_start_node", real_start_node)

    sync_depths = set()
    for _ in range(100):
        caught, frame_names = await _wait_once(host, sync_id)
        assert caught is sync_fault
        assert "_faulty_start_node" in frame_names
        sync_depths.add(len(frame_names))
    assert len(sync_depths) == 1

    # Close releases stored exception and traceback references.
    await host.close()
    fault_box.clear()
    concurrent_results.clear()
    concurrent_waiters.clear()
    del caught, caught_after
    gc.collect()
    assert injected_ref() is None


async def test_r5_running_approval_pausing_close_race_and_no_orphans() -> None:
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))

    try:
        # 1. Running approval during pausing must be rejected by Core (unlike respond).
        entered_p = asyncio.Event()
        release_p = asyncio.Event()
        resumed_p = asyncio.Event()
        async with Host(
            [
                _parallel_approval_workflow(
                    entered_p, release_p, approval_resumed=resumed_p, workflow_id="p-r5"
                )
            ]
        ) as host:
            inv_p = await host.create_invocation("p-r5", input=2)
            await host.launch(inv_p)
            await asyncio.wait_for(entered_p.wait(), TEST_TIMEOUT)
            async with aclosing(host.watch(inv_p)) as watcher:
                async for obs in watcher:
                    if obs.state.suspensions:
                        sid_p = next(iter(obs.state.suspensions))
                        break

            pause_task = asyncio.create_task(host.pause(inv_p))
            await asyncio.sleep(0)
            assert (await host.get_invocation(inv_p)).status == "pausing"

            with pytest.raises(InvocationControlError):
                await host.resume(inv_p, {sid_p: 1})
            with pytest.raises(InvocationControlError):
                await host.launch(inv_p, responses={sid_p: 1})
            assert not resumed_p.is_set()

            release_p.set()
            paused_res = await asyncio.wait_for(pause_task, TEST_TIMEOUT)
            assert paused_res.state.status == "paused"
            assert (await host.get_invocation(inv_p)).suspension_count == 1

            # Now resume from paused succeeds cleanly.
            done = await host.resume(inv_p, {sid_p: 8})
            assert done.state.status == "completed"
            assert dict(done.outputs) == {"long": 20, "approve": 10}

        # 2. Running approval control tasks + host.close() race: no orphans, no warnings.
        entered_c = asyncio.Event()
        release_c = asyncio.Event()
        resumed_c = asyncio.Event()
        host_c = Host(
            [
                _parallel_approval_workflow(
                    entered_c, release_c, approval_resumed=resumed_c, workflow_id="c-r5"
                )
            ]
        )
        await host_c.start()
        inv_c = await host_c.create_invocation("c-r5", input=3)
        await host_c.launch(inv_c)
        await asyncio.wait_for(entered_c.wait(), TEST_TIMEOUT)
        async with aclosing(host_c.watch(inv_c)) as watcher:
            async for obs in watcher:
                if obs.state.suspensions:
                    sid_c = next(iter(obs.state.suspensions))
                    break

        # Background launch with responses returns BEFORE blocked branch is released,
        # and the response is genuinely consumed.
        await asyncio.wait_for(host_c.launch(inv_c, responses={sid_c: 4}), TEST_TIMEOUT)
        assert (await host_c.get_invocation(inv_c)).suspension_count == 0
        await asyncio.wait_for(resumed_c.wait(), TEST_TIMEOUT)
        assert not release_c.is_set()

        # Duplicate submission fails immediately without disturbing active drive.
        with pytest.raises(InvocationControlError):
            await host_c.launch(inv_c, responses={sid_c: 9})

        # Close Host while running-resume control task and blocked branch are still live.
        await asyncio.wait_for(host_c.close(), TEST_TIMEOUT)
        assert host_c.closed

        # Verify no autoagent-host tasks remain pending on the event loop.
        stray = [
            t
            for t in asyncio.all_tasks()
            if not t.done() and t.get_name().startswith("autoagent-host:")
        ]
        assert stray == []

        # 3. Eager close on idle Host leaves no retained _close_task reference.
        idle_host = Host([_linear()])
        await idle_host.start()
        await idle_host.close()
        assert idle_host._close_task is None

        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []
    finally:
        loop.set_exception_handler(prev_handler)
