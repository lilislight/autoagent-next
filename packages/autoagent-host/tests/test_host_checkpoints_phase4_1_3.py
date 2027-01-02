"""Phase 4.1.3 tests for Host checkpointing, unload/load residency, and progress_version."""

from __future__ import annotations

import asyncio
import gc
import threading
import weakref
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pytest

from autoagent.core import (
    CheckpointError,
    ContextPatch,
    ContractError,
    Edge,
    InvocationControlError,
    InvocationStatus,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeAPI,
    Suspension,
    Workflow,
)
from autoagent.host import (
    CheckpointConflictError,
    CheckpointNotFoundError,
    CheckpointRecord,
    CheckpointSummary,
    Codec,
    CodecError,
    DefaultCodec,
    Host,
    HostError,
    HostStateError,
    InvocationAlreadyExistsError,
    InvocationNotFoundError,
    InvocationRecord,
    InvocationSummary,
    InvocationUpdate,
    MemoryStorage,
    Page,
    RuntimeEventRecord,
    StorageConflictError,
    StorageError,
    StorageNotConfiguredError,
    StorageOptions,
    UserEventRecord,
    WorkflowNotFoundError,
    WorkflowRecord,
    WorkflowSummary,
)

TEST_TIMEOUT = 5.0


class _TrackableService:
    """Runtime dependency injectable via bindings and trackable via weakref."""

    def __init__(self, factor: int, tag: str = "svc") -> None:
        self.factor = factor
        self.tag = tag
        self.calls: list[Any] = []


class _TrackablePayload:
    """Unserializable native runtime object (no to_dict/from_dict) for weakref & no-codec tests."""

    def __init__(self, value: Any) -> None:
        self.value = value


@dataclass
class _StepNote:
    """Locatable module-level dataclass for strict checkpoint encoding tests."""

    label: str
    items: list[str]


class _CountingCodec:
    """Codec spy recording encode/decode/json_view calls and optionally injecting failures."""

    def __init__(
        self,
        inner: Codec | None = None,
        *,
        fail_all: bool = False,
        fail_strict_encode: bool = False,
        fail_decode: bool = False,
    ) -> None:
        self._inner: Codec = DefaultCodec() if inner is None else inner
        self.fail_all = fail_all
        self.fail_strict_encode = fail_strict_encode
        self.fail_decode = fail_decode
        self.encode_calls = 0
        self.strict_encode_calls = 0
        self.decode_calls = 0
        self.json_view_calls = 0

    def encode(self, value: Any, *, strict: bool = False) -> Any:
        self.encode_calls += 1
        if strict:
            self.strict_encode_calls += 1
        if self.fail_all:
            raise AssertionError("Codec.encode must not be called in this path.")
        if strict and self.fail_strict_encode:
            raise CodecError("Injected strict Codec.encode failure.")
        return self._inner.encode(value, strict=strict)

    def decode(self, value: Any, as_type: Any = None) -> Any:
        self.decode_calls += 1
        if self.fail_all:
            raise AssertionError("Codec.decode must not be called in this path.")
        if self.fail_decode:
            raise CodecError("Injected Codec.decode failure.")
        return self._inner.decode(value, as_type=as_type)

    def json_view(self, value: Any) -> Any:
        self.json_view_calls += 1
        if self.fail_all:
            raise AssertionError("Codec.json_view must not be called in this path.")
        return self._inner.json_view(value)


class _ControllableStorage:
    """Storage proxy supporting call counting, targeted fault injection, and async gates."""

    def __init__(self, inner: MemoryStorage | None = None) -> None:
        self.inner = MemoryStorage() if inner is None else inner
        self.create_invocation_calls = 0
        self.update_invocation_calls = 0
        self.save_checkpoint_calls = 0
        self.get_checkpoint_calls = 0
        self.get_invocation_calls = 0

        self.fail_update_invocation = False
        self.fail_next_update_count = 0
        self.fail_save_checkpoint = False
        self.fail_get_checkpoint = False
        self.fail_get_invocation = False

        self.update_entered: asyncio.Event | None = None
        self.update_release: asyncio.Event | None = None
        self.save_cp_target_id: str | None = None
        self.save_cp_entered: asyncio.Event | None = None
        self.save_cp_release: asyncio.Event | None = None
        self.get_inv_entered: asyncio.Event | None = None
        self.get_inv_release: asyncio.Event | None = None

    async def save_workflow(self, record: WorkflowRecord) -> None:
        await self.inner.save_workflow(record)

    async def get_workflow(
        self, workflow_id: str, version: str
    ) -> WorkflowRecord | None:
        return await self.inner.get_workflow(workflow_id, version)

    async def list_workflows(
        self,
        *,
        workflow_id: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[WorkflowSummary]:
        return await self.inner.list_workflows(
            workflow_id=workflow_id, limit=limit, cursor=cursor
        )

    async def create_invocation(self, record: InvocationRecord) -> None:
        self.create_invocation_calls += 1
        await self.inner.create_invocation(record)

    async def update_invocation(
        self, invocation_id: str, update: InvocationUpdate
    ) -> None:
        self.update_invocation_calls += 1
        if self.update_entered is not None:
            self.update_entered.set()
        if self.update_release is not None:
            await self.update_release.wait()
        if self.fail_update_invocation or self.fail_next_update_count > 0:
            if self.fail_next_update_count > 0:
                self.fail_next_update_count -= 1
            raise StorageError("Injected update_invocation failure.")
        await self.inner.update_invocation(invocation_id, update)

    async def get_invocation(self, invocation_id: str) -> InvocationRecord | None:
        self.get_invocation_calls += 1
        if self.get_inv_entered is not None:
            self.get_inv_entered.set()
        if self.get_inv_release is not None:
            await self.get_inv_release.wait()
        if self.fail_get_invocation:
            raise StorageError("Injected get_invocation failure.")
        return await self.inner.get_invocation(invocation_id)

    async def list_invocations(
        self,
        *,
        workflow_id: str | None = None,
        status: InvocationStatus | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[InvocationSummary]:
        return await self.inner.list_invocations(
            workflow_id=workflow_id, status=status, limit=limit, cursor=cursor
        )

    async def save_checkpoint(self, record: CheckpointRecord) -> None:
        self.save_checkpoint_calls += 1
        if (
            self.save_cp_target_id is None
            or record.invocation_id == self.save_cp_target_id
        ):
            if self.save_cp_entered is not None:
                self.save_cp_entered.set()
            if self.save_cp_release is not None:
                await self.save_cp_release.wait()
        if self.fail_save_checkpoint:
            raise StorageError("Injected save_checkpoint failure.")
        await self.inner.save_checkpoint(record)

    async def get_checkpoint(self, checkpoint_id: str) -> CheckpointRecord | None:
        self.get_checkpoint_calls += 1
        if self.fail_get_checkpoint:
            raise StorageError("Injected get_checkpoint failure.")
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


def _make_shared_list_workflow(
    workflow_id: str = "shared-wf",
    version: str = "1.0",
) -> Workflow:
    """Workflow suspending with shared list across input, context['history'], and output."""

    def start(items: list[Any]) -> list[Any] | Suspension:
        api = RuntimeAPI.current()
        svc: _TrackableService = api.bindings["svc"]
        prefix = api.bindings.get("prefix", "p")
        svc.calls.append(("start", list(items)))
        items.append(f"{prefix}:before:{svc.factor}")
        return api.suspend(
            request={"stage": 1, "tag": svc.tag},
            output=items,
        )

    def cont(items: list[Any], answer: str) -> list[Any]:
        api = RuntimeAPI.current()
        svc: _TrackableService = api.bindings["svc"]
        prefix = api.bindings.get("prefix", "p")
        svc.calls.append(("cont", answer))
        items.append(f"{prefix}:after:{answer}:{svc.factor}")
        return items

    return Workflow(
        id=workflow_id,
        version=version,
        nodes=(
            Node(
                "step",
                Operator("shared_op", start, continuations={"cont": cont}),
            ),
        ),
        edges=(),
    )


def _make_two_branch_suspend_workflow(
    workflow_id: str = "dual-susp",
    version: str = "1.0",
) -> Workflow:
    """Workflow producing two concurrent suspensions at one stable boundary."""

    def ask_a(x: int) -> int | Suspension:
        return RuntimeAPI.current().suspend(request={"branch": "a", "x": x}, output=x)

    def cont_a(x: int, resp: int) -> int:
        return x + resp

    def ask_b(x: int) -> int | Suspension:
        return RuntimeAPI.current().suspend(request={"branch": "b", "x": x}, output=x)

    def cont_b(x: int, resp: int) -> int:
        return x * resp

    return Workflow(
        id=workflow_id,
        version=version,
        nodes=(
            Node("seed", Operator("seed_op", lambda x: x)),
            Node("a", Operator("op_a", ask_a, continuations={"ca": cont_a})),
            Node("b", Operator("op_b", ask_b, continuations={"cb": cont_b})),
        ),
        edges=(
            Edge("e_a", "seed", "a"),
            Edge("e_b", "seed", "b"),
        ),
    )


# ---------------------------------------------------------------------------
# 1. Lifecycle, loop ownership, storage capability & load parameter modes
# ---------------------------------------------------------------------------


async def test_phase4_1_3_lifecycle_loop_storage_capability_and_load_modes() -> None:
    wf = _make_shared_list_workflow()
    unstarted = Host([wf])

    for coro_fn in (
        lambda: unstarted.checkpoint("x"),
        lambda: unstarted.save_checkpoint("x"),
        lambda: unstarted.list_checkpoints("x"),
        lambda: unstarted.get_checkpoint("cp"),
        lambda: unstarted.unload("x"),
        lambda: unstarted.load({}),
    ):
        with pytest.raises(HostStateError, match="not started"):
            await coro_fn()

    # No-Storage capability checks & load argument mode checks.
    async with Host([wf], bindings={"svc": _TrackableService(2)}) as host_no_store:
        inv_id = await host_no_store.create_invocation(
            "shared-wf",
            invocation_id="no-store-1",
            input=[],
        )

        # Cross-thread loop ownership check on all 6 methods.
        thread_errors: list[BaseException] = []

        def _wrong_loop_calls() -> None:
            async def _probe() -> None:
                for call in (
                    lambda: host_no_store.checkpoint(inv_id),
                    lambda: host_no_store.save_checkpoint(inv_id),
                    lambda: host_no_store.list_checkpoints(inv_id),
                    lambda: host_no_store.get_checkpoint("cp"),
                    lambda: host_no_store.unload(inv_id),
                    lambda: host_no_store.load({}),
                ):
                    try:
                        await call()
                    except BaseException as exc:  # noqa: BLE001
                        thread_errors.append(exc)

            asyncio.run(_probe())

        worker = threading.Thread(target=_wrong_loop_calls)
        worker.start()
        worker.join()
        assert len(thread_errors) == 6
        assert all(isinstance(err, HostStateError) for err in thread_errors)

        # Storage-requiring methods raise StorageNotConfiguredError and preserve residency.
        for storage_call in (
            lambda: host_no_store.save_checkpoint(inv_id),
            lambda: host_no_store.save_checkpoint("missing"),
            lambda: host_no_store.list_checkpoints(inv_id),
            lambda: host_no_store.get_checkpoint("cp-1"),
            lambda: host_no_store.unload(inv_id, save_checkpoint=True),
        ):
            with pytest.raises(StorageNotConfiguredError) as exc_info:
                await storage_call()
            assert isinstance(exc_info.value, StorageError)
            assert isinstance(exc_info.value, HostError)
            assert isinstance(exc_info.value, RuntimeError)

        assert (await host_no_store.get_invocation(inv_id)).resident is True

        # Parameter type validation in no-storage mode.
        with pytest.raises(TypeError, match="save_checkpoint must be a bool"):
            await host_no_store.unload(inv_id, save_checkpoint="yes")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="native checkpoint dict"):
            await host_no_store.load("cp-id-string")
        with pytest.raises(TypeError, match="native checkpoint dict"):
            await host_no_store.load(123)  # type: ignore[arg-type]
        with pytest.raises(CheckpointConflictError) as bad_dict_exc:
            await host_no_store.load({})
        assert isinstance(bad_dict_exc.value, HostError)
        assert isinstance(bad_dict_exc.value, CheckpointError)

    # Post-close lifecycle checks.
    for closed_fn in (
        lambda: host_no_store.checkpoint("x"),
        lambda: host_no_store.save_checkpoint("x"),
        lambda: host_no_store.list_checkpoints("x"),
        lambda: host_no_store.get_checkpoint("cp"),
        lambda: host_no_store.unload("x"),
        lambda: host_no_store.load({}),
    ):
        with pytest.raises(HostStateError, match="closed"):
            await closed_fn()

    # Storage-enabled mode argument checks: load rejects dicts (including get_checkpoint dicts!).
    storage = MemoryStorage()
    async with Host(
        [wf],
        storage=storage,
        bindings={"svc": _TrackableService(3)},
    ) as host_store:
        inv_id = await host_store.create_invocation(
            "shared-wf",
            invocation_id="with-store-1",
            input=["init"],
        )
        native_dict = await host_store.checkpoint(inv_id)
        cp_id = await host_store.unload(inv_id, save_checkpoint=True)
        assert isinstance(cp_id, str)

        decoded_dict = await host_store.get_checkpoint(cp_id)
        assert isinstance(decoded_dict, dict)
        assert decoded_dict["invocation_id"] == inv_id

        with pytest.raises(TypeError, match="checkpoint_id string"):
            await host_store.load(native_dict)
        with pytest.raises(TypeError, match="checkpoint_id string"):
            await host_store.load(decoded_dict)
        with pytest.raises(TypeError, match="invocation_id must be a string"):
            await host_store.list_checkpoints(123)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="checkpoint_id must be a string"):
            await host_store.get_checkpoint(123)  # type: ignore[arg-type]

        for missing_id in ("missing-cp", "   "):
            with pytest.raises(CheckpointNotFoundError) as cp_nf:
                await host_store.get_checkpoint(missing_id)
            assert isinstance(cp_nf.value, HostError)
            assert isinstance(cp_nf.value, LookupError)
            with pytest.raises(CheckpointNotFoundError):
                await host_store.load(missing_id)

        # Orphan checkpoint without InvocationRecord in Storage is rejected with InvocationNotFoundError.
        orphan_cp = CheckpointRecord.from_checkpoint(
            "orphan-cp",
            {**native_dict, "invocation_id": "orphan-inv"},
            progress_version=0,
        )
        await storage.save_checkpoint(orphan_cp)
        with pytest.raises(InvocationNotFoundError) as inv_nf:
            await host_store.load("orphan-cp")
        assert inv_nf.value.invocation_id == "orphan-inv"


