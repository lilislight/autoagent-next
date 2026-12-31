"""Phase 4.1.1 acceptance tests: unified Host entry, Workflow registration, and merged queries."""

from __future__ import annotations

import asyncio
import gc
import inspect
import json
import weakref
from collections.abc import Callable, Sequence
from typing import Any

import pytest

import autoagent.host as host_pkg
from autoagent.core import (
    ContextPatch,
    Edge,
    InvocationStatus,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeAPI,
    Suspension,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
    WorkflowIR,
)
from autoagent.host import (
    AmbiguousWorkflowVersionError,
    CheckpointRecord,
    CheckpointSummary,
    Codec,
    DefaultCodec,
    Host,
    HostStateError,
    InvalidCursorError,
    InvocationRecord,
    InvocationSummary,
    InvocationUpdate,
    MemoryStorage,
    Page,
    RuntimeEventRecord,
    Storage,
    StorageConflictError,
    StorageError,
    UserEventRecord,
    WorkflowAlreadyRegisteredError,
    WorkflowInfo,
    WorkflowNotFoundError,
    WorkflowRecord,
    WorkflowSummary,
    get_definition,
    get_entry_input,
    workflow_graph,
    workflow_summary,
)

TEST_TIMEOUT = 5.0


def _double(value: int) -> int:
    return value * 2


def _inc(value: int) -> int:
    return value + 1


def _triple(value: int) -> int:
    return value * 3


def _make_workflow(
    workflow_id: str,
    version: str = "1",
    *,
    first_op_id: str = "double",
    first_fn: Callable[[int], int] = _double,
) -> Workflow:
    return Workflow(
        id=workflow_id,
        version=version,
        nodes=(
            Node("start", Operator(first_op_id, first_fn)),
            Node("finish", Operator("inc", _inc)),
        ),
        edges=(Edge("e1", "start", "finish"),),
    )


