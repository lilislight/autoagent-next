"""Phase 4.1.2 acceptance tests: Invocation lifecycle persistence and unified queries."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import BaseModel

from autoagent.core import (
    ContextPatch,
    Edge,
    InvocationControlError,
    InvocationStatus,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeAPI,
    Suspension,
    Workflow,
)
from autoagent.host import (
    NOT_SAVED,
    UNSPECIFIED,
    CheckpointRecord,
    CheckpointSummary,
    CodecError,
    DefaultCodec,
    Host,
    HostStateError,
    InvalidCursorError,
    InvocationAlreadyExistsError,
    InvocationDetail,
    InvocationInfo,
    InvocationNotFoundError,
    InvocationRecord,
    InvocationSaveError,
    InvocationSummary,
    InvocationUpdate,
    MemoryStorage,
    Page,
    RuntimeEventRecord,
    Storage,
    StorageConflictError,
    StorageError,
    StorageOptions,
    UserEventRecord,
    WorkflowRecord,
    WorkflowSummary,
)

TEST_TIMEOUT = 5.0


class _PayloadModel(BaseModel):
    label: str
    tags: list[str]


@dataclass
class _StageOutput:
    step: str
    items: list[int]


class _OpaqueToken:
    """Arbitrary non-serializable object for degraded history & zero-codec native tests."""

    def __init__(self, name: str) -> None:
        self.name = name


class _CountingCodec:
    """Codec wrapper tracking encode / decode / json_view calls and supporting fault injection."""

    def __init__(self, *, forbid_all: bool = False) -> None:
        self._inner = DefaultCodec()
        self.forbid_all = forbid_all
        self.encode_calls: list[tuple[Any, bool]] = []
        self.decode_calls: list[tuple[Any, Any]] = []
        self.json_view_calls: list[Any] = []
        self.encode_error: Exception | None = None

    def encode(self, value: Any, *, strict: bool = False) -> Any:
        self.encode_calls.append((type(value).__name__, strict))
        if self.forbid_all:
            raise AssertionError("Codec.encode must not be called when storage=None")
        if self.encode_error is not None:
            raise self.encode_error
        return self._inner.encode(value, strict=strict)

    def decode(self, value: Any, as_type: type[Any] | None = None) -> Any:
        self.decode_calls.append((type(value).__name__, as_type))
        if self.forbid_all:
            raise AssertionError("Codec.decode must not be called")
        return self._inner.decode(value, as_type=as_type)

    def json_view(self, value: Any) -> Any:
        self.json_view_calls.append(type(value).__name__)
        if self.forbid_all:
            raise AssertionError("Codec.json_view must not be called when storage=None")
        return self._inner.json_view(value)


class _ControllableStorage:
    """Async Storage wrapper recording calls, updates, blocking hooks, and errors."""

    def __init__(self, inner: Storage | None = None) -> None:
        self.inner: Storage = MemoryStorage() if inner is None else inner
        self.calls: list[tuple[str, Any]] = []
        self.updates: list[tuple[str, InvocationUpdate]] = []
        self.before_create_invocation: Callable[[InvocationRecord], Any] | None = None
        self.after_create_invocation: Callable[[InvocationRecord], Any] | None = None
        self.before_update_invocation: Callable[[str, InvocationUpdate], Any] | None = (
            None
        )
        self.get_invocation_error: BaseException | None = None
        self.list_invocations_error: BaseException | None = None

    async def save_workflow(self, record: WorkflowRecord) -> None:
        self.calls.append(("save_workflow", (record.workflow_id, record.version)))
        await self.inner.save_workflow(record)

    async def get_workflow(
        self, workflow_id: str, version: str
    ) -> WorkflowRecord | None:
        self.calls.append(("get_workflow", (workflow_id, version)))
        return await self.inner.get_workflow(workflow_id, version)

    async def list_workflows(
        self,
        *,
        workflow_id: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[WorkflowSummary]:
        self.calls.append(("list_workflows", (workflow_id, limit, cursor)))
        return await self.inner.list_workflows(
            workflow_id=workflow_id, limit=limit, cursor=cursor
        )

    async def create_invocation(self, record: InvocationRecord) -> None:
        self.calls.append(("create_invocation", record.invocation_id))
        if self.before_create_invocation is not None:
            maybe = self.before_create_invocation(record)
            if inspect.isawaitable(maybe):
                await maybe
        await self.inner.create_invocation(record)
        if self.after_create_invocation is not None:
            maybe = self.after_create_invocation(record)
            if inspect.isawaitable(maybe):
                await maybe

    async def update_invocation(
        self, invocation_id: str, update: InvocationUpdate
    ) -> None:
        self.calls.append(("update_invocation", (invocation_id, update.status)))
        self.updates.append((invocation_id, update))
        if self.before_update_invocation is not None:
            maybe = self.before_update_invocation(invocation_id, update)
            if inspect.isawaitable(maybe):
                await maybe
        await self.inner.update_invocation(invocation_id, update)

    async def get_invocation(self, invocation_id: str) -> InvocationRecord | None:
        self.calls.append(("get_invocation", invocation_id))
        if self.get_invocation_error is not None:
            raise self.get_invocation_error
        return await self.inner.get_invocation(invocation_id)

    async def list_invocations(
        self,
        *,
        workflow_id: str | None = None,
        status: InvocationStatus | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[InvocationSummary]:
        self.calls.append(("list_invocations", (workflow_id, status, limit, cursor)))
        if self.list_invocations_error is not None:
            raise self.list_invocations_error
        return await self.inner.list_invocations(
            workflow_id=workflow_id, status=status, limit=limit, cursor=cursor
        )

    async def save_checkpoint(self, record: CheckpointRecord) -> None:
        await self.inner.save_checkpoint(record)

    async def get_checkpoint(self, checkpoint_id: str) -> CheckpointRecord | None:
        return await self.inner.get_checkpoint(checkpoint_id)

    async def list_checkpoints(
        self,
        invocation_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[CheckpointSummary]:
        return await self.inner.list_checkpoints(
            invocation_id, limit=limit, cursor=cursor
        )

    async def append_runtime_events(self, events: Sequence[RuntimeEventRecord]) -> None:
        await self.inner.append_runtime_events(events)

    async def list_runtime_events(
        self,
        invocation_id: str,
        *,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        limit: int = 100,
    ) -> list[RuntimeEventRecord]:
        return await self.inner.list_runtime_events(
            invocation_id,
            after_sequence=after_sequence,
            before_sequence=before_sequence,
            limit=limit,
        )

    async def append_user_events(self, events: Sequence[UserEventRecord]) -> None:
        await self.inner.append_user_events(events)

    async def list_user_events(
        self,
        invocation_id: str,
        *,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        limit: int = 100,
    ) -> list[UserEventRecord]:
        return await self.inner.list_user_events(
            invocation_id,
            after_sequence=after_sequence,
            before_sequence=before_sequence,
            limit=limit,
        )


def _calc_workflow(workflow_id: str = "calc", version: str = "1") -> Workflow:
    def _bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"history": [ctx.output]})

    return Workflow(
        id=workflow_id,
        version=version,
        nodes=(
            Node("start", Operator("double", lambda x: x * 2), output_binding=_bind),
            Node("finish", Operator("inc", lambda x: x + 1)),
        ),
        edges=(Edge("e1", "start", "finish"),),
    )


def _zero_workflow() -> Workflow:
    return Workflow(
        id="zero",
        version="1",
        nodes=(Node("only", Operator("const", lambda: 99)),),
        edges=(),
    )


def _any_echo_workflow(workflow_id: str = "echo") -> Workflow:
    def _bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"echoed": ctx.output})

    return Workflow(
        id=workflow_id,
        version="1",
        nodes=(Node("out", Operator("echo", lambda x: x), output_binding=_bind),),
        edges=(),
    )


def _two_stage_suspend_workflow() -> Workflow:
    def _ask1(val: Any) -> Suspension:
        return RuntimeAPI.current().suspend(
            request={"stage": 1, "val": val}, output=val
        )

    def _cont1(state: Any, resp: Any) -> tuple[Any, Any]:
        return (state, resp)

    def _ask2(prev: Any) -> Suspension:
        return RuntimeAPI.current().suspend(
            request={"stage": 2, "prev": prev}, output=prev
        )

    def _cont2(state: Any, resp: Any) -> dict[str, Any]:
        return {"first": state, "second": resp}

    def _bind1(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"after_stage1": ctx.output})

    return Workflow(
        id="two-stage",
        version="1",
        nodes=(
            Node(
                "s1",
                Operator("ask1", _ask1, continuations={"c1": _cont1}),
                output_binding=_bind1,
            ),
            Node("s2", Operator("ask2", _ask2, continuations={"c2": _cont2})),
        ),
        edges=(Edge("e12", "s1", "s2"),),
    )


def _dual_suspend_workflow() -> Workflow:
    def _ask_a(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"branch": "A", "x": x}, output=x)

    def _cont_a(x: int, r: int) -> int:
        return x + r

    def _ask_b(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"branch": "B", "x": x}, output=x)

    def _cont_b(x: int, r: int) -> int:
        return x * r

    return Workflow(
        id="dual-ask",
        version="1",
        nodes=(
            Node("entry", Operator("id", lambda x: x)),
            Node("a", Operator("ask_a", _ask_a, continuations={"ca": _cont_a})),
            Node("b", Operator("ask_b", _ask_b, continuations={"cb": _cont_b})),
        ),
        edges=(Edge("ea", "entry", "a"), Edge("eb", "entry", "b")),
    )


# ---------------------------------------------------------------------------
# Step A — Creation, StorageOptions, 4-state mapping, concurrency & rollback
# ---------------------------------------------------------------------------


async def test_step_a_no_storage_ignores_options_and_never_calls_codec() -> None:
    codec = _CountingCodec(forbid_all=True)
    dep = _OpaqueToken("dep")
    native_in = _OpaqueToken("in")
    native_ctx = _OpaqueToken("ctx")

    def _op(x: Any) -> Any:
        assert RuntimeAPI.current().bindings["dep"] is dep
        return x

    wf = Workflow("native", (Node("n", Operator("op", _op)),), ())
    async with Host([wf], bindings={"dep": dep}, storage=None, codec=codec) as host:
        inv_id = await host.create_invocation(
            "native",
            input=native_in,
            context={"c": native_ctx},
            storage_options=StorageOptions(save_context=True),
        )
        res = await host.run(inv_id)
        assert res.outputs["n"] is native_in
        assert res.context == {"c": native_ctx}

        detail = await host.get_invocation(inv_id, include_data=True)
        assert isinstance(detail, InvocationDetail)
        assert isinstance(detail, InvocationInfo)
        assert detail.resident is True
        assert detail.data is None
        assert detail.last_save_error is None

        page = await host.list_invocations()
        assert [item.invocation_id for item in page.items] == [inv_id]
        assert (await host.list_invocations(resident=False)) == Page(
            items=[], next_cursor=None
        )

    assert codec.encode_calls == []
    assert codec.decode_calls == []
    assert codec.json_view_calls == []


async def test_step_a_creation_options_four_states_single_input_encode_and_conflicts() -> (
    None
):
    mem = MemoryStorage()
    ctrl = _ControllableStorage(mem)
    codec = _CountingCodec()
    dep = _OpaqueToken("binding-never-persisted")

    multi_entry_wf = Workflow(
        id="multi",
        version="2.1",
        nodes=(
            Node("e_val", Operator("echo", lambda x: _StageOutput("done", [1, 2]))),
            Node("e_zero", Operator("z", lambda: None)),
        ),
        edges=(),
    )

    async with Host(
        [_calc_workflow(), _zero_workflow(), _any_echo_workflow(), multi_entry_wf],
        bindings={"secret": dep},
        storage=ctrl,
        codec=codec,
    ) as host:
        with pytest.raises(TypeError):
            await host.create_invocation(
                "calc",
                input=3,
                storage_options="bad",  # type: ignore[arg-type]
            )

        # 1. Quickstart + custom StorageOptions(save_context=True) + single input encode.
        ctrl.calls.clear()
        codec.encode_calls.clear()
        mutable_payload = _PayloadModel(label="init", tags=["t1"])
        key = await host.create_invocation(
            "echo",
            invocation_id="inv-actual",
            input=mutable_payload,
            storage_options=StorageOptions(save_context=True),
        )
        # No pre-read before create_invocation; input encoded exactly once!
        assert ctrl.calls == [("create_invocation", "inv-actual")]
        assert codec.encode_calls.count(("_PayloadModel", False)) == 1

        # Mutate caller's input object BEFORE execution: persisted input must stay "init"!
        mutable_payload.tags.append("mutated-after-create")

        created_rec = await mem.get_invocation(key)
        assert created_rec is not None
        assert created_rec.status == "created"
        assert created_rec.created_at == created_rec.updated_at
        assert created_rec.storage_options == StorageOptions(save_context=True)

        await host.submit(key)
        result = await host.wait(key)
        assert result.state.status == "completed"
        # Input was NEVER re-encoded during boundary update!
        # (Boundary encoded outputs dict + context dict -> 2 _PayloadModel encodes, +1 at create = 3)
        assert ctrl.updates[-1][1].input is UNSPECIFIED

        detail = await host.get_invocation(key, include_data=True)
        assert detail.data is not None
        assert detail.created_at == created_rec.created_at
        assert detail.data.input == {"label": "init", "tags": ["t1"]}
        assert detail.data.input_state == "value"
        assert detail.data.outputs_state == "value"
        assert detail.data.context_state == "value"
        # Never calls Codec.decode during get_invocation / list_invocations!
        assert codec.decode_calls == []
        # Full JSON compatibility of InvocationDataView (no internal sentinels leaked!).
        serialized = json.dumps(dataclasses.asdict(detail.data), allow_nan=False)
        assert "NOT_SAVED" not in serialized and "UNSET" not in serialized

        # 2. Remaining 3 of the 4 states: UNSET, explicit None ("null"), and NOT_SAVED.
        id_unset = await host.create_invocation(
            "multi",
            invocation_id="inv-unset",
            entry="e_zero",
            # Default StorageOptions: save_context=False -> context_state == "not_saved"
        )
        d_unset = await host.get_invocation(id_unset, include_data=True)
        assert d_unset.data is not None
        assert d_unset.data.entry == "e_zero"
        assert d_unset.workflow_version == "2.1"
        assert (d_unset.data.input, d_unset.data.input_state) == (None, "unset")
        assert (d_unset.data.context, d_unset.data.context_state) == (
            None,
            "not_saved",
        )
        await host.run(id_unset)
        d_unset_done = await host.get_invocation(id_unset, include_data=True)
        assert d_unset_done.data is not None
        assert d_unset_done.data.outputs == {"e_zero": None}
        assert d_unset_done.data.outputs_state == "value"

        id_null = await host.create_invocation(
            "echo",
            invocation_id="inv-null",
            input=None,
            storage_options=StorageOptions(
                save_input=True,
                save_outputs=False,
                save_context=False,
                save_runtime_events=False,
                save_user_events=False,
            ),
        )
        await host.run(id_null)
        raw_null = await mem.get_invocation(id_null)
        assert raw_null is not None
        assert raw_null.input is None
        assert raw_null.outputs is NOT_SAVED
        assert raw_null.context is NOT_SAVED
        assert raw_null.storage_options.save_runtime_events is False
        assert raw_null.storage_options.save_user_events is False
        d_null = await host.get_invocation(id_null, include_data=True)
        assert d_null.data is not None
        assert (d_null.data.input, d_null.data.input_state) == (None, "null")
        assert (d_null.data.outputs, d_null.data.outputs_state) == (None, "not_saved")
        assert (d_null.data.context, d_null.data.context_state) == (None, "not_saved")
        json.dumps(dataclasses.asdict(d_null.data), allow_nan=False)

        id_not_saved_in = await host.create_invocation(
            "echo",
            invocation_id="inv-nosave-in",
            input={"secret": 123},
            storage_options=StorageOptions(save_input=False),
        )
        d_nosave = await host.get_invocation(id_not_saved_in, include_data=True)
        assert d_nosave.data is not None
        assert (d_nosave.data.input, d_nosave.data.input_state) == (None, "not_saved")


async def test_step_a_concurrent_same_id_failure_release_close_race_and_history_conflict() -> (
    None
):
    mem = MemoryStorage()
    ctrl = _ControllableStorage(mem)
    create_entered = asyncio.Event()
    create_release = asyncio.Event()
    fail_once = False

    async def _before_create(record: InvocationRecord) -> None:
        if fail_once and record.invocation_id == "inv-retry":
            raise StorageError("transient create error")
        if record.invocation_id == "inv-gated":
            create_entered.set()
            await create_release.wait()

    ctrl.before_create_invocation = _before_create

    async with Host([_calc_workflow()], storage=ctrl) as host:
        # 1. While create_invocation is awaiting storage, ID is reserved & uncontrollable.
        t_create = asyncio.create_task(
            host.create_invocation("calc", invocation_id="inv-gated", input=4)
        )
        await asyncio.wait_for(create_entered.wait(), TEST_TIMEOUT)

        with pytest.raises(InvocationAlreadyExistsError):
            await host.create_invocation("calc", invocation_id="inv-gated", input=5)
        with pytest.raises(InvocationNotFoundError):
            await host.run("inv-gated")
        with pytest.raises(InvocationNotFoundError):
            await host.submit("inv-gated")
        with pytest.raises(InvocationNotFoundError):
            await host.cancel("inv-gated")

        create_release.set()
        assert await asyncio.wait_for(t_create, TEST_TIMEOUT) == "inv-gated"
        assert dict((await host.run("inv-gated")).outputs) == {"finish": 9}

        # 2. Failed create_invocation releases reservation so retry succeeds cleanly.
        fail_once = True
        with pytest.raises(StorageError, match="transient create error"):
            await host.create_invocation("calc", invocation_id="inv-retry", input=2)
        with pytest.raises(InvocationNotFoundError):
            await host.get_invocation("inv-retry")

        fail_once = False
        assert (
            await host.create_invocation("calc", invocation_id="inv-retry", input=2)
            == "inv-retry"
        )

    # 3. Historical duplicate key in a new Host raises StorageConflictError without overwriting.
    async with Host([_calc_workflow()], storage=mem) as host_b:
        with pytest.raises(StorageConflictError):
            await host_b.create_invocation("calc", invocation_id="inv-gated", input=999)
        with pytest.raises(InvocationNotFoundError):
            await host_b.run("inv-gated")
        preserved = await mem.get_invocation("inv-gated")
        assert preserved is not None and preserved.status == "completed"
        assert preserved.outputs == {"finish": 9}

    # 4. Close during create_invocation after backend commit forbids late resident publication,
    #    leaves committed record in Storage, and prevents overwrite.
    late_ctrl = _ControllableStorage(mem)
    after_entered = asyncio.Event()
    after_release = asyncio.Event()

    async def _after_commit(record: InvocationRecord) -> None:
        if record.invocation_id == "inv-committed-before-close":
            after_entered.set()
            await after_release.wait()

    late_ctrl.after_create_invocation = _after_commit
    host_c = Host([_calc_workflow()], storage=late_ctrl)
    await host_c.start()
    late_task = asyncio.create_task(
        host_c.create_invocation(
            "calc", invocation_id="inv-committed-before-close", input=7
        )
    )
    await asyncio.wait_for(after_entered.wait(), TEST_TIMEOUT)
    await host_c.close()
    after_release.set()

    with pytest.raises(HostStateError):
        await asyncio.wait_for(late_task, TEST_TIMEOUT)
    assert host_c._invocations == {}
    committed = await mem.get_invocation("inv-committed-before-close")
    assert committed is not None and committed.input == 7


# ---------------------------------------------------------------------------
# Step B — Boundary saves, deduplication, respond, ordering, & save errors
# ---------------------------------------------------------------------------


async def test_step_b_background_submit_without_wait_and_snapshot_mutation_isolation() -> (
    None
):
    ctrl = _ControllableStorage()
    done_in_storage = asyncio.Event()
    save_gate_entered = asyncio.Event()
    save_gate_release = asyncio.Event()
    shared_list = [1, 2]

    async def _before_update(inv_id: str, _upd: InvocationUpdate) -> None:
        if inv_id == "bg-fire":
            done_in_storage.set()
        elif inv_id == "snap-iso":
            save_gate_entered.set()
            await save_gate_release.wait()

    ctrl.before_update_invocation = _before_update

    async with Host([_any_echo_workflow()], storage=ctrl) as host:
        # 1. Fire-and-forget submit WITHOUT any wait() still persists completed boundary.
        inv_bg = await host.create_invocation(
            "echo", invocation_id="bg-fire", input={"k": "v"}
        )
        # Duplicate submit reuses unfinished task and adds zero writes.
        await host.submit(inv_bg)
        await host.submit(inv_bg)
        await asyncio.wait_for(done_in_storage.wait(), TEST_TIMEOUT)
        # Allow update_invocation to finish in inner MemoryStorage.
        await asyncio.sleep(0)

        saved_bg = await ctrl.inner.get_invocation(inv_bg)
        assert saved_bg is not None
        assert saved_bg.status == "completed"
        assert saved_bg.outputs == {"out": {"k": "v"}}
        assert len([u for uid, u in ctrl.updates if uid == "bg-fire"]) == 1

        # 2. Synchronous encoding before yielding isolates snapshot from concurrent mutation.
        inv_mut = await host.create_invocation(
            "echo",
            invocation_id="snap-mut",
            input=shared_list,
            storage_options=StorageOptions(save_context=True),
        )

        async def _gate_mut(inv_id: str, _upd: InvocationUpdate) -> None:
            if inv_id == "snap-mut":
                save_gate_entered.set()
                await save_gate_release.wait()

        ctrl.before_update_invocation = _gate_mut
        mut_task = asyncio.create_task(host.run(inv_mut))
        await asyncio.wait_for(save_gate_entered.wait(), TEST_TIMEOUT)
        # While Storage write is still blocked in flight, mutate shared_list in place!
        shared_list.append(999)
        save_gate_release.set()
        await asyncio.wait_for(mut_task, TEST_TIMEOUT)

        detail_mut = await host.get_invocation(inv_mut, include_data=True)
        assert detail_mut.data is not None
        assert detail_mut.data.outputs == {"out": [1, 2]}
        assert detail_mut.data.context == {"echoed": [1, 2]}


async def test_step_b_shared_boundary_dedup_consecutive_suspends_and_respond_rules() -> (
    None
):
    op_entered = asyncio.Event()
    op_release = asyncio.Event()

    async def _slow_step(x: int) -> int:
        op_entered.set()
        await op_release.wait()
        return x + 10

    gated_wf = Workflow(
        id="gated",
        version="1",
        nodes=(
            Node("n1", Operator("slow", _slow_step)),
            Node("n2", Operator("inc", lambda x: x + 1)),
        ),
        edges=(Edge("e12", "n1", "n2"),),
    )

    branch_entered = asyncio.Event()
    branch_release = asyncio.Event()

    async def _long_branch(x: int) -> int:
        branch_entered.set()
        await branch_release.wait()
        return x * 10

    def _ask_branch(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request="approve", output=x)

    parallel_wf = Workflow(
        id="parallel",
        version="1",
        nodes=(
            Node("root", Operator("id", lambda x: x)),
            Node("long", Operator("long", _long_branch)),
            Node(
                "ask",
                Operator("ask", _ask_branch, continuations={"ok": lambda s, r: s + r}),
            ),
        ),
        edges=(Edge("el", "root", "long"), Edge("ea", "root", "ask")),
    )

    ctrl = _ControllableStorage()
    codec = _CountingCodec()
    save_entered = asyncio.Event()
    save_release = asyncio.Event()

    async def _gate_paused(inv_id: str, upd: InvocationUpdate) -> None:
        if inv_id == "join-pause" and upd.status == "paused":
            save_entered.set()
            await save_release.wait()

    ctrl.before_update_invocation = _gate_paused

    async with Host(
        [
            gated_wf,
            parallel_wf,
            _two_stage_suspend_workflow(),
            _dual_suspend_workflow(),
        ],
        storage=ctrl,
        codec=codec,
    ) as host:
        # 1. Foreground run + joining pause share ONE encode and ONE update_invocation,
        #    and neither returns until that shared save completes!
        inv_p = await host.create_invocation(
            "gated", invocation_id="join-pause", input=5
        )
        codec.encode_calls.clear()
        run_t = asyncio.create_task(host.run(inv_p))
        await asyncio.wait_for(op_entered.wait(), TEST_TIMEOUT)

        pause_t = asyncio.create_task(host.pause(inv_p))
        await asyncio.sleep(0)
        # Intermediate "pausing" status is NEVER persisted!
        assert [u for uid, u in ctrl.updates if uid == "join-pause"] == []

        op_release.set()
        await asyncio.wait_for(save_entered.wait(), TEST_TIMEOUT)
        # Both run_t and pause_t are waiting on the shared boundary save!
        assert not run_t.done() and not pause_t.done()
        save_release.set()
        r_run, r_pause = await asyncio.wait_for(
            asyncio.gather(run_t, pause_t), TEST_TIMEOUT
        )
        assert r_run.state.status == "paused" and r_pause.state.status == "paused"
        p_updates = [u for uid, u in ctrl.updates if uid == "join-pause"]
        assert len(p_updates) == 1
        assert p_updates[0].status == "paused"
        # Only 1 outputs dict encoded for this boundary!
        assert len(codec.encode_calls) == 1

        # Idle cancel from paused writes "cancelled" once.
        c_res = await host.cancel(inv_p)
        assert c_res.state.status == "cancelled"
        assert [u.status for uid, u in ctrl.updates if uid == "join-pause"] == [
            "paused",
            "cancelled",
        ]

        # 2. Parallel running + respond (no write while running!) & parallel running + resume joiner.
        inv_par1 = await host.create_invocation(
            "parallel", invocation_id="par-respond", input=3
        )
        await host.submit(inv_par1)
        await asyncio.wait_for(branch_entered.wait(), TEST_TIMEOUT)
        # Wait until suspension appears while overall status is "running".
        while not (await host.get_result(inv_par1)).state.suspensions:
            await asyncio.sleep(0.002)
        susp1 = next(iter((await host.get_result(inv_par1)).state.suspensions))
        assert (await host.get_invocation(inv_par1)).status == "running"

        await host.respond(inv_par1, {susp1: 7})
        # Respond under "running" writes ZERO updates!
        assert [u for uid, u in ctrl.updates if uid == "par-respond"] == []
        branch_release.set()
        par1_done = await host.wait(inv_par1)
        assert dict(par1_done.outputs) == {"long": 30, "ask": 10}
        # Additional idle wait() does NOT re-write!
        await host.wait(inv_par1)
        assert [u.status for uid, u in ctrl.updates if uid == "par-respond"] == [
            "completed"
        ]

        # Parallel foreground run + joining resume shares single completed boundary save!
        branch_entered.clear()
        branch_release.clear()
        inv_par2 = await host.create_invocation(
            "parallel", invocation_id="par-resume", input=4
        )
        fg_par = asyncio.create_task(host.run(inv_par2))
        await asyncio.wait_for(branch_entered.wait(), TEST_TIMEOUT)
        while not (await host.get_result(inv_par2)).state.suspensions:
            await asyncio.sleep(0.002)
        susp2 = next(iter((await host.get_result(inv_par2)).state.suspensions))
        res_join = asyncio.create_task(host.resume(inv_par2, {susp2: 6}))
        await asyncio.sleep(0)
        branch_release.set()
        out_fg, out_join = await asyncio.wait_for(
            asyncio.gather(fg_par, res_join), TEST_TIMEOUT
        )
        assert dict(out_fg.outputs) == {"long": 40, "ask": 10}
        assert out_join is out_fg
        assert [u.status for uid, u in ctrl.updates if uid == "par-resume"] == [
            "completed"
        ]

        # 3. Consecutive "suspended" boundaries are NEVER skipped by status string!
        inv_two = await host.create_invocation(
            "two-stage", invocation_id="two-susp", input=10
        )
        s_res1 = await host.run(inv_two)
        assert s_res1.state.status == "suspended"
        sid1 = next(iter(s_res1.state.suspensions))
        s_res2 = await host.resume(inv_two, {sid1: "r1"})
        assert s_res2.state.status == "suspended"
        sid2 = next(iter(s_res2.state.suspensions))
        d_stage2 = await host.get_invocation(inv_two, include_data=True)
        assert d_stage2.data is not None
        assert d_stage2.data.suspensions[0].request == {
            "stage": 2,
            "prev": [10, "r1"],
        }
        final_two = await host.resume(inv_two, {sid2: "r2"})
        assert final_two.state.status == "completed"
        assert [u.status for uid, u in ctrl.updates if uid == "two-susp"] == [
            "suspended",
            "suspended",
            "completed",
        ]

        # 4. Dual suspension: partial respond, idle pause, remaining respond under paused.
        inv_dual = await host.create_invocation(
            "dual-ask", invocation_id="dual-resp", input=5
        )
        dual_res = await host.run(inv_dual)
        assert len(dual_res.state.suspensions) == 2
        sa, sb = tuple(dual_res.state.suspensions)

        # Partial respond under suspended: updates ONLY updated_at & suspensions (length 1).
        await host.respond(inv_dual, {sa: 3})
        upd_partial = [u for uid, u in ctrl.updates if uid == "dual-resp"][-1]
        assert upd_partial.status is UNSPECIFIED
        assert upd_partial.input is UNSPECIFIED
        assert upd_partial.outputs is UNSPECIFIED
        assert upd_partial.context is UNSPECIFIED
        assert upd_partial.errors is UNSPECIFIED
        assert isinstance(upd_partial.suspensions, tuple)
        assert len(upd_partial.suspensions) == 1
        assert upd_partial.suspensions[0].id == sb

        # Direct pause from suspended -> paused boundary saved.
        paused_dual = await host.pause(inv_dual)
        assert paused_dual.state.status == "paused"

        # Remaining respond under paused: explicitly writes empty suspensions=() and keeps "paused"!
        await host.respond(inv_dual, {sb: 4})
        upd_empty = [u for uid, u in ctrl.updates if uid == "dual-resp"][-1]
        assert upd_empty.status is UNSPECIFIED
        assert upd_empty.suspensions == ()
        stored_dual = await ctrl.inner.get_invocation(inv_dual)
        assert stored_dual is not None
        assert stored_dual.status == "paused"
        assert stored_dual.suspensions == ()

        # Illegal operations rejected by Core trigger ZERO writes!
        count_before_illegal = len(ctrl.updates)
        with pytest.raises(InvocationControlError):
            await host.respond(inv_dual, {"unknown": 1})
        with pytest.raises(InvocationControlError):
            await host.pause(inv_dual)
        with pytest.raises(InvocationControlError):
            await host.run(inv_two)
        assert len(ctrl.updates) == count_before_illegal


async def test_step_b_exceptions_waiter_cancel_per_id_order_parallel_ids_and_close() -> (
    None
):
    op_entered = asyncio.Event()
    op_release = asyncio.Event()

    async def _blocking_op(x: int) -> int:
        op_entered.set()
        await op_release.wait()
        return x

    def _boom_op(_x: int) -> int:
        raise ValueError("business failure")

    block_wf = Workflow("block", (Node("n", Operator("b", _blocking_op)),), ())
    fail_wf = Workflow("fail", (Node("n", Operator("f", _boom_op)),), ())

    ctrl = _ControllableStorage()
    gate_a_entered = asyncio.Event()
    gate_a_release = asyncio.Event()
    active_saves = 0
    max_concurrent_for_ordered = 0
    ordered_active = 0

    async def _hook(inv_id: str, _upd: InvocationUpdate) -> None:
        nonlocal active_saves, max_concurrent_for_ordered, ordered_active
        active_saves += 1
        try:
            if inv_id == "order-id":
                ordered_active += 1
                max_concurrent_for_ordered = max(
                    max_concurrent_for_ordered, ordered_active
                )
                try:
                    if not gate_a_release.is_set():
                        gate_a_entered.set()
                        await gate_a_release.wait()
                    else:
                        await asyncio.sleep(0.005)
                finally:
                    ordered_active -= 1
        finally:
            active_saves -= 1

    ctrl.before_update_invocation = _hook

    async with Host(
        [block_wf, fail_wf, _dual_suspend_workflow(), _calc_workflow()],
        storage=ctrl,
    ) as host:
        # 1. Business node failure saves status="failed" with ErrorInfo.
        inv_fail = await host.create_invocation(
            "fail", invocation_id="inv-fail", input=1
        )
        res_fail = await host.run(inv_fail)
        assert res_fail.state.status == "failed"
        d_fail = await host.get_invocation(inv_fail, include_data=True)
        assert d_fail.error_count == 1
        assert d_fail.data is not None and len(d_fail.data.errors) == 1
        assert d_fail.data.errors[0].type == "ValueError"

        # 2. Cancelling foreground run task saves "cancelled" and re-raises CancelledError!
        inv_fgc = await host.create_invocation(
            "block", invocation_id="inv-fgc", input=1
        )
        fg_task = asyncio.create_task(host.run(inv_fgc))
        await asyncio.wait_for(op_entered.wait(), TEST_TIMEOUT)
        fg_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(fg_task, TEST_TIMEOUT)
        rec_fgc = await ctrl.inner.get_invocation(inv_fgc)
        assert rec_fgc is not None and rec_fgc.status == "cancelled"

        # 3. Waiter cancellation does NOT cancel background drive or its save;
        #    Per-ID writes (suspended -> respond -> cancel) execute strictly in order;
        #    Different IDs save in parallel while order-id is blocked!
        inv_ord = await host.create_invocation(
            "dual-ask", invocation_id="order-id", input=2
        )
        await host.submit(inv_ord)
        waiter_to_cancel = asyncio.create_task(host.wait(inv_ord))
        await asyncio.wait_for(gate_a_entered.wait(), TEST_TIMEOUT)

        # Cancel waiter while save #1 ("suspended") is blocked in Storage!
        waiter_to_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter_to_cancel

        # Different invocation ID runs and saves in parallel while order-id is still blocked!
        inv_other = await host.create_invocation(
            "calc", invocation_id="parallel-other", input=8
        )
        res_other = await asyncio.wait_for(host.run(inv_other), TEST_TIMEOUT)
        assert dict(res_other.outputs) == {"finish": 17}
        rec_other = await ctrl.inner.get_invocation(inv_other)
        assert rec_other is not None and rec_other.status == "completed"

        # Queue respond (save #2) and cancel (save #3) on order-id while save #1 is still blocked!
        live_ord = await host.get_result(inv_ord)
        s_first = next(iter(live_ord.state.suspensions))
        t_resp = asyncio.create_task(host.respond(inv_ord, {s_first: 10}))
        await asyncio.sleep(0)
        t_canc = asyncio.create_task(host.cancel(inv_ord))
        await asyncio.sleep(0)

        gate_a_release.set()
        await asyncio.wait_for(asyncio.gather(t_resp, t_canc), TEST_TIMEOUT)

        assert max_concurrent_for_ordered == 1
        ord_updates = [u for uid, u in ctrl.updates if uid == "order-id"]
        assert len(ord_updates) == 3
        assert ord_updates[0].status == "suspended"
        assert ord_updates[1].status is UNSPECIFIED
        assert isinstance(ord_updates[1].suspensions, tuple)
        assert len(ord_updates[1].suspensions) == 1
        assert ord_updates[2].status == "cancelled"
        final_ord = await ctrl.inner.get_invocation(inv_ord)
        assert final_ord is not None and final_ord.status == "cancelled"

    # 4. Host.close() persists cancellation of active foreground & background drives,
    #    while leaving inactive suspended/created invocations uncancelled.
    mem_close = MemoryStorage()
    e_fg, r_fg = asyncio.Event(), asyncio.Event()
    e_bg, r_bg = asyncio.Event(), asyncio.Event()

    async def _op_fg(x: int) -> int:
        e_fg.set()
        await r_fg.wait()
        return x

    async def _op_bg(x: int) -> int:
        e_bg.set()
        await r_bg.wait()
        return x

    host_cl = Host(
        [
            Workflow("w-fg", (Node("n", Operator("fg", _op_fg)),), ()),
            Workflow("w-bg", (Node("n", Operator("bg", _op_bg)),), ()),
            _dual_suspend_workflow(),
        ],
        storage=mem_close,
    )
    await host_cl.start()
    id_idle = await host_cl.create_invocation(
        "dual-ask", invocation_id="idle-susp", input=1
    )
    await host_cl.run(id_idle)
    id_fg_cl = await host_cl.create_invocation(
        "w-fg", invocation_id="active-fg", input=1
    )
    id_bg_cl = await host_cl.create_invocation(
        "w-bg", invocation_id="active-bg", input=1
    )
    fg_cl_task = asyncio.create_task(host_cl.run(id_fg_cl))
    await host_cl.submit(id_bg_cl)
    await asyncio.wait_for(asyncio.gather(e_fg.wait(), e_bg.wait()), TEST_TIMEOUT)

    await host_cl.close()
    # Core cancel settles the foreground drive with a native cancelled boundary result.
    fg_cl_result = await asyncio.wait_for(fg_cl_task, TEST_TIMEOUT)
    assert fg_cl_result.state.status == "cancelled"

    assert (await mem_close.get_invocation("active-fg")).status == "cancelled"  # type: ignore[union-attr]
    assert (await mem_close.get_invocation("active-bg")).status == "cancelled"  # type: ignore[union-attr]
    assert (await mem_close.get_invocation("idle-susp")).status == "suspended"  # type: ignore[union-attr]


async def test_step_b_save_error_isolation_logging_partial_preservation_and_clear(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctrl = _ControllableStorage()
    codec = _CountingCodec()
    fail_storage = False

    def _maybe_fail(_inv_id: str, _upd: InvocationUpdate) -> None:
        if fail_storage:
            raise StorageError("backend write timeout")

    ctrl.before_update_invocation = _maybe_fail

    caplog.set_level(logging.WARNING, logger="autoagent.host.host")
    async with Host([_dual_suspend_workflow()], storage=ctrl, codec=codec) as host:
        inv_id = await host.create_invocation(
            "dual-ask", invocation_id="err-inv", input=3
        )

        # 1. Storage write failure at "suspended" boundary does NOT mask business result!
        fail_storage = True
        res_susp = await host.run(inv_id)
        assert res_susp.state.status == "suspended"
        s1, s2 = tuple(res_susp.state.suspensions)

        detail1 = await host.get_invocation(inv_id, include_data=True)
        assert detail1.status == "suspended"
        assert detail1.data is not None and detail1.data.status == "created"
        err1 = detail1.last_save_error
        assert isinstance(err1, InvocationSaveError)
        assert err1.operation == "boundary"
        assert err1.error_type == "StorageError"
        assert (
            err1.message
            == "Failed to persist boundary update to storage (StorageError)."
        )
        assert not hasattr(err1, "traceback")
        assert any(
            getattr(rec, "invocation_id", None) == "err-inv"
            and getattr(rec, "save_operation", None) == "boundary"
            for rec in caplog.records
        )

        # 2. Partial respond while boundary is unpersisted skips Storage write so
        #    history stays consistent ("created") and preserves prior boundary error!
        fail_storage = False
        await host.respond(inv_id, {s1: 10})
        detail2 = await host.get_invocation(inv_id, include_data=True)
        assert detail2.suspension_count == 1
        assert detail2.last_save_error == err1
        assert detail2.data is not None and detail2.data.status == "created"
        assert detail2.data.suspensions == ()

        # Accept the second response on inv_id so step 4 can drive inv_id to completion.
        await host.respond(inv_id, {s2: 20})
        assert (await host.get_invocation(inv_id)).last_save_error == err1

        # 3. Storage error during respond (on a persisted boundary) is recorded
        #    without losing the accepted response.
        inv_resp_err = await host.create_invocation(
            "dual-ask", invocation_id="resp-err", input=4
        )
        res_resp_err = await host.run(inv_resp_err)
        r1, _r2 = tuple(res_resp_err.state.suspensions)
        fail_storage = True
        await host.respond(inv_resp_err, {r1: 20})
        fail_storage = False
        detail3 = await host.get_invocation(inv_resp_err)
        assert detail3.suspension_count == 1
        assert detail3.last_save_error is not None
        assert detail3.last_save_error.operation == "respond"
        assert detail3.last_save_error.error_type == "StorageError"

        # Codec error during respond (remaining suspension must be encoded) is also isolated.
        inv_codec = await host.create_invocation(
            "dual-ask", invocation_id="codec-err", input=2
        )
        res_codec = await host.run(inv_codec)
        c1, _c2 = tuple(res_codec.state.suspensions)
        codec.encode_error = CodecError("custom codec boom")
        await host.respond(inv_codec, {c1: 1})
        codec.encode_error = None
        d_codec = await host.get_invocation(inv_codec)
        assert d_codec.suspension_count == 1
        assert d_codec.last_save_error is not None
        assert d_codec.last_save_error.operation == "respond"
        assert d_codec.last_save_error.error_type == "CodecError"
        assert (
            d_codec.last_save_error.message
            == "Failed to encode respond update (CodecError)."
        )

        # 4. Subsequent full boundary ("completed") save succeeds -> clears last_save_error!
        res_done = await host.run(inv_id)
        assert res_done.state.status == "completed"
        assert dict(res_done.outputs) == {"a": 13, "b": 60}
        detail4 = await host.get_invocation(inv_id, include_data=True)
        assert detail4.last_save_error is None
        assert detail4.data is not None and detail4.data.status == "completed"

        # 5. If an invocation closes while still holding a resident save error,
        #    history in a new Host does NOT retain resident-only last_save_error.
        inv_unrecovered = await host.create_invocation(
            "dual-ask", invocation_id="err-resident-only", input=1
        )
        fail_storage = True
        await host.run(inv_unrecovered)
        assert (await host.get_invocation(inv_unrecovered)).last_save_error is not None
        fail_storage = False

    async with Host(storage=ctrl.inner) as host_after:
        hist_detail = await host_after.get_invocation("err-resident-only")
        assert hist_detail.resident is False
        assert hist_detail.last_save_error is None


# ---------------------------------------------------------------------------
# Step C — Unified list_invocations & get_invocation across Hosts
# ---------------------------------------------------------------------------


async def test_step_c_shadowing_tie_order_pagination_isolation_and_history_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoagent.host.host as host_mod

    mem = MemoryStorage()
    # Host A creates historical invocations, including tie timestamps & degraded payload.
    fixed_ts = 1_700_000_000_000_000
    ts_values = iter([fixed_ts, fixed_ts, fixed_ts, fixed_ts + 10, fixed_ts + 20])
    real_now = host_mod._now_us
    monkeypatch.setattr(host_mod, "_now_us", lambda: next(ts_values, real_now()))

    async with Host(
        [_calc_workflow(), _any_echo_workflow(), _dual_suspend_workflow()],
        storage=mem,
    ) as host_a:
        await host_a.create_invocation("calc", invocation_id="tie-a", input=1)
        await host_a.create_invocation("calc", invocation_id="tie-c", input=2)
        await host_a.create_invocation("calc", invocation_id="tie-b", input=3)
        await host_a.run("tie-a")
        await host_a.run("tie-b")
        # tie-c stays "created"

        id_deg = await host_a.create_invocation(
            "echo",
            invocation_id="hist-degraded",
            input={
                "model": _PayloadModel(label="hi", tags=["x"]),
                "tok": _OpaqueToken("t"),
            },
            storage_options=StorageOptions(save_context=True),
        )
        await host_a.run(id_deg)

        id_susp = await host_a.create_invocation(
            "dual-ask", invocation_id="hist-susp", input=4
        )
        await host_a.run(id_susp)

    monkeypatch.setattr(host_mod, "_now_us", real_now)

    # Host B shares MemoryStorage and also hosts live resident invocations (including one
    # whose stored status is "suspended" while live status is "running" -> shadowing!).
    run_entered = asyncio.Event()
    run_release = asyncio.Event()

    def _ask_then_block(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"q": x}, output=x)

    async def _block_cont(x: int, r: int) -> int:
        run_entered.set()
        await run_release.wait()
        return x + r

    shadow_wf = Workflow(
        "shadow-wf",
        (
            Node(
                "n",
                Operator("ask", _ask_then_block, continuations={"go": _block_cont}),
            ),
        ),
        (),
    )

    ctrl = _ControllableStorage(mem)
    codec = _CountingCodec()
    async with Host([shadow_wf, _calc_workflow()], storage=ctrl, codec=codec) as host_b:
        # Pure historical invocations are NOT controllable or observable as resident!
        for op in (
            lambda: host_b.run("tie-c"),
            lambda: host_b.submit("tie-c"),
            lambda: host_b.pause("hist-susp"),
            lambda: host_b.cancel("hist-susp"),
            lambda: host_b.resume("hist-susp", {"s": 1}),
            lambda: host_b.respond("hist-susp", {"s": 1}),
            lambda: host_b.wait("tie-a"),
            lambda: host_b.get_result("tie-a"),
        ):
            with pytest.raises(InvocationNotFoundError):
                await op()
        with pytest.raises(InvocationNotFoundError):
            host_b.watch("tie-a")

        # Create shadow_id: suspend it (saved as "suspended"), then resume into "running"!
        shadow_id = await host_b.create_invocation(
            "shadow-wf", invocation_id="live-shadow", input=10
        )
        susp_res = await host_b.run(shadow_id)
        sid = next(iter(susp_res.state.suspensions))
        resume_bg = asyncio.create_task(host_b.resume(shadow_id, {sid: 5}))
        await asyncio.wait_for(run_entered.wait(), TEST_TIMEOUT)

        # 1. Resident get_invocation(include_data=False) makes ZERO storage or codec calls!
        ctrl.calls.clear()
        codec.encode_calls.clear()
        codec.json_view_calls.clear()
        live_no_data = await host_b.get_invocation(shadow_id, include_data=False)
        assert live_no_data.status == "running"
        assert live_no_data.resident is True
        assert live_no_data.data is None
        assert ctrl.calls == []
        assert codec.json_view_calls == []

        # 2. Resident get_invocation(include_data=True) separates live status ("running")
        #    from saved boundary data.status ("suspended") without temporary encoding!
        live_with_data = await host_b.get_invocation(shadow_id, include_data=True)
        assert live_with_data.status == "running"
        assert live_with_data.suspension_count == 0
        assert live_with_data.data is not None
        assert live_with_data.data.status == "suspended"
        assert len(live_with_data.data.suspensions) == 1
        assert live_with_data.data.suspensions[0].request == {"q": 10}
        assert live_with_data.updated_at >= live_with_data.data.updated_at
        assert codec.encode_calls == []

        # 3. Resident shadowing in list_invocations(status="suspended"):
        #    "live-shadow" is "suspended" in Storage, "running" in Resident -> MUST NOT appear!
        susp_page = await host_b.list_invocations(status="suspended")
        assert [i.invocation_id for i in susp_page.items] == ["hist-susp"]
        assert susp_page.items[0].resident is False

        run_page = await host_b.list_invocations(status="running")
        assert [i.invocation_id for i in run_page.items] == ["live-shadow"]
        assert run_page.items[0].resident is True

        # 4. Resident=True does NOT touch Storage; Resident=False excludes resident items.
        ctrl.calls.clear()
        res_only = await host_b.list_invocations(resident=True)
        assert [i.invocation_id for i in res_only.items] == ["live-shadow"]
        assert ctrl.calls == []

        hist_only_all: list[str] = []
        cur: str | None = None
        while True:
            p = await host_b.list_invocations(resident=False, limit=2, cursor=cur)
            hist_only_all.extend(i.invocation_id for i in p.items)
            assert all(not i.resident and not i.has_active_drive for i in p.items)
            if p.next_cursor is None:
                break
            cur = p.next_cursor
        # Tie-breaking order (created_at DESC, invocation_id DESC): tie-c > tie-b > tie-a!
        assert hist_only_all == [
            "hist-susp",
            "hist-degraded",
            "tie-c",
            "tie-b",
            "tie-a",
        ]

        # 5. Historical get_invocation(include_data=True) uses json_view (no decode!) and isolates mutations.
        codec.decode_calls.clear()
        deg_detail = await host_b.get_invocation("hist-degraded", include_data=True)
        assert deg_detail.resident is False
        assert deg_detail.data is not None
        assert codec.decode_calls == []
        assert deg_detail.data.input["model"] == {"label": "hi", "tags": ["x"]}
        assert deg_detail.data.input["tok"]["degraded"] is True

        # Mutate returned data in-place -> subsequent reads unaffected!
        deg_detail.data.input["model"]["tags"].clear()
        deg_detail.data.outputs["out"]["model"]["label"] = "corrupted"
        deg_again = await host_b.get_invocation("hist-degraded", include_data=True)
        assert deg_again.data is not None
        assert deg_again.data.input["model"]["tags"] == ["x"]
        assert deg_again.data.outputs["out"]["model"]["label"] == "hi"

        # 6. Storage read errors propagate directly (never disguised as NotFound or empty Page).
        ctrl.get_invocation_error = StorageError("read detail failed")
        with pytest.raises(StorageError, match="read detail failed"):
            await host_b.get_invocation("tie-a")
        with pytest.raises(StorageError, match="read detail failed"):
            await host_b.get_invocation(shadow_id, include_data=True)
        ctrl.get_invocation_error = None

        ctrl.list_invocations_error = StorageError("read list failed")
        with pytest.raises(StorageError, match="read list failed"):
            await host_b.list_invocations()
        ctrl.list_invocations_error = None

        # Cursor & parameter validation.
        p1 = await host_b.list_invocations(limit=2)
        assert p1.next_cursor is not None
        with pytest.raises(InvalidCursorError):
            await host_b.list_invocations(cursor="bad-cursor")
        with pytest.raises(InvalidCursorError):
            await host_b.list_invocations(status="completed", cursor=p1.next_cursor)
        with pytest.raises(InvalidCursorError):
            await host_b.list_invocations(resident=False, cursor=p1.next_cursor)
        with pytest.raises(ValueError):
            await host_b.list_invocations(limit=0)

        run_release.set()
        await asyncio.wait_for(resume_bg, TEST_TIMEOUT)


async def test_step_c_overlapping_resident_and_storage_pagination_is_linear() -> None:
    """Verify list_invocations co-advances overlapping resident & storage streams (R1 lesson)."""
    ctrl = _ControllableStorage()
    codec = _CountingCodec()
    async with Host([_calc_workflow()], storage=ctrl, codec=codec) as host:
        created_ids: list[str] = []
        for idx in range(60):
            inv_id = await host.create_invocation(
                "calc", invocation_id=f"inv-{idx:03d}", input=idx
            )
            await host.run(inv_id)
            created_ids.append(inv_id)

        ctrl.calls.clear()
        codec.encode_calls.clear()
        codec.decode_calls.clear()
        codec.json_view_calls.clear()

        first = await host.list_invocations(limit=5)
        assert len(first.items) == 5
        assert first.next_cursor is not None
        # First page reads at most 2 Storage summary pages (actually 1!), zero get_invocation, zero Codec!
        assert 1 <= len(ctrl.calls) <= 2

        seen = [item.invocation_id for item in first.items]
        cur = first.next_cursor
        pages = 1
        while cur is not None:
            nxt = await host.list_invocations(limit=5, cursor=cur)
            seen.extend(item.invocation_id for item in nxt.items)
            assert all(item.resident is True for item in nxt.items)
            cur = nxt.next_cursor
            pages += 1

        assert pages == 12
        assert seen == list(reversed(created_ids))
        # Linear O(pages) Storage reads across all 12 pages (12..13 calls, never quadratic 78 calls!).
        assert len(ctrl.calls) <= pages + 1
        assert all(name == "list_invocations" for name, _ in ctrl.calls)
        assert codec.encode_calls == []
        assert codec.decode_calls == []
        assert codec.json_view_calls == []


# ---------------------------------------------------------------------------
# Phase 4.1.2 Review Regressions (R1, R2, R3, R4)
# ---------------------------------------------------------------------------


async def test_r1_stale_boundary_waiter_never_overwrites_newer_boundary() -> None:
    """R1 regression (PHASE4.1.2-REVIEW.md): drive session owns boundary save signal."""

    async def _run_case(*, use_background: bool) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def _step1(x: int) -> int:
            started.set()
            await release.wait()
            return x + 1

        wf = Workflow(
            "r1-wf",
            (
                Node("a", Operator("s1", _step1)),
                Node("b", Operator("s2", lambda x: x * 2)),
            ),
            (Edge("e", "a", "b"),),
        )
        ctrl = _ControllableStorage()
        async with Host([wf], storage=ctrl) as host:
            key = await host.create_invocation("r1-wf", input=1)
            assert not hasattr(host._invocations[key], "last_boundary_result")

            async def _cancel_on_pause() -> None:
                while True:
                    await asyncio.sleep(0)
                    if (await host.get_result(key)).state.status == "paused":
                        await host.cancel(key)
                        return

            observer = asyncio.create_task(_cancel_on_pause())
            fg_drive: asyncio.Task[Any] | None = None
            if use_background:
                await host.submit(key)
            else:
                fg_drive = asyncio.create_task(host.run(key))
            await asyncio.wait_for(started.wait(), TEST_TIMEOUT)

            pausing = asyncio.create_task(host.pause(key))
            await asyncio.sleep(0)
            release.set()

            tasks: list[asyncio.Task[Any]] = [pausing, observer]
            if fg_drive is not None:
                tasks.append(fg_drive)
            await asyncio.wait_for(asyncio.gather(*tasks), TEST_TIMEOUT)

            # Before Host closes: strictly ["paused", "cancelled"], stored is "cancelled".
            assert [u.status for _, u in ctrl.updates] == ["paused", "cancelled"]
            assert (await host.get_result(key)).state.status == "cancelled"
            rec_before_close = await ctrl.inner.get_invocation(key)
            assert rec_before_close is not None
            assert rec_before_close.status == "cancelled"

        # Exiting Host must NOT re-write already-settled terminal invocations.
        assert [u.status for _, u in ctrl.updates] == ["paused", "cancelled"]

    await _run_case(use_background=True)
    await _run_case(use_background=False)

    # Variant: observer resumes into a new drive ("paused" -> "completed") before late pause waiter wakes.
    s2_started = asyncio.Event()
    s2_release = asyncio.Event()

    async def _slow_first(x: int) -> int:
        s2_started.set()
        await s2_release.wait()
        return x + 5

    wf2 = Workflow(
        "r1-next-drive",
        (
            Node("a", Operator("s1", _slow_first)),
            Node("b", Operator("s2", lambda x: x * 3)),
        ),
        (Edge("e", "a", "b"),),
    )
    ctrl2 = _ControllableStorage()
    async with Host([wf2], storage=ctrl2) as host2:
        k2 = await host2.create_invocation("r1-next-drive", input=2)

        async def _run_on_pause() -> None:
            while True:
                await asyncio.sleep(0)
                if (await host2.get_result(k2)).state.status == "paused":
                    await host2.run(k2)
                    return

        obs2 = asyncio.create_task(_run_on_pause())
        await host2.submit(k2)
        await asyncio.wait_for(s2_started.wait(), TEST_TIMEOUT)
        p2 = asyncio.create_task(host2.pause(k2))
        await asyncio.sleep(0)
        s2_release.set()
        await asyncio.wait_for(asyncio.gather(p2, obs2), TEST_TIMEOUT)

        assert [u.status for _, u in ctrl2.updates] == ["paused", "completed"]
        rec2 = await ctrl2.inner.get_invocation(k2)
        assert rec2 is not None and rec2.status == "completed"
    assert [u.status for _, u in ctrl2.updates] == ["paused", "completed"]


async def test_r2_concurrent_create_and_close_during_list_and_get_invocations() -> None:
    """R2 regression (PHASE4.1.2-REVIEW.md): key-based resident lookup and post-await lifecycle guard."""
    gate_in = asyncio.Event()
    gate_out = asyncio.Event()
    block_list = True
    block_get = False

    class _GatedInvStorage(MemoryStorage):
        async def list_invocations(
            self,
            *,
            workflow_id: str | None = None,
            status: InvocationStatus | None = None,
            limit: int = 50,
            cursor: str | None = None,
        ) -> Page[InvocationSummary]:
            if block_list and not gate_out.is_set():
                gate_in.set()
                await gate_out.wait()
            return await super().list_invocations(
                workflow_id=workflow_id, status=status, limit=limit, cursor=cursor
            )

        async def get_invocation(self, invocation_id: str) -> InvocationRecord | None:
            if block_get and not gate_out.is_set():
                gate_in.set()
                await gate_out.wait()
            return await super().get_invocation(invocation_id)

    # 1. Creating a new invocation while first storage.list_invocations is suspended.
    mem1 = _GatedInvStorage()
    async with Host([_calc_workflow()], storage=mem1) as host1:
        id1 = await host1.create_invocation("calc", invocation_id="inv-1", input=1)
        await host1.run(id1)
        id2 = await host1.create_invocation("calc", invocation_id="inv-2", input=2)
        await host1.run(id2)

        list_task = asyncio.create_task(host1.list_invocations())
        await asyncio.wait_for(gate_in.wait(), TEST_TIMEOUT)
        id3 = await host1.create_invocation("calc", invocation_id="inv-3", input=3)
        await host1.run(id3)
        gate_out.set()

        page = await asyncio.wait_for(list_task, TEST_TIMEOUT)
        assert [(i.invocation_id, i.resident) for i in page.items] == [
            ("inv-3", True),
            ("inv-2", True),
            ("inv-1", True),
        ]

        # 2. Creating a newer invocation while page 2 is suspended causes no duplicate or index shift.
        block_list = False
        p1 = await host1.list_invocations(limit=2)
        assert [i.invocation_id for i in p1.items] == ["inv-3", "inv-2"]
        assert p1.next_cursor is not None
        gate_in.clear()
        gate_out.clear()
        block_list = True
        p2_task = asyncio.create_task(
            host1.list_invocations(limit=2, cursor=p1.next_cursor)
        )
        await asyncio.wait_for(gate_in.wait(), TEST_TIMEOUT)
        id4 = await host1.create_invocation("calc", invocation_id="inv-4", input=4)
        await host1.run(id4)
        gate_out.set()
        p2 = await asyncio.wait_for(p2_task, TEST_TIMEOUT)
        assert [(i.invocation_id, i.resident) for i in p2.items] == [("inv-1", True)]
        assert p2.next_cursor is None

    # 3. Closing Host while list_invocations / get_invocation is suspended raises HostStateError.
    gate_in.clear()
    gate_out.clear()
    block_list = True
    mem2 = _GatedInvStorage()
    host2 = Host([_calc_workflow()], storage=mem2)
    await host2.start()
    await host2.create_invocation("calc", invocation_id="inv-a", input=1)
    list_close_task = asyncio.create_task(host2.list_invocations())
    await asyncio.wait_for(gate_in.wait(), TEST_TIMEOUT)
    await host2.close()
    gate_out.set()
    with pytest.raises(HostStateError):
        await asyncio.wait_for(list_close_task, TEST_TIMEOUT)

    gate_in.clear()
    gate_out.clear()
    block_list = False
    block_get = True
    host3 = Host([_calc_workflow()], storage=mem2)
    await host3.start()
    get_close_task = asyncio.create_task(
        host3.get_invocation("inv-a", include_data=True)
    )
    await asyncio.wait_for(gate_in.wait(), TEST_TIMEOUT)
    await host3.close()
    gate_out.set()
    with pytest.raises(HostStateError):
        await asyncio.wait_for(get_close_task, TEST_TIMEOUT)


async def test_r3_save_errors_never_leak_payloads_into_logs_or_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R3 regression (PHASE4.1.2-REVIEW.md): controlled summaries never echo raw exception strings."""
    secret_storage = "user_input=SECRET_123_SQL_PARAM"
    secret_codec = "payload_dump=SECRET_456_RAW_TOKEN"

    ctrl = _ControllableStorage()
    codec = _CountingCodec()
    fail_storage = False

    def _leak_storage(_inv_id: str, _upd: InvocationUpdate) -> None:
        if fail_storage:
            raise ValueError(secret_storage)

    ctrl.before_update_invocation = _leak_storage
    caplog.set_level(logging.WARNING, logger="autoagent.host.host")

    async with Host([_dual_suspend_workflow()], storage=ctrl, codec=codec) as host:
        key = await host.create_invocation("dual-ask", invocation_id="r3-inv", input=2)

        # 1. Storage failure carrying user payload text.
        fail_storage = True
        res = await host.run(key)
        fail_storage = False
        s1, s2 = tuple(res.state.suspensions)

        err_s = (await host.get_invocation(key)).last_save_error
        assert err_s is not None
        assert err_s.operation == "boundary"
        assert err_s.error_type == "ValueError"
        assert secret_storage not in err_s.message
        assert "SECRET_" not in repr(err_s)

        # Partial respond success preserves prior boundary error.
        await host.respond(key, {s1: 5})
        assert (await host.get_invocation(key)).last_save_error == err_s

        # 2. Codec failure carrying user payload text during respond (with 1 remaining suspension,
        #    Wait: create a 2nd invocation so 1 suspension remains to trigger encode!).
        key2 = await host.create_invocation(
            "dual-ask", invocation_id="r3-codec", input=3
        )
        res2 = await host.run(key2)
        c1, _c2 = tuple(res2.state.suspensions)
        codec.encode_error = CodecError(secret_codec)
        await host.respond(key2, {c1: 9})
        codec.encode_error = None

        err_c = (await host.get_invocation(key2)).last_save_error
        assert err_c is not None
        assert err_c.operation == "respond"
        assert err_c.error_type == "CodecError"
        assert secret_codec not in err_c.message
        assert "SECRET_" not in repr(err_c)

        # Full boundary success clears last_save_error.
        await host.respond(key, {s2: 6})
        done = await host.run(key)
        assert done.state.status == "completed"
        assert (await host.get_invocation(key)).last_save_error is None

    for rec in caplog.records:
        assert secret_storage not in rec.getMessage()
        assert secret_codec not in rec.getMessage()
        assert rec.exc_info is None
        assert rec.exc_text is None
        for attr_val in rec.__dict__.values():
            assert secret_storage not in str(attr_val)
            assert secret_codec not in str(attr_val)