# ---------------------------------------------------------------------------
# 2. No-Storage native round-trip across created/paused/suspended & zero Codec
# ---------------------------------------------------------------------------


async def test_no_storage_native_roundtrip_zero_codec_bindings_and_exact_version() -> (
    None
):
    wf_v1 = _make_shared_list_workflow("shared-wf", "1.0")
    wf_v2 = _make_shared_list_workflow("shared-wf", "2.0")

    # Pausable Map workflow for no-storage paused checkpoint round-trip.
    item2_entered = asyncio.Event()
    item2_release = asyncio.Event()
    block_item2 = True

    async def map_proc(item: int) -> int:
        svc: _TrackableService = RuntimeAPI.current().bindings["svc"]
        svc.calls.append(item)
        if item == 2 and block_item2:
            item2_entered.set()
            await item2_release.wait()
        return item * svc.factor

    wf_map = Workflow(
        id="map-wf",
        version="1.0",
        nodes=(
            Node(
                "mapped",
                Operator("proc", map_proc),
                map=Map(max_concurrency=1),
            ),
        ),
        edges=(),
    )

    no_codec = _CountingCodec(fail_all=True)
    default_svc = _TrackableService(factor=10, tag="default")

    async with Host(
        [wf_v1, wf_map],
        bindings={"svc": default_svc, "prefix": "host-a"},
        codec=no_codec,
    ) as host_a:
        # --- A. created + suspended native round-trip with unserializable live objects ---
        unserializable = _TrackablePayload({"live_fn": lambda x: x + 1})
        shared_items: list[Any] = [unserializable]
        inv_id = await host_a.create_invocation(
            "shared-wf",
            invocation_id="native-1",
            input=shared_items,
            context={"history": shared_items, "extra": unserializable},
        )
        orig_info = await host_a.get_invocation(inv_id)

        # Capture at created, verify resident collision rejection before unload.
        snap_created = await host_a.checkpoint(inv_id)
        assert snap_created["status"] == "created"
        assert snap_created["context"]["extra"] is unserializable
        with pytest.raises(InvocationAlreadyExistsError):
            await host_a.load(snap_created)

        assert await host_a.unload(inv_id) is None
        with pytest.raises(InvocationNotFoundError):
            await host_a.get_invocation(inv_id)
        assert (await host_a.list_invocations()).items == []

        # Exact version matching: Host with only v2.0 (or empty) rejects v1.0 checkpoint.
        async with Host([wf_v2], codec=no_codec) as host_only_v2:
            with pytest.raises(WorkflowNotFoundError) as wf_err:
                await host_only_v2.load(snap_created)
            assert wf_err.value.workflow_id == "shared-wf"
            assert wf_err.value.version == "1.0"

        # Reload created snapshot with call-level binding override, verify no auto-execution.
        svc_step1 = _TrackableService(factor=5, tag="step1")
        restored_created_id = await host_a.load(
            snap_created,
            bindings={"svc": svc_step1},
        )
        assert restored_created_id == inv_id
        reloaded_info = await host_a.get_invocation(inv_id)
        assert reloaded_info.status == "created"
        assert reloaded_info.has_active_drive is False
        assert reloaded_info.created_at >= orig_info.created_at
        assert svc_step1.calls == []
        assert default_svc.calls == []

        # Invalid bindings on load rolls back without publishing.
        assert await host_a.unload(inv_id) is None
        with pytest.raises(ContractError):
            await host_a.load(snap_created, bindings={1: "bad"})  # type: ignore[dict-item]
        with pytest.raises(InvocationNotFoundError):
            await host_a.get_invocation(inv_id)

        await host_a.load(snap_created, bindings={"svc": svc_step1})
        susp_res = await host_a.run(inv_id)
        assert susp_res.state.status == "suspended"
        [sid] = susp_res.state.suspensions

        # Capture at suspended, unload, and hand off to a second no-storage Host!
        snap_suspended = await host_a.checkpoint(inv_id)
        assert snap_suspended["status"] == "suspended"
        assert await host_a.unload(inv_id) is None

        svc_step2 = _TrackableService(factor=99, tag="step2")
        async with Host(
            [wf_v1, wf_v2],
            bindings={"svc": default_svc, "prefix": "host-b"},
            codec=no_codec,
        ) as host_b:
            restored_susp_id = await host_b.load(
                snap_suspended,
                bindings={"svc": svc_step2},
            )
            assert restored_susp_id == inv_id
            # Still suspended with pending suspension; did NOT auto-respond or auto-run.
            res_parked = await host_b.get_result(inv_id)
            assert res_parked.state.status == "suspended"
            assert set(res_parked.state.suspensions) == {sid}
            assert svc_step2.calls == []

            final_res = await host_b.resume(inv_id, {sid: "approved"})
            assert final_res.state.status == "completed"
            out_items = final_res.outputs["step"]
            assert out_items is final_res.context["history"]
            assert out_items[0] is unserializable
            assert out_items[1:] == ["host-a:before:5", "host-b:after:approved:99"]
            assert final_res.context["extra"] is unserializable

        # --- B. paused native round-trip ---
        map_id = await host_a.create_invocation(
            "map-wf",
            invocation_id="native-map",
            input=[1, 2, 3],
        )
        run_task = asyncio.create_task(host_a.run(map_id))
        await asyncio.wait_for(item2_entered.wait(), TEST_TIMEOUT)
        pause_task = asyncio.create_task(host_a.pause(map_id))
        item2_release.set()
        paused_res, _ = await asyncio.wait_for(
            asyncio.gather(pause_task, run_task), TEST_TIMEOUT
        )
        assert paused_res.state.status == "paused"

        snap_paused = await host_a.checkpoint(map_id)
        assert snap_paused["status"] == "paused"
        assert await host_a.unload(map_id) is None

        block_item2 = False
        svc_map_resume = _TrackableService(factor=100, tag="map-resume")
        await host_a.load(snap_paused, bindings={"svc": svc_map_resume})
        assert (await host_a.get_invocation(map_id)).status == "paused"
        assert svc_map_resume.calls == []

        done_map = await host_a.run(map_id)
        assert done_map.state.status == "completed"
        assert dict(done_map.outputs) == {"mapped": [10, 20, 300]}
        assert svc_map_resume.calls == [3]

    assert no_codec.encode_calls == 0
    assert no_codec.decode_calls == 0
    assert no_codec.json_view_calls == 0


# ---------------------------------------------------------------------------
# 3. Shared MemoryStorage handoff across Hosts, operational states, watch & GC
# ---------------------------------------------------------------------------