class _SpyCodec:
    """Codec implementation that fails immediately if Host invokes any codec method."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def encode(self, value: Any, *, strict: bool = False) -> Any:
        self.calls.append(f"encode(strict={strict})")
        raise AssertionError("Codec.encode must not be called in Phase 4.1.1")

    def decode(self, value: Any, as_type: type[Any] | None = None) -> Any:
        self.calls.append(f"decode(as_type={as_type})")
        raise AssertionError("Codec.decode must not be called in Phase 4.1.1")

    def json_view(self, value: Any) -> Any:
        self.calls.append("json_view")
        raise AssertionError("Codec.json_view must not be called in Phase 4.1.1")


class _ControllableStorage:
    """Async Storage wrapper recording calls and supporting blocking & fault injection."""

    def __init__(self, inner: Storage | None = None) -> None:
        self.inner: Storage = MemoryStorage() if inner is None else inner
        self.calls: list[tuple[str, Any]] = []
        self.before_save_workflow: Callable[[WorkflowRecord], Any] | None = None
        self.after_save_workflow: Callable[[WorkflowRecord], Any] | None = None
        self.get_workflow_error: BaseException | None = None
        self.list_workflows_error: BaseException | None = None

    async def save_workflow(self, record: WorkflowRecord) -> None:
        self.calls.append(("save_workflow", (record.workflow_id, record.version)))
        if self.before_save_workflow is not None:
            maybe_coro = self.before_save_workflow(record)
            if inspect.isawaitable(maybe_coro):
                await maybe_coro
        await self.inner.save_workflow(record)
        if self.after_save_workflow is not None:
            maybe_coro = self.after_save_workflow(record)
            if inspect.isawaitable(maybe_coro):
                await maybe_coro

    async def get_workflow(
        self, workflow_id: str, version: str
    ) -> WorkflowRecord | None:
        self.calls.append(("get_workflow", (workflow_id, version)))
        if self.get_workflow_error is not None:
            raise self.get_workflow_error
        return await self.inner.get_workflow(workflow_id, version)

    async def list_workflows(
        self,
        *,
        workflow_id: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[WorkflowSummary]:
        self.calls.append(("list_workflows", (workflow_id, limit, cursor)))
        if self.list_workflows_error is not None:
            raise self.list_workflows_error
        return await self.inner.list_workflows(
            workflow_id=workflow_id, limit=limit, cursor=cursor
        )

    async def create_invocation(self, record: InvocationRecord) -> None:
        self.calls.append(("create_invocation", record.invocation_id))
        await self.inner.create_invocation(record)

    async def update_invocation(
        self, invocation_id: str, update: InvocationUpdate
    ) -> None:
        self.calls.append(("update_invocation", invocation_id))
        await self.inner.update_invocation(invocation_id, update)

    async def get_invocation(self, invocation_id: str) -> InvocationRecord | None:
        self.calls.append(("get_invocation", invocation_id))
        return await self.inner.get_invocation(invocation_id)

    async def list_invocations(
        self,
        *,
        workflow_id: str | None = None,
        status: InvocationStatus | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[InvocationSummary]:
        self.calls.append(("list_invocations", (workflow_id, status, limit)))
        return await self.inner.list_invocations(
            workflow_id=workflow_id, status=status, limit=limit, cursor=cursor
        )

    async def save_checkpoint(self, record: CheckpointRecord) -> None:
        self.calls.append(("save_checkpoint", record.checkpoint_id))
        await self.inner.save_checkpoint(record)

    async def get_checkpoint(self, checkpoint_id: str) -> CheckpointRecord | None:
        self.calls.append(("get_checkpoint", checkpoint_id))
        return await self.inner.get_checkpoint(checkpoint_id)

    async def list_checkpoints(
        self,
        invocation_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[CheckpointSummary]:
        self.calls.append(("list_checkpoints", invocation_id))
        return await self.inner.list_checkpoints(
            invocation_id, limit=limit, cursor=cursor
        )

    async def append_runtime_events(self, events: Sequence[RuntimeEventRecord]) -> None:
        self.calls.append(("append_runtime_events", len(events)))
        await self.inner.append_runtime_events(events)

    async def list_runtime_events(
        self,
        invocation_id: str,
        *,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        limit: int = 100,
    ) -> list[RuntimeEventRecord]:
        self.calls.append(("list_runtime_events", invocation_id))
        return await self.inner.list_runtime_events(
            invocation_id,
            after_sequence=after_sequence,
            before_sequence=before_sequence,
            limit=limit,
        )

    async def append_user_events(self, events: Sequence[UserEventRecord]) -> None:
        self.calls.append(("append_user_events", len(events)))
        await self.inner.append_user_events(events)

    async def list_user_events(
        self,
        invocation_id: str,
        *,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        limit: int = 100,
    ) -> list[UserEventRecord]:
        self.calls.append(("list_user_events", invocation_id))
        return await self.inner.list_user_events(
            invocation_id,
            after_sequence=after_sequence,
            before_sequence=before_sequence,
            limit=limit,
        )


# ---------------------------------------------------------------------------
# 1. Public exports, Host constructor signature, and component encapsulation
# ---------------------------------------------------------------------------


async def test_exports_constructor_signature_and_component_hiding() -> None:
    assert "WorkflowRegistry" not in host_pkg.__all__
    assert not hasattr(host_pkg, "WorkflowRegistry")
    assert "WorkflowInfo" in host_pkg.__all__
    assert host_pkg.WorkflowInfo is WorkflowInfo

    # Storage and Codec remain independently importable and instantiable.
    storage = MemoryStorage()
    codec = DefaultCodec()
    assert isinstance(codec, DefaultCodec)
    _typed_storage: Storage = storage
    _typed_codec: Codec = codec
    assert _typed_storage is storage
    assert _typed_codec is codec

    sig = inspect.signature(Host.__init__)
    params = list(sig.parameters.values())[1:]
    assert [p.name for p in params] == ["workflows", "bindings", "storage", "codec"]
    assert params[0].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    for kw_param in params[1:]:
        assert kw_param.kind is inspect.Parameter.KEYWORD_ONLY
        assert kw_param.default is None

    with pytest.raises(TypeError):
        Host(registry=object())  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        Host((), {}, storage)  # type: ignore[misc]

    # Storage has no start/close protocol requirement.
    ctrl = _ControllableStorage()
    assert not hasattr(ctrl, "start")
    assert not hasattr(ctrl, "close")

    workflow = _make_workflow("alpha", "1")
    another_workflow = _make_workflow("beta", "1")
    async with Host(workflows=[workflow], storage=ctrl, codec=codec) as host:
        for hidden in (
            "registry",
            "storage",
            "codec",
            "history",
            "event_pipeline",
            "events",
            "encode",
            "decode",
            "json_view",
            "get_workflow",
            "get_workflow_ir",
            "list_history_workflows",
            "get_definition",
            "get_graph",
            "get_summary",
            "get_entry_input",
            "get_entry_inputs",
            "unregister",
        ):
            assert not hasattr(host, hidden), f"Unexpected public attribute {hidden!r}"

        assert await host.register(another_workflow) is None
        page = await host.list_workflows(runnable=True)
        assert [(w.workflow_id, w.version) for w in page.items] == [
            ("alpha", "1"),
            ("beta", "1"),
        ]
        for item in page.items:
            assert not hasattr(item, "created_at")
            metadata = await host.get_workflow_metadata(item.workflow_id, item.version)
            assert metadata["workflow_id"] == item.workflow_id
            assert metadata["version"] == item.version


# ---------------------------------------------------------------------------
# 2. Single compile, single metadata extraction, raw Workflow reference drop,
#    and zero pre-read before save_workflow
# ---------------------------------------------------------------------------


async def test_single_extraction_raw_workflow_release_and_no_preread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoagent.host.records as records_mod
    import autoagent.host.registry as registry_mod

    compile_count = 0
    extract_count = 0
    real_compile = WorkflowCompiler.compile
    real_extract = registry_mod.extract_workflow_metadata

    def _counting_compile(self: WorkflowCompiler, wf: Workflow) -> WorkflowIR:
        nonlocal compile_count
        compile_count += 1
        return real_compile(self, wf)

    def _counting_extract(ir: WorkflowIR) -> dict[str, Any]:
        nonlocal extract_count
        extract_count += 1
        return real_extract(ir)

    def _forbid_record_extract(_ir: WorkflowIR) -> dict[str, Any]:
        raise AssertionError(
            "WorkflowRecord.from_ir / re-extraction must not run during Host registration"
        )

    monkeypatch.setattr(WorkflowCompiler, "compile", _counting_compile)
    monkeypatch.setattr(registry_mod, "extract_workflow_metadata", _counting_extract)
    monkeypatch.setattr(
        records_mod, "extract_workflow_metadata", _forbid_record_extract
    )

    class _TrackableWorkflow(Workflow):
        """Workflow subclass supporting weakref to verify reference release."""

    ctrl = _ControllableStorage()
    child_init = _TrackableWorkflow(
        id="child-init",
        version="1",
        nodes=(Node("c", Operator("double", _double)),),
        edges=(),
    )
    wf_init = Workflow(
        id="init-wf",
        version="1",
        nodes=(
            Node("start", Operator("double", _double)),
            Node("finish", Operator("inc", _inc)),
        ),
        edges=(Edge("e1", "start", "finish"),),
    )
    wf_sub_init = _TrackableWorkflow(
        id="sub-init-wf",
        version="1",
        nodes=(
            Node("start", Operator("double", _double)),
            Node("finish", Operator("inc", _inc)),
        ),
        edges=(Edge("e1", "start", "finish"),),
    )
    ir_precompiled = real_compile(WorkflowCompiler(), _make_workflow("ir-wf", "2"))
    assert compile_count == 0

    ref_sub_init = weakref.ref(wf_sub_init)
    ref_child_unused = weakref.ref(child_init)
    del child_init
    host = Host(workflows=[wf_init, wf_sub_init, ir_precompiled], storage=ctrl)
    del wf_init, wf_sub_init

    await host.start()
    gc.collect()
    assert host._initial_workflows == ()
    assert ref_sub_init() is None
    assert ref_child_unused() is None
    assert compile_count == 2
    assert extract_count == 3
    assert ctrl.calls == [
        ("save_workflow", ("init-wf", "1")),
        ("save_workflow", ("sub-init-wf", "1")),
        ("save_workflow", ("ir-wf", "2")),
    ]

    wf_dyn = _TrackableWorkflow(
        id="dyn-wf",
        version="3",
        nodes=(
            Node("start", Operator("double", _double)),
            Node("finish", Operator("inc", _inc)),
        ),
        edges=(Edge("e1", "start", "finish"),),
    )
    ref_dyn = weakref.ref(wf_dyn)
    assert await host.register(wf_dyn) is None
    del wf_dyn
    gc.collect()
    assert ref_dyn() is None
    assert compile_count == 3
    assert extract_count == 4
    # No get_workflow or list_workflows pre-read occurred during start() or register().
    assert ctrl.calls == [
        ("save_workflow", ("init-wf", "1")),
        ("save_workflow", ("sub-init-wf", "1")),
        ("save_workflow", ("ir-wf", "2")),
        ("save_workflow", ("dyn-wf", "3")),
    ]

    # Stored WorkflowRecord holds pure JSON metadata without runnable, IR, or callables.
    saved = await ctrl.inner.get_workflow("dyn-wf", "3")
    assert saved is not None
    assert "runnable" not in saved.metadata
    assert json.loads(json.dumps(saved.metadata, allow_nan=False)) == saved.metadata

    # All registered workflows execute normally after raw Workflow objects are GC'd.
    for wf_id, ver in (
        ("init-wf", "1"),
        ("sub-init-wf", "1"),
        ("ir-wf", "2"),
        ("dyn-wf", "3"),
    ):
        res = await host.run(await host.create_invocation(wf_id, version=ver, input=6))
        assert dict(res.outputs) == {"finish": 13}

    await host.close()


# ---------------------------------------------------------------------------
# 3. No-storage mode with spy Codec and native unserializable business objects
# ---------------------------------------------------------------------------


async def test_no_storage_with_spy_codec_never_encodes_native_objects() -> None:
    class _UnserializableHandle:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        def __reduce_ex__(self, protocol: Any) -> Any:
            raise AssertionError("Must never pickle or copy native handle")

    dep = _UnserializableHandle("binding-dep")
    native_in = _UnserializableHandle("native-input")
    native_ctx = _UnserializableHandle("native-ctx")
    native_resp = _UnserializableHandle("native-resp")

    def _bind_ctx(ctx: OutputBindingContext) -> ContextPatch:
        assert ctx.context["seed"] is native_ctx
        return ContextPatch(set={"out_ref": ctx.output})

    def _step(payload: Any) -> Suspension:
        api = RuntimeAPI.current()
        assert api.bindings["dep"] is dep
        return api.suspend(request=payload, output=payload)

    def _resume(state: Any, approval: Any) -> tuple[Any, Any, Any]:
        api = RuntimeAPI.current()
        return (state, approval, api.bindings["dep"])

    wf = Workflow(
        id="native-wf",
        version="1",
        nodes=(
            Node(
                "work",
                Operator("op", _step, continuations={"go": _resume}),
                output_binding=_bind_ctx,
            ),
        ),
        edges=(),
    )

    spy_codec = _SpyCodec()
    async with Host([wf], bindings={"dep": dep}, storage=None, codec=spy_codec) as host:
        assert await host.register(_make_workflow("extra", "1")) is None

        all_page = await host.list_workflows()
        assert [(w.workflow_id, w.runnable) for w in all_page.items] == [
            ("extra", True),
            ("native-wf", True),
        ]
        # storage=None + runnable=False returns an empty page.
        empty_hist = await host.list_workflows(runnable=False)
        assert empty_hist == Page(items=[], next_cursor=None)

        meta = await host.get_workflow_metadata("native-wf")
        assert meta["workflow_id"] == "native-wf"

        inv_id = await host.create_invocation(
            "native-wf",
            input=native_in,
            context={"seed": native_ctx},
        )
        suspended = await host.run(inv_id)
        assert suspended.state.status == "suspended"
        susp_id, susp_info = next(iter(suspended.state.suspensions.items()))
        assert susp_info.request is native_in

        completed = await host.resume(inv_id, {susp_id: native_resp})
        assert completed.state.status == "completed"
        out_tuple = completed.outputs["work"]
        assert out_tuple[0] is native_in
        assert out_tuple[1] is native_resp
        assert out_tuple[2] is dep
        assert completed.context["seed"] is native_ctx
        assert completed.context["out_ref"] is out_tuple
        assert (await host.get_result(inv_id)).outputs["work"] is out_tuple

    assert spy_codec.calls == []


# ---------------------------------------------------------------------------
# 4. Shared MemoryStorage across Hosts: history visibility, non-runnable,
#    idempotent re-registration, and structural conflict
# ---------------------------------------------------------------------------


async def test_shared_memory_storage_across_hosts_idempotency_and_conflict() -> None:
    mem = MemoryStorage()
    wf_v1 = _make_workflow("shared", "1", first_op_id="double", first_fn=_double)
    wf_v2 = _make_workflow("shared", "2", first_op_id="triple", first_fn=_triple)

    async with Host([wf_v1], storage=mem) as host_a:
        await host_a.register(wf_v2)
        inv_a = await host_a.create_invocation("shared", version="1", input=5)
        res_a = await host_a.run(inv_a)
        assert dict(res_a.outputs) == {"finish": 11}
        # Phase 4.1.2 persists Invocation records; Phase 5 events remain empty.
        assert [s.invocation_id for s in (await mem.list_invocations()).items] == [
            inv_a
        ]
        assert await mem.list_runtime_events(inv_a) == []
        assert await mem.list_user_events(inv_a) == []

    saved_v1_before = await mem.get_workflow("shared", "1")
    assert saved_v1_before is not None
    orig_created_at = saved_v1_before.created_at

    # Host B starts empty with the same MemoryStorage.
    async with Host(storage=mem) as host_b:
        hist_page = await host_b.list_workflows()
        assert [(w.workflow_id, w.version, w.runnable) for w in hist_page.items] == [
            ("shared", "1", False),
            ("shared", "2", False),
        ]
        assert (await host_b.list_workflows(runnable=True)).items == []
        assert len((await host_b.list_workflows(runnable=False)).items) == 2

        # Historical metadata is readable and projections work, without registering it.
        hist_meta = await host_b.get_workflow_metadata("shared", "1")
        assert workflow_graph(hist_meta)["nodes"][0]["operator_id"] == "double"
        assert get_entry_input(hist_meta)["schema"] == {"type": "integer"}
        with pytest.raises(WorkflowNotFoundError):
            await host_b.create_invocation("shared", version="1", input=5)
        assert [w.runnable for w in (await host_b.list_workflows()).items] == [
            False,
            False,
        ]

        # Re-registering identical v1 in Host B is idempotent and preserves created_at.
        await asyncio.sleep(0.002)
        assert await host_b.register(wf_v1) is None
        saved_v1_after = await mem.get_workflow("shared", "1")
        assert saved_v1_after is not None
        assert saved_v1_after.created_at == orig_created_at

        merged_page = await host_b.list_workflows()
        assert [(w.workflow_id, w.version, w.runnable) for w in merged_page.items] == [
            ("shared", "1", True),
            ("shared", "2", False),
        ]
        # Omitted version on create_invocation resolves across local only -> v1!
        inv_b = await host_b.create_invocation("shared", input=5)
        assert dict((await host_b.run(inv_b)).outputs) == {"finish": 11}
        # Omitted version on get_workflow_metadata sees {1, 2} -> AmbiguousWorkflowVersionError!
        with pytest.raises(AmbiguousWorkflowVersionError) as amb_exc:
            await host_b.get_workflow_metadata("shared")
        assert amb_exc.value.versions == ("1", "2")

        # Structurally conflicting v2 registration raises StorageConflictError and stays unpublished.
        wf_v2_conflict = _make_workflow(
            "shared", "2", first_op_id="changed-op", first_fn=_inc
        )
        with pytest.raises(StorageConflictError):
            await host_b.register(wf_v2_conflict)

        with pytest.raises(WorkflowNotFoundError):
            await host_b.create_invocation("shared", version="2", input=5)
        assert [
            (w.version, w.runnable) for w in (await host_b.list_workflows()).items
        ] == [("1", True), ("2", False)]
        assert (
            get_definition(
                await host_b.get_workflow_metadata("shared", "2"), "node", "start"
            )["operator_id"]
            == "triple"
        )


# ---------------------------------------------------------------------------
# 5. Controllable async Storage: unpublished window, concurrent same-key,
#    close during write, dynamic failure isolation, and initial batch retry
# ---------------------------------------------------------------------------


async def test_pending_registration_isolation_concurrency_and_close_race() -> None:
    ctrl = _ControllableStorage()
    save_entered = asyncio.Event()
    save_release = asyncio.Event()

    async def _gate_after_inner_write(record: WorkflowRecord) -> None:
        if record.workflow_id == "staged":
            save_entered.set()
            await save_release.wait()

    ctrl.after_save_workflow = _gate_after_inner_write

    async with Host([_make_workflow("existing", "1")], storage=ctrl) as host:
        reg_task = asyncio.create_task(host.register(_make_workflow("staged", "1")))
        await asyncio.wait_for(save_entered.wait(), TEST_TIMEOUT)

        # Even though underlying storage already received the record before after_save_workflow
        # returned, Host has NOT published it yet: cannot execute and must NOT be runnable=True!
        with pytest.raises(WorkflowNotFoundError):
            await host.create_invocation("staged", version="1", input=1)
        during_list = await host.list_workflows()
        assert [(w.workflow_id, w.version, w.runnable) for w in during_list.items] == [
            ("existing", "1", True),
            ("staged", "1", False),
        ]
        assert [
            w.workflow_id for w in (await host.list_workflows(runnable=True)).items
        ] == ["existing"]

        # Concurrent registration of the same key fails immediately.
        with pytest.raises(WorkflowAlreadyRegisteredError):
            await host.register(_make_workflow("staged", "1"))

        save_release.set()
        assert await asyncio.wait_for(reg_task, TEST_TIMEOUT) is None

        # Now published and runnable!
        after_list = await host.list_workflows()
        assert [(w.workflow_id, w.version, w.runnable) for w in after_list.items] == [
            ("existing", "1", True),
            ("staged", "1", True),
        ]
        res = await host.run(
            await host.create_invocation("staged", version="1", input=3)
        )
        assert dict(res.outputs) == {"finish": 7}

    # Close starting while dynamic register() is awaiting save_workflow must forbid publication.
    close_ctrl = _ControllableStorage()
    reg_entered = asyncio.Event()
    reg_release = asyncio.Event()

    async def _block_before_write(_record: WorkflowRecord) -> None:
        reg_entered.set()
        await reg_release.wait()

    close_ctrl.before_save_workflow = _block_before_write
    host2 = Host(storage=close_ctrl)
    await host2.start()

    closing_reg = asyncio.create_task(host2.register(_make_workflow("late", "1")))
    await asyncio.wait_for(reg_entered.wait(), TEST_TIMEOUT)
    await host2.close()
    assert host2.closed

    reg_release.set()
    with pytest.raises(HostStateError):
        await asyncio.wait_for(closing_reg, TEST_TIMEOUT)
    assert host2._registry.keys_snapshot() == set()

    # Close starting while start() is awaiting save_workflow must also forbid publication.
    start_ctrl = _ControllableStorage()
    start_entered = asyncio.Event()
    start_release = asyncio.Event()

    async def _block_start(_record: WorkflowRecord) -> None:
        start_entered.set()
        await start_release.wait()

    start_ctrl.before_save_workflow = _block_start
    host3 = Host([_make_workflow("boot", "1")], storage=start_ctrl)
    start_task = asyncio.create_task(host3.start())
    await asyncio.wait_for(start_entered.wait(), TEST_TIMEOUT)
    await host3.close()
    assert host3.closed

    start_release.set()
    with pytest.raises(HostStateError):
        await asyncio.wait_for(start_task, TEST_TIMEOUT)
    assert not host3.started
    assert host3._registry.keys_snapshot() == set()


async def test_dynamic_and_initial_batch_storage_failures_and_idempotent_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Local compile error or same-batch duplicate in start() never touches Storage.
    untouched = _ControllableStorage()
    broken = Workflow(
        id="broken",
        nodes=(Node("a", Operator("d", _double)), Node("b", Operator("i", _inc))),
        edges=(Edge("loop", "b", "b"),),
        version="1",
    )
    bad_host = Host([_make_workflow("ok", "1"), broken], storage=untouched)
    with pytest.raises(WorkflowCompileError):
        await bad_host.start()
    assert untouched.calls == []

    dup_host = Host(
        [_make_workflow("dup", "1"), _make_workflow("dup", "1", first_fn=_triple)],
        storage=untouched,
    )
    with pytest.raises(WorkflowAlreadyRegisteredError):
        await dup_host.start()
    assert untouched.calls == []

    # 2. Initial batch mid-way save_workflow failure + idempotent start() retry.
    batch_ctrl = _ControllableStorage()
    fail_second = True

    def _fail_on_w2(record: WorkflowRecord) -> None:
        if fail_second and record.workflow_id == "w2":
            raise StorageError("transient write outage")

    batch_ctrl.before_save_workflow = _fail_on_w2
    retry_host = Host(
        [_make_workflow("w1", "1"), _make_workflow("w2", "1")],
        storage=batch_ctrl,
    )

    with pytest.raises(StorageError, match="transient write outage"):
        await retry_host.start()
    assert not retry_host.started
    assert not retry_host.running
    assert retry_host._registry.keys_snapshot() == set()

    # w1 was persisted in Storage; w2 failed before write.
    w1_saved = await batch_ctrl.inner.get_workflow("w1", "1")
    assert w1_saved is not None
    w1_created_at = w1_saved.created_at
    assert await batch_ctrl.inner.get_workflow("w2", "1") is None

    # Retry start(): prepared batch is reused without recompiling, w1 save is idempotent!
    fail_second = False

    def _forbid_recompile(_self: WorkflowCompiler, _wf: Workflow) -> WorkflowIR:
        raise AssertionError("Retry start() must reuse already-compiled IR batch")

    monkeypatch.setattr(WorkflowCompiler, "compile", _forbid_recompile)

    await retry_host.start()
    monkeypatch.undo()
    assert retry_host.started and retry_host.running
    w1_after_retry = await batch_ctrl.inner.get_workflow("w1", "1")
    assert w1_after_retry is not None
    assert w1_after_retry.created_at == w1_created_at

    assert [
        (w.workflow_id, w.runnable) for w in (await retry_host.list_workflows()).items
    ] == [("w1", True), ("w2", True)]

    # 3. Dynamic register() storage failure leaves existing entries intact and cleans up pending key.
    dyn_fail = True

    def _fail_on_w3(record: WorkflowRecord) -> None:
        if dyn_fail and record.workflow_id == "w3":
            raise StorageError("w3 write failed")

    batch_ctrl.before_save_workflow = _fail_on_w3
    with pytest.raises(StorageError, match="w3 write failed"):
        await retry_host.register(_make_workflow("w3", "1"))

    assert [w.workflow_id for w in (await retry_host.list_workflows()).items] == [
        "w1",
        "w2",
    ]
    assert dict(
        (
            await retry_host.run(
                await retry_host.create_invocation("w1", version="1", input=2)
            )
        ).outputs
    ) == {"finish": 5}

    dyn_fail = False
    assert await retry_host.register(_make_workflow("w3", "1")) is None
    assert [w.workflow_id for w in (await retry_host.list_workflows()).items] == [
        "w1",
        "w2",
        "w3",
    ]
    await retry_host.close()


# ---------------------------------------------------------------------------
# 6. Version resolution matrix (§3.2 table), metadata detachment, local hit
#    without Storage read, and Storage read error propagation
# ---------------------------------------------------------------------------


async def test_version_resolution_matrix_detachment_and_error_propagation() -> None:
    # Row 1: Local v1 | History v1 -> metadata: v1, create_invocation: v1
    ctrl1 = _ControllableStorage()
    async with Host([_make_workflow("m", "1")], storage=ctrl1) as h1:
        ctrl1.calls.clear()
        meta = await h1.get_workflow_metadata("m")
        assert meta["version"] == "1"
        # Metadata returned from local without calling storage.get_workflow!
        assert not any(name == "get_workflow" for name, _ in ctrl1.calls)
        inv = await h1.create_invocation("m", input=4)
        assert (await h1.get_invocation(inv)).workflow_version == "1"

        # Explicit version hit in local makes ZERO storage calls even if storage fails!
        ctrl1.calls.clear()
        ctrl1.get_workflow_error = StorageError("must not touch storage on local hit")
        explicit_local = await h1.get_workflow_metadata("m", "1")
        assert explicit_local["version"] == "1"
        assert ctrl1.calls == []
        ctrl1.get_workflow_error = None

    # Row 2: Local v2 | History v1, v2 -> metadata: Ambiguous, create_invocation: v2
    mem2 = MemoryStorage()
    async with Host(
        [
            _make_workflow("m", "1", first_fn=_double),
            _make_workflow("m", "2", first_fn=_triple),
        ],
        storage=mem2,
    ):
        pass
    async with Host([_make_workflow("m", "2", first_fn=_triple)], storage=mem2) as h2:
        with pytest.raises(AmbiguousWorkflowVersionError) as amb2:
            await h2.get_workflow_metadata("m")
        assert amb2.value.workflow_id == "m"
        assert amb2.value.versions == ("1", "2")

        inv2 = await h2.create_invocation("m", input=4)
        assert (await h2.get_invocation(inv2)).workflow_version == "2"
        assert dict((await h2.run(inv2)).outputs) == {"finish": 13}

    # Row 3: Local none | History v1 -> metadata: v1, create_invocation: NotFound
    mem3 = MemoryStorage()
    async with Host([_make_workflow("m", "1")], storage=mem3):
        pass
    ctrl3 = _ControllableStorage(mem3)
    async with Host(storage=ctrl3) as h3:
        meta3 = await h3.get_workflow_metadata("m")
        assert meta3["version"] == "1"
        assert workflow_summary(meta3)["workflow_id"] == "m"
        with pytest.raises(WorkflowNotFoundError):
            await h3.create_invocation("m", input=4)
        with pytest.raises(WorkflowNotFoundError):
            await h3.get_workflow_metadata("m", "missing")
        with pytest.raises(WorkflowNotFoundError):
            await h3.get_workflow_metadata("unknown")

        # Mutating returned historical metadata never pollutes Storage or subsequent reads.
        meta3["nodes"].clear()
        meta3["entry_node_ids"].append("corrupted")
        fresh3 = await h3.get_workflow_metadata("m", "1")
        assert len(fresh3["nodes"]) == 2
        assert fresh3["entry_node_ids"] == ["start"]

        # Storage errors propagate directly and are never disguised as NotFound or empty Page.
        ctrl3.get_workflow_error = StorageError("backend get boom")
        with pytest.raises(StorageError, match="backend get boom"):
            await h3.get_workflow_metadata("m", "1")
        ctrl3.get_workflow_error = None

        ctrl3.list_workflows_error = StorageError("backend list boom")
        with pytest.raises(StorageError, match="backend list boom"):
            await h3.get_workflow_metadata("m")
        with pytest.raises(StorageError, match="backend list boom"):
            await h3.list_workflows()

    # Row 4: Local v1, v2 | History none -> metadata: Ambiguous, create_invocation: Ambiguous
    async with Host([_make_workflow("m", "1"), _make_workflow("m", "2")]) as h4:
        with pytest.raises(AmbiguousWorkflowVersionError) as amb_meta:
            await h4.get_workflow_metadata("m")
        assert amb_meta.value.versions == ("1", "2")
        with pytest.raises(AmbiguousWorkflowVersionError) as amb_inv:
            await h4.create_invocation("m", input=1)
        assert amb_inv.value.versions == ("1", "2")

        # Mutating local-sourced metadata also never pollutes internal registry.
        m_local = await h4.get_workflow_metadata("m", "1")
        m_local["edges"].clear()
        assert len((await h4.get_workflow_metadata("m", "1"))["edges"]) == 1


# ---------------------------------------------------------------------------
# 7. Merged cursor pagination: cross-page dedup, filter backfill, forward
#    insertions, exact last page, cursor validation, and lazy summary loading
# ---------------------------------------------------------------------------


async def test_list_workflows_merged_pagination_dedup_backfill_and_no_full_graph_load() -> (
    None
):
    mem = MemoryStorage()
    # Seed historical workflows: a:1, b:1, b:2, c:1, d:1, e:1, f:1
    async with Host(
        [
            _make_workflow("a", "1"),
            _make_workflow("b", "1"),
            _make_workflow("b", "2"),
            _make_workflow("c", "1"),
            _make_workflow("d", "1"),
            _make_workflow("e", "1"),
            _make_workflow("f", "1"),
        ],
        storage=mem,
    ):
        pass

    ctrl = _ControllableStorage(mem)
    # Current Host registers overlapping (b:1, d:1) plus local-only (b:3, d:2, g:1).
    async with Host(
        [
            _make_workflow("b", "1"),
            _make_workflow("b", "3"),
            _make_workflow("d", "1"),
            _make_workflow("d", "2"),
            _make_workflow("g", "1"),
        ],
        storage=ctrl,
    ) as host:
        ctrl.calls.clear()

        # 1. Full merged pagination with limit=3 (total 10 unique items -> pages of 3, 3, 3, 1).
        collected: list[tuple[str, str, bool]] = []
        page_sizes: list[int] = []
        cursor: str | None = None
        while True:
            page = await host.list_workflows(limit=3, cursor=cursor)
            page_sizes.append(len(page.items))
            collected.extend((w.workflow_id, w.version, w.runnable) for w in page.items)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor

        assert page_sizes == [3, 3, 3, 1]
        assert collected == [
            ("a", "1", False),
            ("b", "1", True),
            ("b", "2", False),
            ("b", "3", True),
            ("c", "1", False),
            ("d", "1", True),
            ("d", "2", True),
            ("e", "1", False),
            ("f", "1", False),
            ("g", "1", True),
        ]
        # list_workflows NEVER calls get_workflow!
        assert not any(name == "get_workflow" for name, _ in ctrl.calls)

        # Exact multiple of limit (10 items with limit=5 -> 2 pages of [5, 5], 2nd has next_cursor=None).
        p5_1 = await host.list_workflows(limit=5)
        assert len(p5_1.items) == 5 and p5_1.next_cursor is not None
        p5_2 = await host.list_workflows(limit=5, cursor=p5_1.next_cursor)
        assert len(p5_2.items) == 5 and p5_2.next_cursor is None

        # 2. runnable=False backfills across deduplicated items (b:1 and d:1 are local, so skipped!).
        ctrl.calls.clear()
        hist_only: list[tuple[str, str, bool]] = []
        h_sizes: list[int] = []
        cursor = None
        while True:
            page = await host.list_workflows(runnable=False, limit=2, cursor=cursor)
            h_sizes.append(len(page.items))
            hist_only.extend((w.workflow_id, w.version, w.runnable) for w in page.items)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor

        # 5 history-only items: a:1, b:2, c:1, e:1, f:1 -> page sizes MUST be [2, 2, 1] (backfilled!).
        assert h_sizes == [2, 2, 1]
        assert hist_only == [
            ("a", "1", False),
            ("b", "2", False),
            ("c", "1", False),
            ("e", "1", False),
            ("f", "1", False),
        ]
        assert not any(name == "get_workflow" for name, _ in ctrl.calls)

        # 3. runnable=True uses local registry only and makes ZERO storage calls!
        ctrl.calls.clear()
        r_true = await host.list_workflows(runnable=True, limit=2)
        assert [(w.workflow_id, w.version, w.runnable) for w in r_true.items] == [
            ("b", "1", True),
            ("b", "3", True),
        ]
        assert r_true.next_cursor is not None
        assert ctrl.calls == []

        # 4. Exact workflow_id filter (and combined with runnable).
        b_all = await host.list_workflows(workflow_id="b")
        assert [(w.version, w.runnable) for w in b_all.items] == [
            ("1", True),
            ("2", False),
            ("3", True),
        ]
        assert b_all.next_cursor is None
        assert (await host.list_workflows(workflow_id="b-prefix")).items == []
        b_hist = await host.list_workflows(workflow_id="b", runnable=False)
        assert [(w.version, w.runnable) for w in b_hist.items] == [("2", False)]

        # 5. Cursor validation & filter mismatch errors.
        with pytest.raises(ValueError):
            await host.list_workflows(limit=0)
        with pytest.raises(ValueError):
            await host.list_workflows(limit=True)
        with pytest.raises(ValueError):
            await host.list_workflows(workflow_id="")
        with pytest.raises(InvalidCursorError):
            await host.list_workflows(cursor="not-a-valid-cursor")
        raw_storage_page = await mem.list_workflows(limit=1)
        assert raw_storage_page.next_cursor is not None
        with pytest.raises(InvalidCursorError):
            await host.list_workflows(cursor=raw_storage_page.next_cursor)
        with pytest.raises(InvalidCursorError):
            await host.list_workflows(workflow_id="b", cursor=p5_1.next_cursor)
        with pytest.raises(InvalidCursorError):
            await host.list_workflows(runnable=True, cursor=p5_1.next_cursor)


async def test_list_workflows_forward_insertion_stability_and_lazy_paging() -> None:
    # 1. Lazy paging: 30 historical items with limit=3 must NOT preload all 30 items.
    mem_many = MemoryStorage()
    for idx in range(30):
        await mem_many.save_workflow(
            WorkflowRecord.from_ir(
                WorkflowCompiler().compile(_make_workflow(f"wf-{idx:02d}", "1"))
            )
        )
    ctrl_many = _ControllableStorage(mem_many)
    async with Host(storage=ctrl_many) as host_many:
        ctrl_many.calls.clear()
        first_page = await host_many.list_workflows(limit=3)
        assert [w.workflow_id for w in first_page.items] == [
            "wf-00",
            "wf-01",
            "wf-02",
        ]
        assert first_page.next_cursor is not None
        # At most 2 small summary pages read (page + peek), never preloading all 10 pages, 0 get_workflow.
        assert len(ctrl_many.calls) <= 2
        assert all(name == "list_workflows" for name, _ in ctrl_many.calls)

    # 2. Forward insertion stability AND mid-deduplication concurrent insertion stability.
    # Local has ("b", "1"), ("c", "1"), ("e", "1"); Storage has ("b", "1"), ("e", "1"), ("f", "1").
    mem_race = MemoryStorage()
    for wid in ("b", "e", "f"):
        await mem_race.save_workflow(
            WorkflowRecord.from_ir(WorkflowCompiler().compile(_make_workflow(wid, "1")))
        )

    async with Host(
        [_make_workflow("b", "1"), _make_workflow("c", "1"), _make_workflow("e", "1")],
        storage=mem_race,
    ) as host_race:
        # Page 1 (limit=1) returns ("b", "1") while Storage peeked past deduplicated ("e", "1") to ("f", "1").
        p1 = await host_race.list_workflows(limit=1)
        assert [(w.workflow_id, w.runnable) for w in p1.items] == [("b", True)]
        assert p1.next_cursor is not None

        # Before Page 2:
        # - Forward insert ("a-hist", "1") into Storage (< cursor ("b", "1")) -> must NOT repeat!
        # - Forward register ("a-local", "1") locally (< cursor ("b", "1")) -> must NOT repeat!
        # - Insert ("d-between", "1") into Storage (> cursor ("b", "1"), < deduplicated ("e", "1")) -> MUST appear!
        await mem_race.save_workflow(
            WorkflowRecord.from_ir(
                WorkflowCompiler().compile(_make_workflow("a-hist", "1"))
            )
        )
        await host_race.register(_make_workflow("a-local", "1"))
        await mem_race.save_workflow(
            WorkflowRecord.from_ir(
                WorkflowCompiler().compile(_make_workflow("d-between", "1"))
            )
        )

        rest: list[tuple[str, bool]] = []
        cur = p1.next_cursor
        while cur is not None:
            nxt = await host_race.list_workflows(limit=1, cursor=cur)
            rest.extend((w.workflow_id, w.runnable) for w in nxt.items)
            cur = nxt.next_cursor

        assert rest == [
            ("c", True),
            ("d-between", False),
            ("e", True),
            ("f", False),
        ]


async def test_r1_overlapping_local_and_storage_pagination_is_linear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 regression (PHASE4.1.1-REVIEW.md): overlapping merge must not re-scan Storage."""
    from autoagent.host.registry import _WorkflowRegistry

    def _forbid_keys_snapshot(_self: _WorkflowRegistry) -> set[tuple[str, str]]:
        raise AssertionError("list_workflows must not copy all local keys")

    monkeypatch.setattr(_WorkflowRegistry, "keys_snapshot", _forbid_keys_snapshot)

    # 1. Exact R1 reproduction: w000..w099 registered on Host with Storage enabled (100% overlap).
    ctrl = _ControllableStorage()
    initial = [_make_workflow(f"w{idx:03d}", "1") for idx in range(100)]
    async with Host(initial, storage=ctrl) as host:
        ctrl.calls.clear()

        first_page = await host.list_workflows(limit=5)
        assert [(w.workflow_id, w.runnable) for w in first_page.items] == [
            (f"w{idx:03d}", True) for idx in range(5)
        ]
        assert first_page.next_cursor is not None
        first_page_calls = len(ctrl.calls)
        assert 1 <= first_page_calls <= 2

        all_items = list(first_page.items)
        cur: str | None = first_page.next_cursor
        pages = 1
        while cur is not None:
            page = await host.list_workflows(limit=5, cursor=cur)
            all_items.extend(page.items)
            cur = page.next_cursor
            pages += 1

        assert pages == 20
        assert [(w.workflow_id, w.runnable) for w in all_items] == [
            (f"w{idx:03d}", True) for idx in range(100)
        ]
        # Linear O(pages) Storage reads (20..21 calls, down from quadratic 210 calls).
        assert len(ctrl.calls) <= pages + 1
        assert all(name == "list_workflows" for name, _ in ctrl.calls)

    # 2. Long overlapping prefix (w000..w049), followed by history-only items (w050..w056),
    #    followed by overlapping tail (w057..w064) and local-only tail (w065..w069).
    mem_mixed = MemoryStorage()
    async with Host(
        [_make_workflow(f"w{idx:03d}", "1") for idx in range(65)],
        storage=mem_mixed,
    ):
        pass

    ctrl_mixed = _ControllableStorage(mem_mixed)
    local_mixed = [
        _make_workflow(f"w{idx:03d}", "1") for idx in [*range(50), *range(57, 70)]
    ]
    async with Host(local_mixed, storage=ctrl_mixed) as host_mixed:
        ctrl_mixed.calls.clear()

        p1 = await host_mixed.list_workflows(limit=5)
        assert len(ctrl_mixed.calls) <= 2

        merged: list[tuple[str, bool]] = [(w.workflow_id, w.runnable) for w in p1.items]
        cur = p1.next_cursor
        page_count = 1
        while cur is not None:
            nxt = await host_mixed.list_workflows(limit=5, cursor=cur)
            merged.extend((w.workflow_id, w.runnable) for w in nxt.items)
            cur = nxt.next_cursor
            page_count += 1

        expected = [(f"w{idx:03d}", idx < 50 or idx >= 57) for idx in range(70)]
        assert page_count == 14
        assert merged == expected
        assert len(ctrl_mixed.calls) <= page_count + 1