async def test_r4_save_task_factory_failure_preserves_results_and_exceptions_without_warnings() -> (
    None
):
    """R4 regression (PHASE4.1.2-REVIEW.md): _run_ordered_save task factory failure is isolated."""
    import gc
    import warnings

    block_entered = asyncio.Event()
    block_release = asyncio.Event()

    async def _slow(x: int) -> int:
        block_entered.set()
        await block_release.wait()
        return x

    slow_wf = Workflow("slow", (Node("n", Operator("s", _slow)),), ())
    ctrl = _ControllableStorage()
    prev_save_in = asyncio.Event()
    prev_save_out = asyncio.Event()
    gate_prev = False

    async def _maybe_gate(inv_id: str, _upd: InvocationUpdate) -> None:
        if gate_prev and inv_id == "r4-order":
            prev_save_in.set()
            await prev_save_out.wait()

    ctrl.before_update_invocation = _maybe_gate

    loop = asyncio.get_running_loop()
    orig_factory = loop.get_task_factory()
    reject_save_tasks = False

    def _selective_factory(
        lp: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any
    ) -> asyncio.Task[Any]:
        if reject_save_tasks and getattr(coro, "__qualname__", "").endswith(
            "_run_ordered_save"
        ):
            raise RuntimeError("factory_secret=SHOULD_NOT_ECHO")
        return asyncio.Task(coro, loop=lp, **kwargs)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        loop.set_task_factory(_selective_factory)
        try:
            async with Host(
                [_calc_workflow(), _dual_suspend_workflow(), slow_wf],
                storage=ctrl,
            ) as host:
                # 1. Foreground run success + respond success while save task creation fails.
                k_fg = await host.create_invocation(
                    "calc", invocation_id="r4-fg", input=5
                )
                reject_save_tasks = True
                res_fg = await host.run(k_fg)
                assert res_fg.state.status == "completed"
                assert dict(res_fg.outputs) == {"finish": 11}
                err_fg = (await host.get_invocation(k_fg)).last_save_error
                assert err_fg is not None
                assert err_fg.error_type == "RuntimeError"
                assert "SHOULD_NOT_ECHO" not in err_fg.message

                reject_save_tasks = False
                k_resp = await host.create_invocation(
                    "dual-ask", invocation_id="r4-resp", input=2
                )
                susp_res = await host.run(k_resp)
                s1, _s2 = tuple(susp_res.state.suspensions)
                reject_save_tasks = True
                await host.respond(k_resp, {s1: 4})
                assert (await host.get_invocation(k_resp)).suspension_count == 1
                assert (await host.get_invocation(k_resp)).last_save_error is not None

                # 2. Foreground run cancellation preserves original CancelledError!
                reject_save_tasks = False
                k_fgc = await host.create_invocation(
                    "slow", invocation_id="r4-fgc", input=1
                )
                fg_t = asyncio.create_task(host.run(k_fgc))
                await asyncio.wait_for(block_entered.wait(), TEST_TIMEOUT)
                reject_save_tasks = True
                fg_t.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(fg_t, TEST_TIMEOUT)
                assert (await host.get_invocation(k_fgc)).last_save_error is not None

                # 3. Background submit + wait normal completion and Core error propagation!
                reject_save_tasks = False
                k_bg = await host.create_invocation(
                    "calc", invocation_id="r4-bg", input=6
                )
                reject_save_tasks = True
                await host.submit(k_bg)
                res_bg = await host.wait(k_bg)
                assert res_bg.state.status == "completed"
                assert dict(res_bg.outputs) == {"finish": 13}
                assert (await host.get_invocation(k_bg)).last_save_error is not None

                # Background illegal re-submit propagates InvocationControlError, not RuntimeError!
                await host.submit(k_bg)
                with pytest.raises(InvocationControlError):
                    await host.wait(k_bg)

                # 4. In-flight prev_tail completing later must NOT clear newer task-creation failure!
                reject_save_tasks = False
                gate_prev = True
                k_ord = await host.create_invocation(
                    "dual-ask", invocation_id="r4-order", input=3
                )
                await host.submit(k_ord)
                await asyncio.wait_for(prev_save_in.wait(), TEST_TIMEOUT)
                sa, sb = tuple((await host.get_result(k_ord)).state.suspensions)

                # While Save #1 ("suspended") is still in flight, Save #2 ("respond") fails task creation.
                reject_save_tasks = True
                await host.respond(k_ord, {sa: 1})
                reject_save_tasks = False

                # Now let Save #1 ("suspended" boundary) finish succeeding: must NOT clear Save #2 error!
                gate_prev = False
                prev_save_out.set()
                await host.wait(k_ord)
                err_after_prev = (await host.get_invocation(k_ord)).last_save_error
                assert err_after_prev is not None
                assert err_after_prev.operation == "respond"
                assert err_after_prev.error_type == "RuntimeError"

                # Subsequent full boundary Save #3 ("completed") succeeds and clears last_save_error!
                await host.resume(k_ord, {sb: 2})
                assert (await host.get_invocation(k_ord)).last_save_error is None
        finally:
            loop.set_task_factory(orig_factory)

        gc.collect()
        await asyncio.sleep(0)
        assert [str(w.message) for w in caught] == []