async def test_shared_storage_two_hosts_handoff_context_off_and_shared_refs() -> None:
    wf = _make_shared_list_workflow("handoff-wf", "1.0")

    # Pausable 2-node workflow for paused storage handoff.
    node1_entered = asyncio.Event()
    node1_release = asyncio.Event()
    gate_node1 = True

    async def stage1(val: int) -> int:
        svc: _TrackableService = RuntimeAPI.current().bindings["svc"]
        if gate_node1:
            node1_entered.set()
            await node1_release.wait()
        return val + svc.factor

    def bind_stage1(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"mid": ctx.output})

    def stage2(val: int) -> int:
        svc: _TrackableService = RuntimeAPI.current().bindings["svc"]
        return val * svc.factor

    wf_two = Workflow(
        id="two-stage",
        version="1.0",
        nodes=(
            Node("n1", Operator("s1", stage1), output_binding=bind_stage1),
            Node("n2", Operator("s2", stage2)),
        ),
        edges=(Edge("e12", "n1", "n2"),),
    )

    proxy_storage = _ControllableStorage()
    codec = DefaultCodec(trusted_types=[_StepNote])

    async with (
        Host(
            [wf, wf_two],
            storage=proxy_storage,
            codec=codec,
            bindings={"svc": _TrackableService(2, "a"), "prefix": "A"},
        ) as host_a,
        Host(
            [wf, wf_two],
            storage=proxy_storage,
            codec=codec,
            bindings={"svc": _TrackableService(7, "b"), "prefix": "B"},
        ) as host_b,
    ):
        # 1. created handoff (progress_version == 0, save_context=False).
        created_id = await host_a.create_invocation(
            "two-stage",
            invocation_id="handoff-created",
            input=5,
            context={"note": _StepNote("init", ["x"])},
            storage_options=StorageOptions(save_context=False),
        )
        created_rec_before = await proxy_storage.get_invocation(created_id)
        assert created_rec_before is not None
        assert created_rec_before.progress_version == 0
        create_calls_before = proxy_storage.create_invocation_calls

        cp_created = await host_a.unload(created_id, save_checkpoint=True)
        assert isinstance(cp_created, str)
        assert (await host_a.get_invocation(created_id)).resident is False

        restored_id = await host_b.load(cp_created)
        assert restored_id == created_id
        # load must NOT call storage.create_invocation or overwrite input/timestamps/options!
        assert proxy_storage.create_invocation_calls == create_calls_before
        detail_b = await host_b.get_invocation(created_id, include_data=True)
        assert detail_b.resident is True
        assert detail_b.created_at == created_rec_before.created_at
        assert detail_b.updated_at == created_rec_before.updated_at
        assert detail_b.data is not None
        assert detail_b.data.input == 5
        assert detail_b.data.context_state == "not_saved"

        gate_node1 = False
        res_created = await host_b.run(created_id)
        assert res_created.state.status == "completed"
        assert dict(res_created.outputs) == {"n2": (5 + 7) * 7}
        assert res_created.context["note"] == _StepNote("init", ["x"])
        assert res_created.context["mid"] == 12
        # StorageOptions(save_context=False) was preserved across load!
        detail_after = await host_b.get_invocation(created_id, include_data=True)
        assert detail_after.data is not None
        assert detail_after.data.context_state == "not_saved"

        # 2. paused handoff (progress_version == 1).
        gate_node1 = True
        paused_id = await host_a.create_invocation(
            "two-stage",
            invocation_id="handoff-paused",
            input=3,
        )
        run_t = asyncio.create_task(host_a.run(paused_id))
        await asyncio.wait_for(node1_entered.wait(), TEST_TIMEOUT)
        pause_t = asyncio.create_task(host_a.pause(paused_id))
        node1_release.set()
        p_res, _ = await asyncio.wait_for(asyncio.gather(pause_t, run_t), TEST_TIMEOUT)
        assert p_res.state.status == "paused"

        cp_paused = await host_a.unload(paused_id, save_checkpoint=True)
        assert cp_paused is not None
        await host_b.load(
            cp_paused, bindings={"svc": _TrackableService(10, "b-override")}
        )
        assert (await host_b.get_invocation(paused_id)).status == "paused"
        res_paused_done = await host_b.run(paused_id)
        assert res_paused_done.state.status == "completed"
        assert dict(res_paused_done.outputs) == {"n2": (3 + 2) * 10}

        # 3. suspended handoff with save_context=False AND shared mutable list reference!
        shared_list: list[Any] = ["seed"]
        note = _StepNote("shared", shared_list)
        susp_id = await host_a.create_invocation(
            "handoff-wf",
            invocation_id="handoff-suspended",
            input=shared_list,
            context={"history": shared_list, "note": note},
            storage_options=StorageOptions(save_context=False),
        )
        susp_res = await host_a.run(susp_id)
        assert susp_res.state.status == "suspended"
        [sid] = susp_res.state.suspensions

        # Context history is NOT saved in InvocationRecord, yet Checkpoint preserves full
        # Context AND shared identity across input/output, context["history"], and note.items!
        mid_detail = await host_a.get_invocation(susp_id, include_data=True)
        assert mid_detail.data is not None
        assert mid_detail.data.context_state == "not_saved"

        cp_susp = await host_a.unload(susp_id, save_checkpoint=True)
        assert cp_susp is not None

        await host_b.load(cp_susp)
        res_susp_done = await host_b.resume(susp_id, {sid: "ok"})
        assert res_susp_done.state.status == "completed"
        final_out = res_susp_done.outputs["step"]
        final_hist = res_susp_done.context["history"]
        final_note = res_susp_done.context["note"]
        assert final_out == ["seed", "A:before:2", "B:after:ok:7"]
        assert final_out is final_hist
        assert isinstance(final_note, _StepNote)
        assert final_note.items is final_out