async def test_r2_concurrent_register_and_close_during_list_workflows() -> None:
    """R2 regression (PHASE4.1.2-REVIEW.md): no index shift, duplication, or IndexError across await."""
    gate_in = asyncio.Event()
    gate_out = asyncio.Event()
    block_enabled = True

    class _GatedWorkflowStorage(MemoryStorage):
        async def list_workflows(
            self,
            *,
            workflow_id: str | None = None,
            limit: int = 50,
            cursor: str | None = None,
        ) -> Page[WorkflowSummary]:
            if block_enabled and not gate_out.is_set():
                gate_in.set()
                await gate_out.wait()
            return await super().list_workflows(
                workflow_id=workflow_id, limit=limit, cursor=cursor
            )

    # 1. Concurrent register("a") while first storage.list_workflows is suspended.
    mem1 = _GatedWorkflowStorage()
    async with Host(
        [_make_workflow("b", "1"), _make_workflow("c", "1")],
        storage=mem1,
    ) as host1:
        list_task = asyncio.create_task(host1.list_workflows())
        await asyncio.wait_for(gate_in.wait(), TEST_TIMEOUT)
        await host1.register(_make_workflow("a", "1"))
        gate_out.set()
        page = await asyncio.wait_for(list_task, TEST_TIMEOUT)
        assert [(w.workflow_id, w.runnable) for w in page.items] == [
            ("a", True),
            ("b", True),
            ("c", True),
        ]

        # 2. Concurrent register("a0") before cursor while page 2 is suspended.
        block_enabled = False
        p1 = await host1.list_workflows(limit=2)
        assert [(w.workflow_id, w.runnable) for w in p1.items] == [
            ("a", True),
            ("b", True),
        ]
        assert p1.next_cursor is not None
        gate_in.clear()
        gate_out.clear()
        block_enabled = True
        p2_task = asyncio.create_task(
            host1.list_workflows(limit=2, cursor=p1.next_cursor)
        )
        await asyncio.wait_for(gate_in.wait(), TEST_TIMEOUT)
        await host1.register(_make_workflow("a0", "1"))
        gate_out.set()
        p2 = await asyncio.wait_for(p2_task, TEST_TIMEOUT)
        assert [(w.workflow_id, w.runnable) for w in p2.items] == [("c", True)]
        assert p2.next_cursor is None

    # 3. Concurrent close() while storage.list_workflows is suspended raises HostStateError.
    gate_in.clear()
    gate_out.clear()
    block_enabled = True
    mem2 = _GatedWorkflowStorage()
    host2 = Host([_make_workflow("b", "1"), _make_workflow("c", "1")], storage=mem2)
    await host2.start()
    close_race_task = asyncio.create_task(host2.list_workflows())
    await asyncio.wait_for(gate_in.wait(), TEST_TIMEOUT)
    await host2.close()
    gate_out.set()
    with pytest.raises(HostStateError):
        await asyncio.wait_for(close_race_task, TEST_TIMEOUT)