# ---------------------------------------------------------------------------
# Phase 4.1.2 Round 2 Review Regression (R5)
# ---------------------------------------------------------------------------


async def test_r5_wait_isolates_boundary_result_and_save_signal_across_rounds() -> None:
    """R5 normal path (PHASE4.1.2-REVIEW-R2.md): round-1 wait must not read round-2 result."""
    entered = asyncio.Event()
    release = asyncio.Event()

    def _commit_ctx(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"committed": ctx.output})

    async def _wait_gate(value: int) -> int:
        entered.set()
        await release.wait()
        return value + 10

    gated_wf = Workflow(
        id="r5-gated",
        version="1",
        nodes=(
            Node("commit", Operator("id", lambda x: x), output_binding=_commit_ctx),
            Node("wait", Operator("gate", _wait_gate)),
            Node("finish", Operator("inc", lambda x: x + 1)),
        ),
        edges=(Edge("e1", "commit", "wait"), Edge("e2", "wait", "finish")),
    )

    pause_save_in, pause_save_out = asyncio.Event(), asyncio.Event()
    comp_save_in, comp_save_out = asyncio.Event(), asyncio.Event()
    ctrl = _ControllableStorage()

    async def _gate_updates(_inv_id: str, upd: InvocationUpdate) -> None:
        if upd.status == "paused":
            pause_save_in.set()
            await pause_save_out.wait()
        elif upd.status == "completed":
            comp_save_in.set()
            await comp_save_out.wait()

    ctrl.before_update_invocation = _gate_updates

    async with Host([gated_wf, _dual_suspend_workflow()], storage=ctrl) as host:
        key = await host.create_invocation("r5-gated", input=5)
        await host.submit(key)
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)

        early_wait = asyncio.create_task(host.wait(key))
        await asyncio.sleep(0)
        pausing = asyncio.create_task(host.pause(key))
        await asyncio.sleep(0)
        release.set()

        # Round-1 drive finished at "paused"; its Storage write is still blocked.
        await asyncio.wait_for(pause_save_in.wait(), TEST_TIMEOUT)
        summary_paused = await host.get_invocation(key)
        assert summary_paused.status == "paused"
        assert summary_paused.has_active_drive is False

        # Start late_wait_round1 BEFORE round-2 submit: enters task is None pending-save branch.
        late_wait_round1 = asyncio.create_task(host.wait(key))
        await asyncio.sleep(0)
        assert not early_wait.done() and not late_wait_round1.done()

        # Legally start round-2 submit and let Core reach "completed" while round-1 save blocks.
        await host.submit(key)
        while (await host.get_result(key)).state.status != "completed":
            await asyncio.sleep(0.002)

        # Start round2_wait right after round-2 drive completed (waiting on round-2 save).
        round2_wait = asyncio.create_task(host.wait(key))
        await asyncio.sleep(0)

        # Release ONLY round-1 save; wait for round-2 save to enter Storage block.
        pause_save_out.set()
        await asyncio.wait_for(comp_save_in.wait(), TEST_TIMEOUT)

        r_pause, r_early, r_late1 = await asyncio.wait_for(
            asyncio.gather(pausing, early_wait, late_wait_round1), TEST_TIMEOUT
        )
        assert r_pause.state.status == "paused"
        assert r_early.state.status == "paused"
        assert r_late1.state.status == "paused"
        assert dict(r_late1.outputs) == {}
        assert r_late1.context["committed"] == 5

        # Storage right now is "paused", and round2_wait MUST still be waiting on round-2 save!
        stored_mid = await ctrl.inner.get_invocation(key)
        assert stored_mid is not None and stored_mid.status == "paused"
        assert not round2_wait.done()

        # Release round-2 save: round2_wait now completes with "completed".
        comp_save_out.set()
        r_round2 = await asyncio.wait_for(round2_wait, TEST_TIMEOUT)
        assert r_round2.state.status == "completed"
        assert dict(r_round2.outputs) == {"finish": 16}
        stored_final = await ctrl.inner.get_invocation(key)
        assert stored_final is not None and stored_final.status == "completed"

        # No temporary outcome references remain cached on the resident entry.
        await asyncio.sleep(0)
        assert host._invocations[key].pending_outcome is None
        assert host._invocations[key].drive_outcomes == {}

        # Also verify "suspended" boundary snapshot isolation across rounds (respond + submit).
        susp_save_in, susp_save_out = asyncio.Event(), asyncio.Event()
        comp2_save_in, comp2_save_out = asyncio.Event(), asyncio.Event()

        async def _gate_susp(inv_id: str, upd: InvocationUpdate) -> None:
            if inv_id != "r5-susp":
                return
            if upd.status == "suspended":
                susp_save_in.set()
                await susp_save_out.wait()
            elif upd.status == "completed":
                comp2_save_in.set()
                await comp2_save_out.wait()

        ctrl.before_update_invocation = _gate_susp
        k_susp = await host.create_invocation(
            "dual-ask", invocation_id="r5-susp", input=2
        )
        await host.submit(k_susp)
        await asyncio.wait_for(susp_save_in.wait(), TEST_TIMEOUT)

        wait_susp_r1 = asyncio.create_task(host.wait(k_susp))
        await asyncio.sleep(0)
        sa, sb = tuple((await host.get_result(k_susp)).state.suspensions)
        resp_task = asyncio.create_task(host.respond(k_susp, {sa: 3, sb: 4}))
        await asyncio.sleep(0)
        await host.submit(k_susp)
        while (await host.get_result(k_susp)).state.status != "completed":
            await asyncio.sleep(0.002)

        susp_save_out.set()
        await asyncio.wait_for(resp_task, TEST_TIMEOUT)
        await asyncio.wait_for(comp2_save_in.wait(), TEST_TIMEOUT)

        res_susp_r1 = await asyncio.wait_for(wait_susp_r1, TEST_TIMEOUT)
        assert res_susp_r1.state.status == "suspended"
        assert len(res_susp_r1.state.suspensions) == 2

        comp2_save_out.set()
        res_susp_r2 = await host.wait(k_susp)
        assert res_susp_r2.state.status == "completed"
        assert dict(res_susp_r2.outputs) == {"a": 5, "b": 8}