async def test_operational_state_matrix_terminal_unload_watch_and_gc_release() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()
    mode = "block"

    async def controllable_op(x: int) -> int | Suspension:
        if mode == "fail":
            raise ValueError("boom")
        if mode == "suspend":
            return RuntimeAPI.current().suspend(request={"x": x}, output=x)
        if mode == "block":
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cleanup_entered.set()
                await cleanup_release.wait()
                raise
        return x + 1

    wf = Workflow(
        id="state-wf",
        version="1.0",
        nodes=(
            Node(
                "op",
                Operator(
                    "ctrl", controllable_op, continuations={"c": lambda x, r: x + r}
                ),
            ),
        ),
        edges=(),
    )

    storage = MemoryStorage()
    async with Host([wf], storage=storage) as host:
        # --- 1. Queued background submit (CORO_CREATED, before yielding!) rejects all 3 ---
        q_id = await host.create_invocation(
            "state-wf", invocation_id="queued-inv", input=1
        )
        mode = "normal"
        await host.submit(q_id)
        for blocked_call in (
            lambda: host.checkpoint(q_id),
            lambda: host.save_checkpoint(q_id),
            lambda: host.unload(q_id),
            lambda: host.unload(q_id, save_checkpoint=True),
        ):
            with pytest.raises(InvocationControlError):
                await blocked_call()
        res_q = await host.wait(q_id)
        assert res_q.state.status == "completed"

        # --- 2. running, pausing, and cancelling reject checkpoint / save_checkpoint / unload ---
        mode = "block"
        act_id = await host.create_invocation(
            "state-wf", invocation_id="active-inv", input=2
        )
        fg_run = asyncio.create_task(host.run(act_id))
        await asyncio.wait_for(entered.wait(), TEST_TIMEOUT)
        assert (await host.get_invocation(act_id)).status == "running"

        for blocked_call in (
            lambda: host.checkpoint(act_id),
            lambda: host.save_checkpoint(act_id),
            lambda: host.unload(act_id),
            lambda: host.unload(act_id, save_checkpoint=True),
        ):
            with pytest.raises(InvocationControlError):
                await blocked_call()

        pause_task = asyncio.create_task(host.pause(act_id))
        await asyncio.sleep(0)
        assert (await host.get_invocation(act_id)).status == "pausing"
        for blocked_call in (
            lambda: host.checkpoint(act_id),
            lambda: host.save_checkpoint(act_id),
            lambda: host.unload(act_id),
            lambda: host.unload(act_id, save_checkpoint=True),
        ):
            with pytest.raises(InvocationControlError):
                await blocked_call()

        cancel_task = asyncio.create_task(host.cancel(act_id))
        await asyncio.wait_for(cleanup_entered.wait(), TEST_TIMEOUT)
        assert (await host.get_invocation(act_id)).status == "cancelling"
        for blocked_call in (
            lambda: host.checkpoint(act_id),
            lambda: host.save_checkpoint(act_id),
            lambda: host.unload(act_id),
            lambda: host.unload(act_id, save_checkpoint=True),
        ):
            with pytest.raises(InvocationControlError):
                await blocked_call()

        cleanup_release.set()
        await asyncio.gather(fg_run, pause_task, cancel_task, return_exceptions=True)
        assert (await host.get_invocation(act_id)).status == "cancelled"

        # --- 3. Terminal states (completed, failed, cancelled) ---
        mode = "fail"
        fail_id = await host.create_invocation(
            "state-wf", invocation_id="failed-inv", input=3
        )
        res_fail = await host.run(fail_id)
        assert res_fail.state.status == "failed"

        for term_id, expected_status in (
            (q_id, "completed"),
            (fail_id, "failed"),
            (act_id, "cancelled"),
        ):
            # Terminal invocations are NEVER auto-unloaded.
            assert (await host.get_invocation(term_id)).resident is True
            with pytest.raises(InvocationControlError):
                await host.checkpoint(term_id)
            with pytest.raises(InvocationControlError):
                await host.save_checkpoint(term_id)
            # save_checkpoint=True on terminal MUST fail AND preserve resident result!
            with pytest.raises(InvocationControlError):
                await host.unload(term_id, save_checkpoint=True)
            assert (await host.get_invocation(term_id)).resident is True
            assert (await host.get_result(term_id)).state.status == expected_status

            # Default unload(save_checkpoint=False) releases terminal residency, preserving history!
            assert await host.unload(term_id) is None
            hist = await host.get_invocation(term_id, include_data=True)
            assert hist.resident is False
            assert hist.status == expected_status
            assert hist.data is not None and hist.data.status == expected_status

            for resident_only in (
                lambda tid=term_id: host.get_result(tid),
                lambda tid=term_id: host.run(tid),
                lambda tid=term_id: host.submit(tid),
                lambda tid=term_id: host.wait(tid),
                lambda tid=term_id: host.pause(tid),
                lambda tid=term_id: host.cancel(tid),
                lambda tid=term_id: host.respond(tid, {"s": 1}),
                lambda tid=term_id: host.resume(tid, {"s": 1}),
                lambda tid=term_id: host.checkpoint(tid),
                lambda tid=term_id: host.save_checkpoint(tid),
                lambda tid=term_id: host.unload(tid),
            ):
                with pytest.raises(InvocationNotFoundError):
                    await resident_only()
            with pytest.raises(InvocationNotFoundError):
                host.watch(term_id)

        # --- 4. Watch termination on unload, unaffected sibling watch & re-subscribe on load ---
        mode = "suspend"
        w_id = await host.create_invocation(
            "state-wf", invocation_id="watch-inv", input=10
        )
        other_id = await host.create_invocation(
            "state-wf", invocation_id="other-watch", input=20
        )
        await host.run(w_id)
        await host.run(other_id)

        unstarted_watch = host.watch(w_id)
        seen_w: list[str] = []
        first_seen_w = asyncio.Event()

        async def _consume_w() -> None:
            async for snap in host.watch(w_id):
                seen_w.append(snap.state.status)
                first_seen_w.set()

        seen_other: list[str] = []
        first_seen_other = asyncio.Event()

        async def _consume_other() -> None:
            async for snap in host.watch(other_id):
                seen_other.append(snap.state.status)
                first_seen_other.set()

        consumer_w = asyncio.create_task(_consume_w())
        consumer_other = asyncio.create_task(_consume_other())
        await asyncio.wait_for(first_seen_w.wait(), TEST_TIMEOUT)
        await asyncio.wait_for(first_seen_other.wait(), TEST_TIMEOUT)

        cp_w = await host.unload(w_id, save_checkpoint=True)
        assert cp_w is not None
        # Old active watch on w_id ends cleanly; sibling watch on other_id stays open!
        await asyncio.wait_for(consumer_w, TEST_TIMEOUT)
        assert seen_w == ["suspended"]
        assert not consumer_other.done()

        # Reload w_id: old unstarted watch still ends immediately; new watch observes completion!
        await host.load(cp_w)
        assert [s async for s in unstarted_watch] == []

        seen_reloaded: list[str] = []
        reloaded_first = asyncio.Event()

        async def _consume_reloaded() -> None:
            async for snap in host.watch(w_id):
                seen_reloaded.append(snap.state.status)
                reloaded_first.set()

        reloaded_consumer = asyncio.create_task(_consume_reloaded())
        await asyncio.wait_for(reloaded_first.wait(), TEST_TIMEOUT)
        [sid_w] = (await host.get_result(w_id)).state.suspensions
        await host.resume(w_id, {sid_w: 5})
        await asyncio.wait_for(reloaded_consumer, TEST_TIMEOUT)
        assert seen_reloaded[0] == "suspended"
        assert seen_reloaded[-1] == "completed"

        [sid_other] = (await host.get_result(other_id)).state.suspensions
        await host.resume(other_id, {sid_other: 1})
        await asyncio.wait_for(consumer_other, TEST_TIMEOUT)
        assert seen_other[0] == "suspended"
        assert seen_other[-1] == "completed"

    # --- 5. Memory / object release verified via weakref + gc.collect() ---
    wf_gc = Workflow(
        id="gc-wf",
        version="1.0",
        nodes=(
            Node(
                "out",
                Operator(
                    "make_payload",
                    lambda payload: (
                        RuntimeAPI.current().bindings["svc"],
                        payload,
                        _TrackablePayload("terminal-out"),
                    ),
                ),
            ),
        ),
        edges=(),
    )
    async with Host([wf_gc], storage=MemoryStorage()) as host_gc:
        # Non-terminal created object + per-invocation binding release on unload.
        p_non_term = _TrackablePayload("non-term")
        b_non_term = _TrackableService(1, "ephemeral")
        ref_p_nt = weakref.ref(p_non_term)
        ref_b_nt = weakref.ref(b_non_term)
        nt_id = await host_gc.create_invocation(
            "gc-wf",
            input=p_non_term,
            context={"p": p_non_term},
            bindings={"svc": b_non_term},
            storage_options=StorageOptions(save_input=False, save_context=False),
        )
        del p_non_term, b_non_term
        gc.collect()
        assert ref_p_nt() is not None and ref_b_nt() is not None

        await host_gc.unload(nt_id)
        gc.collect()
        assert ref_p_nt() is None
        assert ref_b_nt() is None

        # Terminal native result release on manual unload.
        p_term = _TrackablePayload("term-in")
        b_term = _TrackableService(2, "term-svc")
        t_id = await host_gc.create_invocation(
            "gc-wf",
            input=p_term,
            bindings={"svc": b_term},
            storage_options=StorageOptions(
                save_input=False, save_outputs=False, save_context=False
            ),
        )
        del p_term, b_term
        term_res = await host_gc.run(t_id)
        _, _, term_out = term_res.outputs["out"]
        ref_term_out = weakref.ref(term_out)
        del term_res, term_out
        gc.collect()
        assert ref_term_out() is not None  # Held by resident terminal entry

        await host_gc.unload(t_id)
        gc.collect()
        assert ref_term_out() is None

        # Pagination & resident/non-resident filtering after unloads and reloads.
        all_invs = await host_gc.list_invocations(limit=1)
        assert len(all_invs.items) == 1
        assert all_invs.items[0].resident is False
        assert all_invs.next_cursor is not None
        page2 = await host_gc.list_invocations(limit=1, cursor=all_invs.next_cursor)
        assert len(page2.items) == 1
        assert page2.items[0].resident is False
        assert page2.next_cursor is None
        assert (await host_gc.list_invocations(resident=True)).items == []


# ---------------------------------------------------------------------------
# 4. progress_version: CP1/CP2 same progress, partial respond, stale & terminal
# ---------------------------------------------------------------------------


async def test_progress_version_cp1_cp2_partial_respond_and_single_increment_rules() -> (
    None
):
    wf_dual = _make_two_branch_suspend_workflow("dual-susp", "1.0")

    # Consecutive same-status suspension workflow (suspended -> suspended -> completed).
    def two_turn_op(x: int) -> int | Suspension:
        return RuntimeAPI.current().suspend(
            continuation="turn1",
            request={"turn": 1},
            output=x,
        )

    def turn1(x: int, r1: int) -> int | Suspension:
        return RuntimeAPI.current().suspend(
            continuation="turn2",
            request={"turn": 2},
            output=x + r1,
        )

    def turn2(x: int, r2: int) -> int:
        return x + r2

    wf_turns = Workflow(
        id="two-turns",
        version="1.0",
        nodes=(
            Node(
                "n",
                Operator(
                    "turns_op",
                    two_turn_op,
                    continuations={"turn1": turn1, "turn2": turn2},
                ),
            ),
        ),
        edges=(),
    )

    # Multi-branch running respond test: branch A suspends immediately while branch B blocks,
    # allowing respond(branch A) WHILE status == "running"!
    b_entered = asyncio.Event()
    b_release = asyncio.Event()
    a_suspended = asyncio.Event()

    def fast_suspend(x: int) -> int | Suspension:
        a_suspended.set()
        return RuntimeAPI.current().suspend(request={"fast": True}, output=x)

    async def slow_branch(x: int) -> int:
        await a_suspended.wait()
        b_entered.set()
        await b_release.wait()
        return x * 10

    wf_running_resp = Workflow(
        id="running-resp",
        version="1.0",
        nodes=(
            Node("seed", Operator("s", lambda x: x)),
            Node(
                "fast",
                Operator("f", fast_suspend, continuations={"fc": lambda x, r: x + r}),
            ),
            Node("slow", Operator("sl", slow_branch)),
        ),
        edges=(
            Edge("ef", "seed", "fast"),
            Edge("es", "seed", "slow"),
        ),
    )

    storage = _ControllableStorage()
    spy_codec = _CountingCodec()

    async with (
        Host(
            [wf_dual, wf_turns, wf_running_resp], storage=storage, codec=spy_codec
        ) as host_a,
        Host([wf_dual, wf_turns], storage=storage) as host_b,
        Host(storage=storage) as host_viewer,  # Zero workflows registered!
    ):
        inv_1 = await host_a.create_invocation(
            "dual-susp", invocation_id="pv-1", input=5
        )
        inv_2 = await host_a.create_invocation(
            "two-turns", invocation_id="pv-2", input=10
        )
        order_before = [
            item.invocation_id for item in (await host_a.list_invocations()).items
        ]
        assert order_before == ["pv-2", "pv-1"]

        # 1. Run pv-1 to suspended (progress_version: 0 -> 1). Save CP1 & CP2 at same progress!
        res1 = await host_a.run(inv_1)
        assert res1.state.status == "suspended"
        s_a, s_b = sorted(res1.state.suspensions)
        rec_pv1 = await storage.get_invocation(inv_1)
        assert rec_pv1 is not None and rec_pv1.progress_version == 1

        cp1 = await host_a.save_checkpoint(inv_1)
        cp2 = await host_a.save_checkpoint(inv_1)
        assert cp1 != cp2
        # save_checkpoint must NOT increment progress_version.
        assert (await storage.get_invocation(inv_1)).progress_version == 1  # type: ignore[union-attr]

        # list_checkpoints must NOT call Codec.decode, and projects progress_version=1.
        decode_before_list = spy_codec.decode_calls
        cp_page = await host_a.list_checkpoints(inv_1)
        assert spy_codec.decode_calls == decode_before_list
        assert [c.checkpoint_id for c in cp_page.items] == [cp2, cp1]
        assert [c.progress_version for c in cp_page.items] == [1, 1]

        # Unload without saving a 3rd checkpoint; BOTH CP1 and CP2 are valid to load!
        assert await host_a.unload(inv_1) is None
        assert await host_b.load(cp1) == inv_1
        assert await host_b.unload(inv_1) is None
        assert await host_b.load(cp2) == inv_1

        # Creation-time ordering in list_invocations is unchanged after unload/reload!
        assert [
            item.invocation_id for item in (await host_b.list_invocations()).items
        ] == ["pv-2", "pv-1"]

        # 2. Rejected operations & watch/queries do NOT increment progress_version.
        with pytest.raises(InvocationControlError):
            await host_b.respond(inv_1, {"unknown-sid": 1})
        with pytest.raises(InvocationControlError):
            await host_b.resume(inv_1, {})
        with pytest.raises(InvocationControlError):
            await host_a.pause(inv_2)  # pause on "created" is rejected by Core
        _ = await host_b.checkpoint(inv_1)
        assert (await storage.get_invocation(inv_1)).progress_version == 1  # type: ignore[union-attr]

        # 3. Partial respond on suspended increments progress_version ONCE (1 -> 2) with remaining [s_b]!
        updates_before_resp = storage.update_invocation_calls
        await host_b.respond(inv_1, {s_a: 3})
        assert storage.update_invocation_calls == updates_before_resp + 1
        rec_after_resp = await storage.get_invocation(inv_1)
        assert rec_after_resp is not None
        assert rec_after_resp.progress_version == 2
        assert [s.id for s in rec_after_resp.suspensions] == [s_b]

        # Unload without saving at pv=2 -> BOTH CP1 and CP2 are now stale for load!
        assert await host_b.unload(inv_1) is None
        for stale_cp in (cp1, cp2):
            with pytest.raises(CheckpointConflictError, match="progress_version"):
                await host_b.load(stale_cp)

        # Yet list_checkpoints and get_checkpoint STILL list and decode old checkpoints,
        # even on host_viewer with NO workflows registered!
        viewer_page = await host_viewer.list_checkpoints(inv_1, limit=1)
        assert [c.checkpoint_id for c in viewer_page.items] == [cp2]
        assert viewer_page.next_cursor is not None
        viewer_page2 = await host_viewer.list_checkpoints(
            inv_1, limit=1, cursor=viewer_page.next_cursor
        )
        assert [c.checkpoint_id for c in viewer_page2.items] == [cp1]
        decoded_cp1 = await host_viewer.get_checkpoint(cp1)
        assert decoded_cp1["invocation_id"] == inv_1
        assert decoded_cp1["status"] == "suspended"

        # 4. Consecutive same-status suspended -> suspended increments pv, and terminal rejects latest CP!
        r_turn1 = await host_a.run(inv_2)
        assert r_turn1.state.status == "suspended"
        assert (await storage.get_invocation(inv_2)).progress_version == 1  # type: ignore[union-attr]
        cp_turn1 = await host_a.save_checkpoint(inv_2)

        [sid_t1] = r_turn1.state.suspensions
        r_turn2 = await host_a.resume(inv_2, {sid_t1: 5})
        assert r_turn2.state.status == "suspended"
        assert (await storage.get_invocation(inv_2)).progress_version == 2  # type: ignore[union-attr]
        cp_turn2 = await host_a.save_checkpoint(inv_2)

        # cp_turn1 has same status ("suspended") as current record, but old progress_version=1!
        assert await host_a.unload(inv_2) is None
        with pytest.raises(CheckpointConflictError, match="progress_version"):
            await host_b.load(cp_turn1)

        # Load cp_turn2 (pv=2), finish to completed (pv=3), unload terminal -> cp_turn2 rejected!
        await host_b.load(cp_turn2)
        [sid_t2] = (await host_b.get_result(inv_2)).state.suspensions
        r_done = await host_b.resume(inv_2, {sid_t2: 7})
        assert r_done.state.status == "completed"
        assert dict(r_done.outputs) == {"n": 22}
        assert (await storage.get_invocation(inv_2)).progress_version == 3  # type: ignore[union-attr]

        await host_b.unload(inv_2)
        with pytest.raises(CheckpointConflictError, match="terminal"):
            await host_b.load(cp_turn2)
        # Old checkpoints remain readable via get_checkpoint after completion.
        assert (await host_viewer.get_checkpoint(cp_turn2))["status"] == "suspended"

        # 5. Multi-waiter + duplicate submit + respond-while-running increments pv ONLY ONCE!
        inv_run = await host_a.create_invocation(
            "running-resp", invocation_id="pv-run-resp", input=4
        )
        updates_start = storage.update_invocation_calls
        await host_a.submit(inv_run)
        await host_a.submit(inv_run)  # Duplicate submit reuses unfinished task
        w1 = asyncio.create_task(host_a.wait(inv_run))
        w2 = asyncio.create_task(host_a.wait(inv_run))
        await asyncio.wait_for(b_entered.wait(), TEST_TIMEOUT)
        assert (await host_a.get_invocation(inv_run)).status == "running"

        # Fast branch already suspended while slow branch is still running: respond while running!
        live_res = await host_a.get_result(inv_run)
        [fast_sid] = live_res.state.suspensions
        await host_a.respond(inv_run, {fast_sid: 6})
        assert (
            storage.update_invocation_calls == updates_start
        )  # No extra write while running

        b_release.set()
        res_w1, res_w2 = await asyncio.wait_for(asyncio.gather(w1, w2), TEST_TIMEOUT)
        assert res_w1.state.status == "completed"
        assert dict(res_w1.outputs) == {"fast": 10, "slow": 40}
        assert dict(res_w2.outputs) == {"fast": 10, "slow": 40}
        assert storage.update_invocation_calls == updates_start + 1
        assert (await storage.get_invocation(inv_run)).progress_version == 1  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# 5. Fault injection, unpersisted progress guard & per-ID concurrency
# ---------------------------------------------------------------------------


async def test_fault_injection_unpersisted_progress_and_per_id_concurrency() -> None:
    wf_dual = _make_two_branch_suspend_workflow("dual-fault", "1.0")
    wf_simple = _make_shared_list_workflow("simple-fault", "1.0")

    storage = _ControllableStorage()
    codec = _CountingCodec()

    async with Host(
        [wf_dual, wf_simple],
        storage=storage,
        codec=codec,
        bindings={"svc": _TrackableService(3)},
    ) as host:
        # --- 1. Unpersisted boundary progress prevents save_checkpoint / unload(save=True) ---
        inv_unpersisted = await host.create_invocation(
            "dual-fault", invocation_id="fault-unpersisted", input=2
        )
        storage.fail_update_invocation = True
        res_susp = await host.run(inv_unpersisted)
        storage.fail_update_invocation = False
        assert res_susp.state.status == "suspended"
        s1, _s2 = sorted(res_susp.state.suspensions)

        saved_err = (await host.get_invocation(inv_unpersisted)).last_save_error
        assert saved_err is not None and saved_err.operation == "boundary"

        # Cannot stamp stale pv=0 or unpersisted pv=1 onto a new checkpoint!
        with pytest.raises(StorageConflictError, match="not been persisted"):
            await host.save_checkpoint(inv_unpersisted)
        with pytest.raises(StorageConflictError, match="not been persisted"):
            await host.unload(inv_unpersisted, save_checkpoint=True)
        assert (await host.get_invocation(inv_unpersisted)).resident is True
        assert (await host.get_invocation(inv_unpersisted)).last_save_error == saved_err
        assert (await host.list_checkpoints(inv_unpersisted)).items == []

        # Even if a subsequent partial respond SUCCEEDS (updating pv=2 on stale "created" row!),
        # boundary_version (1) != persisted_boundary_version (0), so save_checkpoint STILL fails!
        await host.respond(inv_unpersisted, {s1: 10})
        with pytest.raises(StorageConflictError, match="not been persisted"):
            await host.save_checkpoint(inv_unpersisted)
        with pytest.raises(StorageConflictError, match="not been persisted"):
            await host.unload(inv_unpersisted, save_checkpoint=True)
        assert (await host.get_invocation(inv_unpersisted)).resident is True

        # Ordinary unload(save_checkpoint=False) still honors explicit release!
        assert await host.unload(inv_unpersisted) is None
        assert (await host.get_invocation(inv_unpersisted)).resident is False

        # --- 2. Preceding in-flight background boundary write finishes before save_checkpoint ---
        inv_inflight = await host.create_invocation(
            "simple-fault", invocation_id="fault-inflight", input=[]
        )
        upd_entered = asyncio.Event()
        upd_release = asyncio.Event()
        storage.update_entered = upd_entered
        storage.update_release = upd_release

        await host.submit(inv_inflight)
        await asyncio.wait_for(upd_entered.wait(), TEST_TIMEOUT)
        # Background task has finished Core run() and scheduled _run_ordered_save (in flight!).
        save_and_unload = asyncio.create_task(
            host.unload(inv_inflight, save_checkpoint=True)
        )
        await asyncio.sleep(0)
        assert not save_and_unload.done()

        upd_release.set()
        storage.update_entered = storage.update_release = None
        cp_inflight = await asyncio.wait_for(save_and_unload, TEST_TIMEOUT)
        assert cp_inflight is not None
        cp_rec = await storage.get_checkpoint(cp_inflight)
        inv_rec = await storage.get_invocation(inv_inflight)
        assert cp_rec is not None and inv_rec is not None
        assert cp_rec.progress_version == inv_rec.progress_version == 1

        # --- 3. Strict encode failure & Storage save failure keep residency intact ---
        inv_strict = await host.create_invocation(
            "simple-fault",
            invocation_id="fault-strict",
            input=[],
            context={"bad_closure": lambda y: y},
            storage_options=StorageOptions(save_context=False),
        )
        await host.run(inv_strict)
        # Strict encode rejects closure in context, preserving residency!
        with pytest.raises(CodecError):
            await host.save_checkpoint(inv_strict)
        with pytest.raises(CodecError):
            await host.unload(inv_strict, save_checkpoint=True)
        assert (await host.get_invocation(inv_strict)).resident is True

        # Clean invocation: injected strict encode error and Storage save_checkpoint error.
        inv_clean = await host.create_invocation(
            "simple-fault", invocation_id="fault-clean", input=["ok"]
        )
        await host.run(inv_clean)
        codec.fail_strict_encode = True
        with pytest.raises(CodecError, match="Injected strict"):
            await host.unload(inv_clean, save_checkpoint=True)
        codec.fail_strict_encode = False
        assert (await host.get_invocation(inv_clean)).resident is True

        storage.fail_save_checkpoint = True
        with pytest.raises(StorageError, match="Injected save_checkpoint"):
            await host.unload(inv_clean, save_checkpoint=True)
        storage.fail_save_checkpoint = False
        assert (await host.get_invocation(inv_clean)).resident is True

        # --- 4. Per-ID concurrency: unload(save_checkpoint=True) blocks same-ID interleaving
        #        while OTHER invocations run, checkpoint, unload, and load concurrently! ---
        cp_prior = await host.save_checkpoint(inv_clean)
        save_entered = asyncio.Event()
        save_release = asyncio.Event()
        storage.save_cp_target_id = inv_clean
        storage.save_cp_entered = save_entered
        storage.save_cp_release = save_release

        unload_task = asyncio.create_task(host.unload(inv_clean, save_checkpoint=True))
        await asyncio.wait_for(save_entered.wait(), TEST_TIMEOUT)

        # Every control or management attempt on inv_clean is rejected during unload!
        [sid_clean] = (await host.get_result(inv_clean)).state.suspensions
        for same_id_call in (
            lambda: host.submit(inv_clean),
            lambda: host.run(inv_clean),
            lambda: host.resume(inv_clean, {sid_clean: "sneak"}),
            lambda: host.respond(inv_clean, {sid_clean: "sneak"}),
            lambda: host.pause(inv_clean),
            lambda: host.cancel(inv_clean),
            lambda: host.checkpoint(inv_clean),
            lambda: host.save_checkpoint(inv_clean),
            lambda: host.unload(inv_clean),
            lambda: host.unload(inv_clean, save_checkpoint=True),
        ):
            with pytest.raises(InvocationControlError, match="in progress"):
                await same_id_call()
        with pytest.raises(InvocationAlreadyExistsError):
            await host.load(cp_prior)

        # Meanwhile, OTHER IDs execute, checkpoint, unload, load, and complete freely!
        other_id = await host.create_invocation(
            "simple-fault", invocation_id="parallel-other", input=["free"]
        )
        other_susp = await host.run(other_id)
        assert other_susp.state.status == "suspended"
        other_cp = await host.unload(other_id, save_checkpoint=True)
        assert other_cp is not None
        await host.load(other_cp)
        [other_sid] = (await host.get_result(other_id)).state.suspensions
        other_done = await host.resume(other_id, {other_sid: "done"})
        assert other_done.state.status == "completed"

        # Release inv_clean's save_checkpoint gate -> unload finishes without sneaky mutations!
        save_release.set()
        storage.save_cp_target_id = None
        storage.save_cp_entered = storage.save_cp_release = None
        cp_clean_final = await asyncio.wait_for(unload_task, TEST_TIMEOUT)
        assert cp_clean_final is not None
        assert (await host.get_invocation(inv_clean)).resident is False

        # --- 5. Decode / Storage failures on load release ID reservation; tampered header/body ---
        codec.fail_decode = True
        with pytest.raises(CodecError, match="Injected Codec.decode"):
            await host.load(cp_clean_final)
        codec.fail_decode = False

        storage.fail_get_invocation = True
        with pytest.raises(StorageError, match="Injected get_invocation"):
            await host.load(cp_clean_final)
        storage.fail_get_invocation = False

        # Tampered header & tampered body checkpoints are rejected without blocking valid load.
        valid_cp_rec = await storage.get_checkpoint(cp_clean_final)
        assert valid_cp_rec is not None
        await storage.save_checkpoint(
            CheckpointRecord(
                checkpoint_id="tampered-header",
                invocation_id=inv_clean,
                workflow_id="simple-fault",
                workflow_version="9.9",
                status=valid_cp_rec.status,
                checkpoint=valid_cp_rec.checkpoint,
                progress_version=valid_cp_rec.progress_version,
            )
        )
        with pytest.raises(CheckpointConflictError, match="header"):
            await host.load("tampered-header")

        tampered_body = dict(codec.decode(valid_cp_rec.checkpoint))
        tampered_body["workflow_version"] = "9.9"
        await storage.save_checkpoint(
            CheckpointRecord(
                checkpoint_id="tampered-body",
                invocation_id=inv_clean,
                workflow_id=valid_cp_rec.workflow_id,
                workflow_version=valid_cp_rec.workflow_version,
                status=valid_cp_rec.status,
                checkpoint=codec.encode(tampered_body, strict=True),
                progress_version=valid_cp_rec.progress_version,
            )
        )
        with pytest.raises(CheckpointConflictError, match="body"):
            await host.load("tampered-body")

        # --- 6. Concurrent load of the same invocation ID succeeds AT MOST ONCE! ---
        get_inv_entered = asyncio.Event()
        get_inv_release = asyncio.Event()
        storage.get_inv_entered = get_inv_entered
        storage.get_inv_release = get_inv_release

        load1 = asyncio.create_task(host.load(cp_prior))
        await asyncio.wait_for(get_inv_entered.wait(), TEST_TIMEOUT)
        load2 = asyncio.create_task(host.load(cp_clean_final))
        await asyncio.sleep(0)
        get_inv_release.set()
        storage.get_inv_entered = storage.get_inv_release = None

        outcomes = await asyncio.wait_for(
            asyncio.gather(load1, load2, return_exceptions=True),
            TEST_TIMEOUT,
        )
        successes = [r for r in outcomes if r == inv_clean]
        conflicts = [r for r in outcomes if isinstance(r, InvocationAlreadyExistsError)]
        assert len(successes) == 1
        assert len(conflicts) == 1
        assert (await host.get_invocation(inv_clean)).resident is True

    # --- 7. Host.close() during blocked load cleans up reservation and forbids post-close publish ---
    close_storage = _ControllableStorage(storage.inner)
    await close_storage.inner.save_checkpoint(
        CheckpointRecord(
            checkpoint_id="cp-for-close",
            invocation_id=inv_inflight,
            workflow_id="simple-fault",
            workflow_version="1.0",
            status=cp_rec.status,
            checkpoint=cp_rec.checkpoint,
            progress_version=cp_rec.progress_version,
        )
    )
    gate_in = asyncio.Event()
    gate_out = asyncio.Event()
    close_storage.get_inv_entered = gate_in
    close_storage.get_inv_release = gate_out

    host_closing = Host(
        [wf_simple],
        storage=close_storage,
        bindings={"svc": _TrackableService(1)},
    )
    await host_closing.start()
    blocked_load = asyncio.create_task(host_closing.load("cp-for-close"))
    await asyncio.wait_for(gate_in.wait(), TEST_TIMEOUT)

    await host_closing.close()
    assert host_closing.closed is True
    gate_out.set()
    with pytest.raises(HostStateError, match="closed"):
        await asyncio.wait_for(blocked_load, TEST_TIMEOUT)