async def test_r5_wait_for_succeeded_round_not_poisoned_by_next_round_error() -> None:
    """R5 error path (PHASE4.1.2-REVIEW-R2.md): round-1 wait must not raise round-2 error."""
    comp_save_in, comp_save_out = asyncio.Event(), asyncio.Event()
    ctrl = _ControllableStorage()

    async def _gate_completed(_inv_id: str, upd: InvocationUpdate) -> None:
        if upd.status == "completed":
            comp_save_in.set()
            await comp_save_out.wait()

    ctrl.before_update_invocation = _gate_completed

    async with Host([_calc_workflow()], storage=ctrl) as host:
        key = await host.create_invocation("calc", input=7)
        await host.submit(key)
        await asyncio.wait_for(comp_save_in.wait(), TEST_TIMEOUT)

        # Round-1 wait starts while round-1 "completed" save is blocked.
        round1_wait = asyncio.create_task(host.wait(key))
        await asyncio.sleep(0)
        assert not round1_wait.done()

        # Round-2 submit is rejected by Core with InvocationControlError.
        await host.submit(key)
        await asyncio.sleep(0.005)

        # Release round-1 save: round1_wait MUST receive round-1's completed result!
        comp_save_out.set()
        r1 = await asyncio.wait_for(round1_wait, TEST_TIMEOUT)
        assert r1.state.status == "completed"
        assert dict(r1.outputs) == {"finish": 15}

        # Only round-2 waiter receives the rejected drive's InvocationControlError.
        with pytest.raises(InvocationControlError):
            await host.wait(key)

        await asyncio.sleep(0)
        assert host._invocations[key].pending_outcome is None
        assert host._invocations[key].drive_outcomes == {}