async def test_codec_trust_boundary_and_independent_pause_cancel_progress() -> None:
    wf = _make_shared_list_workflow("trust-wf", "1.0")
    storage = MemoryStorage()
    trusted_codec = DefaultCodec(trusted_types=[_StepNote])
    untrusted_codec = DefaultCodec(trusted_modules=("autoagent.core",))

    async with (
        Host(
            [wf],
            storage=storage,
            codec=trusted_codec,
            bindings={"svc": _TrackableService(4)},
        ) as writer_host,
        Host(
            [wf],
            storage=storage,
            codec=untrusted_codec,
            bindings={"svc": _TrackableService(4)},
        ) as restricted_host,
    ):
        # 1. Codec trust boundary is enforced on both get_checkpoint and load.
        inv_id = await writer_host.create_invocation(
            "trust-wf",
            invocation_id="trust-inv",
            input=["a"],
            context={"note": _StepNote("restricted", ["a"])},
        )
        await writer_host.run(inv_id)
        cp_id = await writer_host.unload(inv_id, save_checkpoint=True)
        assert cp_id is not None

        with pytest.raises(CodecError):
            await restricted_host.get_checkpoint(cp_id)
        with pytest.raises(CodecError):
            await restricted_host.load(cp_id)
        # Reservation was released cleanly after restricted_host.load failure;
        # writer_host (with trusted_codec) can still decode and load it.
        decoded = await writer_host.get_checkpoint(cp_id)
        assert isinstance(decoded["context"]["note"], _StepNote)
        await writer_host.load(cp_id)

        # 2. Independent pause on "suspended" transitions to "paused", increments pv (1 -> 2),
        #    and invalidates cp_id saved at pv=1; independent cancel increments pv (2 -> 3).
        paused_res = await writer_host.pause(inv_id)
        assert paused_res.state.status == "paused"
        rec_paused = await storage.get_invocation(inv_id)
        assert rec_paused is not None and rec_paused.progress_version == 2

        cp_paused = await writer_host.unload(inv_id, save_checkpoint=True)
        assert cp_paused is not None
        with pytest.raises(CheckpointConflictError):
            await writer_host.load(cp_id)

        await writer_host.load(cp_paused)
        cancelled_res = await writer_host.cancel(inv_id)
        assert cancelled_res.state.status == "cancelled"
        rec_cancelled = await storage.get_invocation(inv_id)
        assert rec_cancelled is not None and rec_cancelled.progress_version == 3

        await writer_host.unload(inv_id)
        with pytest.raises(CheckpointConflictError, match="terminal"):
            await writer_host.load(cp_paused)


# ---------------------------------------------------------------------------
# 6. Review Round 1 Regressions (R1, R2, R3)
# ---------------------------------------------------------------------------


async def test_r1_partial_respond_preserves_history_consistency_across_failed_boundaries() -> (
    None
):
    wf_dual = _make_two_branch_suspend_workflow("dual-susp", "1.0")

    # Multi-turn workflow whose prior consistent history can be "suspended" (with committed
    # output at exit "p1") before a second boundary ("suspended" with two new suspensions
    # and committed output at exit "p2") fails to persist, followed by a third stable boundary.
    def turn1_op(x: int) -> int | Suspension:
        return RuntimeAPI.current().suspend(request={"turn": 1, "x": x}, output=x)

    def turn1_cont(x: int, r: int) -> int:
        return x + r

    def turn2_a(x: int) -> int | Suspension:
        return RuntimeAPI.current().suspend(
            request={"turn": 2, "branch": "a"}, output=x
        )

    def turn2_a_cont(x: int, r: int) -> int:
        return x + r

    def turn2_b(x: int) -> int | Suspension:
        return RuntimeAPI.current().suspend(
            continuation="cb",
            request={"turn": 2, "branch": "b"},
            output=x,
        )

    def turn2_b_cont(x: int, r: int) -> int | Suspension:
        return RuntimeAPI.current().suspend(
            continuation="turn3",
            request={"turn": 3, "branch": "b"},
            output=x + r,
        )

    def turn3_b_cont(x: int, r: int) -> int:
        return x + r

    wf_multi = Workflow(
        id="multi-turn-r1",
        version="1.0",
        nodes=(
            Node("p1", Operator("t1", turn1_op, continuations={"c1": turn1_cont})),
            Node("p1_out", Operator("id1", lambda x: x)),
            Node("mid", Operator("mid_op", lambda x: x * 10)),
            Node("p2_out", Operator("id2", lambda x: x)),
            Node("b_a", Operator("t2a", turn2_a, continuations={"ca": turn2_a_cont})),
            Node(
                "b_b",
                Operator(
                    "t2b",
                    turn2_b,
                    continuations={"cb": turn2_b_cont, "turn3": turn3_b_cont},
                ),
            ),
        ),
        edges=(
            Edge("e_p1_exit", "p1", "p1_out"),
            Edge("e_p1_mid", "p1", "mid"),
            Edge("e_mid_p2", "mid", "p2_out"),
            Edge("e_mid_a", "mid", "b_a"),
            Edge("e_mid_b", "mid", "b_b"),
        ),
    )

    storage = _ControllableStorage()
    async with Host([wf_dual, wf_multi], storage=storage) as host:
        # --- A. Previous consistent history is "created" (pv=0) ---
        inv_created = await host.create_invocation(
            "dual-susp", invocation_id="r1-created", input=2
        )
        storage.fail_update_invocation = True
        res_c = await host.run(inv_created)
        storage.fail_update_invocation = False
        assert res_c.state.status == "suspended"
        c_s1, _c_s2 = sorted(res_c.state.suspensions)

        err_c = (await host.get_invocation(inv_created)).last_save_error
        assert err_c is not None and err_c.operation == "boundary"
        updates_before = storage.update_invocation_calls

        # Partial respond MUST NOT patch stale "created" row with suspension or pv=2!
        await host.respond(inv_created, {c_s1: 10})
        assert storage.update_invocation_calls == updates_before
        assert (await host.get_invocation(inv_created)).suspension_count == 1
        assert (await host.get_invocation(inv_created)).last_save_error == err_c
        with pytest.raises(StorageConflictError):
            await host.save_checkpoint(inv_created)
        with pytest.raises(StorageConflictError):
            await host.unload(inv_created, save_checkpoint=True)

        # Ordinary unload still succeeds; history remains consistent "created" (pv=0, 0 suspensions).
        assert await host.unload(inv_created) is None
        hist_c = await host.get_invocation(inv_created, include_data=True)
        rec_c = await storage.get_invocation(inv_created)
        assert rec_c is not None
        assert hist_c.resident is False
        assert hist_c.status == "created"
        assert hist_c.suspension_count == 0
        assert hist_c.last_save_error is None
        assert hist_c.data is not None
        assert hist_c.data.status == "created"
        assert hist_c.data.suspensions == ()
        assert hist_c.data.outputs == {}
        assert rec_c.status == "created"
        assert rec_c.suspensions == ()
        assert rec_c.outputs == {}
        assert rec_c.progress_version == 0

        # --- B. Previous consistent history is "suspended" (pv=1) ---
        inv_susp = await host.create_invocation(
            "multi-turn-r1", invocation_id="r1-susp", input=5
        )
        r_t1 = await host.run(inv_susp)
        assert r_t1.state.status == "suspended"
        [sid_t1] = r_t1.state.suspensions
        rec_t1 = await storage.get_invocation(inv_susp)
        assert rec_t1 is not None
        assert rec_t1.status == "suspended"
        assert rec_t1.progress_version == 1
        assert [s.id for s in rec_t1.suspensions] == [sid_t1]
        assert rec_t1.outputs == {}

        # Turn 2 commits p1_out=7 and p2_out=70 and suspends on b_a & b_b, but save FAILS!
        storage.fail_update_invocation = True
        r_t2 = await host.resume(inv_susp, {sid_t1: 2})
        storage.fail_update_invocation = False
        assert r_t2.state.status == "suspended"
        assert dict(r_t2.outputs) == {"p1_out": 7, "p2_out": 70}
        t2_by_branch = {
            info.request["branch"]: sid for sid, info in r_t2.state.suspensions.items()
        }
        sid_a, sid_b = t2_by_branch["a"], t2_by_branch["b"]

        err_t2 = (await host.get_invocation(inv_susp)).last_save_error
        assert err_t2 is not None and err_t2.operation == "boundary"
        updates_before_t2_resp = storage.update_invocation_calls

        # Partial respond on turn 2 MUST NOT mix turn-2 suspension into turn-1 record!
        await host.respond(inv_susp, {sid_a: 3})
        assert storage.update_invocation_calls == updates_before_t2_resp
        rec_after_t2_resp = await storage.get_invocation(inv_susp)
        assert rec_after_t2_resp is not None
        assert rec_after_t2_resp.status == "suspended"
        assert rec_after_t2_resp.progress_version == 1
        assert [s.id for s in rec_after_t2_resp.suspensions] == [sid_t1]
        assert rec_after_t2_resp.outputs == {}
        assert (await host.get_invocation(inv_susp)).last_save_error == err_t2
        with pytest.raises(StorageConflictError):
            await host.save_checkpoint(inv_susp)
        with pytest.raises(StorageConflictError):
            await host.unload(inv_susp, save_checkpoint=True)

        # Next full boundary (turn 3 suspended) SUCCEEDS -> restores consistency & clears error!
        r_t3 = await host.resume(inv_susp, {sid_b: 4})
        assert r_t3.state.status == "suspended"
        [sid_t3] = r_t3.state.suspensions
        rec_t3 = await storage.get_invocation(inv_susp)
        assert rec_t3 is not None
        assert rec_t3.status == "suspended"
        assert rec_t3.progress_version == 4
        assert [s.id for s in rec_t3.suspensions] == [sid_t3]
        assert rec_t3.outputs == {"p1_out": 7, "p2_out": 70, "b_a": 73}
        assert (await host.get_invocation(inv_susp)).last_save_error is None
        cp_t3 = await host.unload(inv_susp, save_checkpoint=True)
        assert cp_t3 is not None
        await host.load(cp_t3)
        r_t3_done = await host.resume(inv_susp, {sid_t3: 6})
        assert r_t3_done.state.status == "completed"
        assert dict(r_t3_done.outputs) == {
            "p1_out": 7,
            "p2_out": 70,
            "b_a": 73,
            "b_b": 80,
        }

        # --- C. Respond arrives WHILE full boundary write is still IN FLIGHT ---
        # C1: In-flight boundary SUCCEEDS -> queued respond executes right after and persists!
        inv_ok = await host.create_invocation(
            "dual-susp", invocation_id="r1-inflight-ok", input=3
        )
        entered_ok = asyncio.Event()
        release_ok = asyncio.Event()
        storage.update_entered = entered_ok
        storage.update_release = release_ok

        await host.submit(inv_ok)
        await asyncio.wait_for(entered_ok.wait(), TEST_TIMEOUT)
        ok_s1, ok_s2 = sorted((await host.get_result(inv_ok)).state.suspensions)
        resp_ok_task = asyncio.create_task(host.respond(inv_ok, {ok_s1: 5}))
        await asyncio.sleep(0)
        assert not resp_ok_task.done()

        storage.update_entered = storage.update_release = None
        release_ok.set()
        await asyncio.wait_for(resp_ok_task, TEST_TIMEOUT)
        rec_ok = await storage.get_invocation(inv_ok)
        assert rec_ok is not None
        assert rec_ok.status == "suspended"
        assert [s.id for s in rec_ok.suspensions] == [ok_s2]
        assert rec_ok.progress_version == 2
        assert (await host.get_invocation(inv_ok)).last_save_error is None
        cp_ok = await host.save_checkpoint(inv_ok)
        cp_ok_rec = await storage.get_checkpoint(cp_ok)
        assert cp_ok_rec is not None and cp_ok_rec.progress_version == 2

        # C2: In-flight boundary FAILS (only 1st update fails) -> queued respond MUST skip!
        inv_fail = await host.create_invocation(
            "dual-susp", invocation_id="r1-inflight-fail", input=3
        )
        entered_fail = asyncio.Event()
        release_fail = asyncio.Event()
        storage.update_entered = entered_fail
        storage.update_release = release_fail
        storage.fail_next_update_count = (
            1  # Only boundary #1 fails; respond would succeed if run!
        )

        await host.submit(inv_fail)
        await asyncio.wait_for(entered_fail.wait(), TEST_TIMEOUT)
        f_s1, f_s2 = sorted((await host.get_result(inv_fail)).state.suspensions)
        resp_fail_task = asyncio.create_task(host.respond(inv_fail, {f_s1: 5}))
        await asyncio.sleep(0)
        assert not resp_fail_task.done()

        updates_at_gate = storage.update_invocation_calls
        storage.update_entered = storage.update_release = None
        release_fail.set()
        await asyncio.wait_for(resp_fail_task, TEST_TIMEOUT)
        # Respond saw boundary #1 failed and skipped calling storage.update_invocation!
        assert storage.update_invocation_calls == updates_at_gate
        rec_fail = await storage.get_invocation(inv_fail)
        assert rec_fail is not None
        assert rec_fail.status == "created"
        assert rec_fail.suspensions == ()
        assert rec_fail.progress_version == 0
        det_fail = await host.get_invocation(inv_fail)
        assert det_fail.suspension_count == 1
        assert det_fail.last_save_error is not None
        assert det_fail.last_save_error.operation == "boundary"
        with pytest.raises(StorageConflictError):
            await host.save_checkpoint(inv_fail)
        # Subsequent full boundary restores consistency!
        done_fail = await host.resume(inv_fail, {f_s2: 4})
        assert done_fail.state.status == "completed"
        rec_fail_done = await storage.get_invocation(inv_fail)
        assert rec_fail_done is not None
        assert rec_fail_done.status == "completed"
        assert rec_fail_done.progress_version == 3
        assert (await host.get_invocation(inv_fail)).last_save_error is None


async def test_r2_get_invocation_across_unload_reload_and_symmetric_load() -> None:
    wf = _make_two_branch_suspend_workflow("dual-susp", "1.0")
    storage = _ControllableStorage()
    spy_codec = _CountingCodec()

    async with Host([wf], storage=storage, codec=spy_codec) as host:
        inv_id = await host.create_invocation(
            "dual-susp", invocation_id="r2-inv", input=2
        )
        await host.run(inv_id)
        cp_id = await host.save_checkpoint(inv_id)

        # 1. Resident get_invocation(include_data=True) -> unload while awaiting -> release!
        entered1, release1 = asyncio.Event(), asyncio.Event()
        storage.get_inv_entered, storage.get_inv_release = entered1, release1
        query1 = asyncio.create_task(host.get_invocation(inv_id, include_data=True))
        await asyncio.wait_for(entered1.wait(), TEST_TIMEOUT)
        assert await host.unload(inv_id) is None
        storage.get_inv_entered = storage.get_inv_release = None
        release1.set()

        det1 = await asyncio.wait_for(query1, TEST_TIMEOUT)
        assert det1.resident is False
        assert det1.status == "suspended"
        assert det1.suspension_count == 2
        assert det1.last_save_error is None
        assert det1.data is not None and det1.data.status == "suspended"

        # 2. Symmetric: non-resident get_invocation(include_data=False) -> load while awaiting!
        entered2, release2 = asyncio.Event(), asyncio.Event()
        storage.get_inv_entered, storage.get_inv_release = entered2, release2
        jv_before = spy_codec.json_view_calls
        query2 = asyncio.create_task(host.get_invocation(inv_id, include_data=False))
        await asyncio.wait_for(entered2.wait(), TEST_TIMEOUT)
        storage.get_inv_entered = storage.get_inv_release = None
        await host.load(cp_id)
        release2.set()

        det2 = await asyncio.wait_for(query2, TEST_TIMEOUT)
        assert det2.resident is True
        assert det2.status == "suspended"
        assert det2.data is None
        assert spy_codec.json_view_calls == jv_before

        # 3. Resident get_invocation(include_data=True) -> unload + reload same ID while awaiting!
        entered3, release3 = asyncio.Event(), asyncio.Event()
        storage.get_inv_entered, storage.get_inv_release = entered3, release3
        query3 = asyncio.create_task(host.get_invocation(inv_id, include_data=True))
        await asyncio.wait_for(entered3.wait(), TEST_TIMEOUT)
        assert await host.unload(inv_id) is None
        storage.get_inv_entered = storage.get_inv_release = None
        await host.load(cp_id)
        release3.set()

        det3 = await asyncio.wait_for(query3, TEST_TIMEOUT)
        assert det3.resident is True
        assert det3.status == "suspended"
        assert det3.suspension_count == 2
        assert det3.data is not None and det3.data.status == "suspended"

        # 4. Symmetric: non-resident get_invocation(include_data=True) -> load while awaiting!
        assert await host.unload(inv_id) is None
        entered4, release4 = asyncio.Event(), asyncio.Event()
        storage.get_inv_entered, storage.get_inv_release = entered4, release4
        query4 = asyncio.create_task(host.get_invocation(inv_id, include_data=True))
        await asyncio.wait_for(entered4.wait(), TEST_TIMEOUT)
        storage.get_inv_entered = storage.get_inv_release = None
        await host.load(cp_id)
        release4.set()

        det4 = await asyncio.wait_for(query4, TEST_TIMEOUT)
        assert det4.resident is True
        assert det4.status == "suspended"
        assert det4.data is not None and det4.data.status == "suspended"

        # 5. Real Storage read error is NEVER masked (even if unloaded during the read)!
        entered5, release5 = asyncio.Event(), asyncio.Event()
        storage.get_inv_entered, storage.get_inv_release = entered5, release5
        storage.fail_get_invocation = True
        query5 = asyncio.create_task(host.get_invocation(inv_id, include_data=True))
        await asyncio.wait_for(entered5.wait(), TEST_TIMEOUT)
        assert await host.unload(inv_id) is None
        storage.get_inv_entered = storage.get_inv_release = None
        release5.set()

        with pytest.raises(StorageError, match="Injected get_invocation"):
            await asyncio.wait_for(query5, TEST_TIMEOUT)
        storage.fail_get_invocation = False


async def test_r3_unload_interleaved_with_cancelled_and_completed_pause_waiters() -> (
    None
):
    async def _wait_for_paused(target_host: Host, target_id: str) -> None:
        while (await target_host.get_result(target_id)).state.status != "paused":
            await asyncio.sleep(0)

    def _make_gated_wf(
        wf_id: str, start_ev: asyncio.Event, go_ev: asyncio.Event
    ) -> Workflow:
        async def _gated(x: int) -> int:
            start_ev.set()
            await go_ev.wait()
            return x + 1

        return Workflow(
            id=wf_id,
            version="1.0",
            nodes=(
                Node("a", Operator("op1", _gated)),
                Node("b", Operator("op2", lambda x: x * 2)),
            ),
            edges=(Edge("e", "a", "b"),),
        )

    # --- A. Exact R3 scenario (No Storage, 3 repeated rounds) ---
    for idx in range(3):
        start, go = asyncio.Event(), asyncio.Event()
        wf = _make_gated_wf(f"r3-gated-{idx}", start, go)
        async with Host([wf]) as host:
            key = await host.create_invocation(f"r3-gated-{idx}", input=1)
            await host.submit(key)
            await asyncio.wait_for(start.wait(), TEST_TIMEOUT)
            pausing = asyncio.create_task(host.pause(key))
            await asyncio.sleep(0)
            go.set()
            await asyncio.wait_for(_wait_for_paused(host, key), TEST_TIMEOUT)
            assert pausing.cancel()
            await asyncio.wait_for(host.unload(key), TEST_TIMEOUT)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pausing, TEST_TIMEOUT)

    # --- B. With Storage: unload(save_checkpoint=True) + immediate load under SAME ID ---
    #        Test BOTH cancelled waiter AND uncancelled late-waking waiter:
    #        neither may duplicate-save or alter the newly loaded instance's progress!
    for cancel_waiter in (True, False):
        start_s, go_s = asyncio.Event(), asyncio.Event()
        wf_s = _make_gated_wf("r3-storage", start_s, go_s)
        storage = _ControllableStorage()
        async with Host([wf_s], storage=storage) as host:
            key = await host.create_invocation(
                "r3-storage", invocation_id="r3-reload-id", input=5
            )
            await host.submit(key)
            await asyncio.wait_for(start_s.wait(), TEST_TIMEOUT)
            pausing = asyncio.create_task(host.pause(key))
            await asyncio.sleep(0)
            go_s.set()
            await asyncio.wait_for(_wait_for_paused(host, key), TEST_TIMEOUT)
            if cancel_waiter:
                assert pausing.cancel()

            cp_id = await asyncio.wait_for(
                host.unload(key, save_checkpoint=True), TEST_TIMEOUT
            )
            assert cp_id is not None
            assert await asyncio.wait_for(host.load(cp_id), TEST_TIMEOUT) == key

            updates_after_load = storage.update_invocation_calls
            if cancel_waiter:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(pausing, TEST_TIMEOUT)
            else:
                late_res = await asyncio.wait_for(pausing, TEST_TIMEOUT)
                assert late_res.state.status == "paused"

            # Zero duplicate Storage updates, and reloaded instance retains pv=1 & completes cleanly!
            assert storage.update_invocation_calls == updates_after_load
            rec_mid = await storage.get_invocation(key)
            assert rec_mid is not None and rec_mid.progress_version == 1
            assert (await host.get_invocation(key)).resident is True
            done_res = await asyncio.wait_for(host.run(key), TEST_TIMEOUT)
            assert done_res.state.status == "completed"
            assert dict(done_res.outputs) == {"b": 12}
            rec_end = await storage.get_invocation(key)
            assert rec_end is not None and rec_end.progress_version == 2

    # --- C. Active foreground run cancellation STILL persists new terminal "cancelled" state ---
    c_start, c_hold = asyncio.Event(), asyncio.Event()

    async def _cancellable_op(x: int) -> int:
        c_start.set()
        await c_hold.wait()
        return x

    wf_cancel = Workflow(
        id="r3-cancel-persist",
        version="1.0",
        nodes=(Node("a", Operator("op", _cancellable_op)),),
        edges=(),
    )
    cancel_storage = _ControllableStorage()
    async with Host([wf_cancel], storage=cancel_storage) as host:
        cid = await host.create_invocation(
            "r3-cancel-persist", invocation_id="r3-fg-cancel", input=1
        )
        fg_task = asyncio.create_task(host.run(cid))
        await asyncio.wait_for(c_start.wait(), TEST_TIMEOUT)
        assert fg_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(fg_task, TEST_TIMEOUT)

        rec_cancelled = await cancel_storage.get_invocation(cid)
        assert rec_cancelled is not None
        assert rec_cancelled.status == "cancelled"
        assert rec_cancelled.progress_version == 1


# ---------------------------------------------------------------------------
# 7. Review Round 2 Regression (R4)
# ---------------------------------------------------------------------------


async def test_r4_shared_failing_boundary_waiters_share_save_signal_and_cancel_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoagent.core.runtime.runtime as core_runtime

    real_settle = core_runtime._settle_slot

    async def _run_shared_fault_case(*, cancel_pause_waiter: bool) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        upd_entered, upd_release = asyncio.Event(), asyncio.Event()
        fault = RuntimeError(f"r4-fault-{cancel_pause_waiter}")

        async def _op(x: int) -> int:
            started.set()
            await release.wait()
            return x + 1

        def _faulty_settle(*args: Any, **kwargs: Any) -> Any:
            raise fault

        wf = Workflow(
            id="r4-shared-fault",
            version="1.0",
            nodes=(Node("a", Operator("op", _op)),),
            edges=(),
        )
        storage = _ControllableStorage()
        storage.update_entered = upd_entered
        storage.update_release = upd_release

        async with Host([wf], storage=storage) as host:
            inv_id = await host.create_invocation(
                "r4-shared-fault", invocation_id="r4-inv", input=1
            )
            run_task = asyncio.create_task(host.run(inv_id))
            pause_task: asyncio.Task[Any] | None = None
            try:
                await asyncio.wait_for(started.wait(), TEST_TIMEOUT)
                pause_task = asyncio.create_task(host.pause(inv_id))
                await asyncio.sleep(0)

                monkeypatch.setattr(core_runtime, "_settle_slot", _faulty_settle)
                release.set()
                await asyncio.wait_for(upd_entered.wait(), TEST_TIMEOUT)
                monkeypatch.setattr(core_runtime, "_settle_slot", real_settle)

                # While Storage update_invocation is blocked, NEITHER run nor pause may finish!
                for _ in range(5):
                    await asyncio.sleep(0)
                assert not run_task.done()
                assert not pause_task.done()
                mid_rec = await storage.get_invocation(inv_id)
                assert mid_rec is not None and mid_rec.status == "created"

                if cancel_pause_waiter:
                    # Cancelling one waiter propagates CancelledError promptly WITHOUT
                    # cancelling the shared boundary save or the other waiter!
                    assert pause_task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(pause_task, TEST_TIMEOUT)
                    for _ in range(3):
                        await asyncio.sleep(0)
                    assert not run_task.done()

                    upd_release.set()
                    with pytest.raises(RuntimeError) as run_exc:
                        await asyncio.wait_for(run_task, TEST_TIMEOUT)
                    assert run_exc.value is fault
                else:
                    upd_release.set()
                    with pytest.raises(RuntimeError) as run_exc:
                        await asyncio.wait_for(run_task, TEST_TIMEOUT)
                    with pytest.raises(RuntimeError) as pause_exc:
                        await asyncio.wait_for(pause_task, TEST_TIMEOUT)
                    assert run_exc.value is fault
                    assert pause_exc.value is fault

                # Single update_invocation call, final status="failed", progress_version=1!
                assert storage.update_invocation_calls == 1
                final_rec = await storage.get_invocation(inv_id)
                assert final_rec is not None
                assert final_rec.status == "failed"
                assert final_rec.progress_version == 1
            finally:
                monkeypatch.setattr(core_runtime, "_settle_slot", real_settle)
                release.set()
                upd_release.set()
                pending = [t for t in (run_task, pause_task) if t is not None]
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

    # Run 3 deterministic rounds for shared waiting + cancel isolation check.
    for _ in range(3):
        await _run_shared_fault_case(cancel_pause_waiter=False)
    await _run_shared_fault_case(cancel_pause_waiter=True)
