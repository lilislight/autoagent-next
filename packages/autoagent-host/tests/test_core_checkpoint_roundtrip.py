"""Phase 3.3 real Core Checkpoint round-trip, shared-reference, and recovery tests."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel

from autoagent.core import (
    ContextPatch,
    Edge,
    ErrorInfo,
    Invocation,
    LoopIteration,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeAPI,
    RuntimeEvent,
    Suspension,
    Workflow,
    WorkflowCompiler,
)
from autoagent.host import (
    NOT_SAVED,
    CheckpointRecord,
    CodecError,
    DefaultCodec,
    InvocationRecord,
    MemoryStorage,
    StorageOptions,
    WorkflowRecord,
)

TEST_TIMEOUT = 5.0


class _NoteModel(BaseModel):
    label: str
    log: list[str]


@dataclass
class _CounterDC:
    step: int
    log: list[str]


class _CheckpointHistoryModel(BaseModel):
    post_init_calls: ClassVar[int] = 0
    items: list[str]

    def model_post_init(self, context: Any) -> None:
        _CheckpointHistoryModel.post_init_calls += 1
        self.items.append("created")


@dataclass
class _CheckpointFloatData:
    count: float


class _RuntimeDep:
    def __init__(self, factor: int) -> None:
        self.factor = factor
        self.calls = 0


def _json_roundtrip(encoded: Any) -> Any:
    return json.loads(json.dumps(encoded, allow_nan=False))


async def _persist_and_reload_checkpoint(
    storage: MemoryStorage,
    codec: DefaultCodec,
    *,
    checkpoint_id: str,
    native_cp: dict[str, Any],
    created_at: int = 1000,
) -> dict[str, Any]:
    """Full Phase 3.3 pipeline: strict encode -> JSON dumps/loads -> Storage -> decode."""
    encoded = codec.encode(native_cp, strict=True)
    wire = _json_roundtrip(encoded)
    record = CheckpointRecord(
        checkpoint_id=checkpoint_id,
        invocation_id=native_cp["invocation_id"],
        workflow_id=native_cp["workflow_id"],
        workflow_version=native_cp["workflow_version"],
        status=native_cp["status"],
        checkpoint=wire,
        created_at=created_at,
    )
    await storage.save_checkpoint(record)
    loaded = await storage.get_checkpoint(checkpoint_id)
    assert loaded is not None
    assert loaded.checkpoint_id == checkpoint_id
    decoded = codec.decode(loaded.checkpoint)
    assert type(decoded) is dict
    return decoded


# ---------------------------------------------------------------------------
# 1. created boundary + bindings re-injection
# ---------------------------------------------------------------------------


async def test_core_checkpoint_roundtrip_created_with_rebound_bindings() -> None:
    def compute(value: int) -> int:
        dep: _RuntimeDep = RuntimeAPI.current().bindings["dep"]
        dep.calls += 1
        return value * dep.factor

    wf = Workflow(
        id="cp-created",
        version="1.0",
        nodes=(Node("exit", Operator("mul", compute)),),
        edges=(),
    )
    ir = WorkflowCompiler().compile(wf)
    storage = MemoryStorage()
    codec = DefaultCodec()
    await storage.save_workflow(WorkflowRecord.from_ir(ir, created_at=10))

    orig_dep = _RuntimeDep(factor=10)
    inv = Invocation(ir, input=7, context={"seed": "abc"}, bindings={"dep": orig_dep})
    native_cp = inv.checkpoint()
    assert native_cp["status"] == "created"

    decoded_cp = await _persist_and_reload_checkpoint(
        storage, codec, checkpoint_id="cp-created-1", native_cp=native_cp
    )
    # Re-inject fresh runtime bindings on recovery (bindings are never persisted).
    new_dep = _RuntimeDep(factor=3)
    restored = Invocation.from_checkpoint(ir, decoded_cp, bindings={"dep": new_dep})
    result = await restored.run()

    assert result.state.status == "completed"
    assert dict(result.outputs) == {"exit": 21}
    assert dict(result.context) == {"seed": "abc"}
    assert orig_dep.calls == 0
    assert new_dep.calls == 1


# ---------------------------------------------------------------------------
# 2. paused boundary with Map, int-keyed slots, event_progress & bindings
# ---------------------------------------------------------------------------


async def test_core_checkpoint_roundtrip_paused_map_with_event_progress() -> None:
    second_entered = asyncio.Event()
    second_release = asyncio.Event()
    allow_block = True

    async def process_item(item: int) -> int:
        dep: _RuntimeDep = RuntimeAPI.current().bindings["dep"]
        dep.calls += 1
        if item == 2 and allow_block:
            second_entered.set()
            await second_release.wait()
        return item * dep.factor

    def bind_ctx(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"total": sum(ctx.output)})

    wf = Workflow(
        id="cp-paused-map",
        version="2.0",
        nodes=(
            Node(
                "mapped",
                Operator("proc", process_item),
                map=Map(max_concurrency=1),
                output_binding=bind_ctx,
            ),
        ),
        edges=(),
    )
    ir = WorkflowCompiler().compile(wf)
    storage = MemoryStorage()
    codec = DefaultCodec()

    events_before: list[RuntimeEvent] = []
    dep1 = _RuntimeDep(factor=10)
    inv = Invocation(
        ir,
        input=[1, 2, 3],
        bindings={"dep": dep1},
        runtime_event_handler=events_before.append,
        runtime_event_level="standard",
    )
    run_task = asyncio.create_task(inv.run())
    await asyncio.wait_for(second_entered.wait(), TEST_TIMEOUT)
    pause_task = asyncio.create_task(inv.pause())
    second_release.set()
    paused_res, _ = await asyncio.wait_for(
        asyncio.gather(pause_task, run_task), TEST_TIMEOUT
    )
    assert paused_res.state.status == "paused"

    native_cp = inv.checkpoint()
    assert native_cp["status"] == "paused"
    assert native_cp["event_progress"] is not None
    # Verify real int keys exist in Map slots before round-trip.
    occ_key = ("mapped", ())
    assert all(type(k) is int for k in native_cp["executions"][occ_key]["output_slots"])
    assert all(type(k) is int for k in native_cp["executions"][occ_key]["input_slots"])

    decoded_cp = await _persist_and_reload_checkpoint(
        storage, codec, checkpoint_id="cp-map-1", native_cp=native_cp
    )
    assert all(
        type(k) is int for k in decoded_cp["executions"][occ_key]["output_slots"]
    )
    assert all(type(k) is int for k in decoded_cp["executions"][occ_key]["input_slots"])

    allow_block = False
    events_after: list[RuntimeEvent] = []
    dep2 = _RuntimeDep(factor=10)
    restored = Invocation.from_checkpoint(
        ir,
        decoded_cp,
        bindings={"dep": dep2},
        runtime_event_handler=events_after.append,
        runtime_event_level="standard",
    )
    final = await restored.run()

    assert final.state.status == "completed"
    assert dict(final.outputs) == {"mapped": [10, 20, 30]}
    assert dict(final.context) == {"total": 60}
    # Sequence high-water mark continued monotonically across checkpoint recovery.
    assert events_after[0].sequence == events_before[-1].sequence + 1
    assert dep1.calls == 2
    assert dep2.calls == 1


# ---------------------------------------------------------------------------
# 3. suspended boundary inside Loop (LoopIteration keys) + ErrorInfo
# ---------------------------------------------------------------------------


async def test_core_checkpoint_roundtrip_suspended_loop_and_error_info() -> None:
    def loop_step(val: int) -> int | Suspension:
        if val == 1:
            return RuntimeAPI.current().suspend(
                request={"need_delta": True, "at": val}, output=val
            )
        return val + 1

    def loop_cont(val: int, delta: int) -> int:
        return val + delta

    def fail_side(val: int) -> int:
        raise ValueError(f"side failed on {val}")

    wf = Workflow(
        id="cp-loop-susp",
        version="1.0",
        failure_policy="continue_running_branch",
        nodes=(
            Node("seed", Operator("id", lambda x: x)),
            Node(
                "body",
                Operator("step", loop_step, continuations={"cont": loop_cont}),
            ),
            Node("done", Operator("fin", lambda x: x * 10)),
            Node("side_fail", Operator("boom", fail_side)),
        ),
        edges=(
            Edge("e_enter", "seed", "body"),
            Edge("e_back", "body", "body", condition=lambda ctx: ctx.output < 3),
            Edge("e_exit", "body", "done", condition=lambda ctx: ctx.output >= 3),
            Edge("e_side", "seed", "side_fail"),
        ),
    )
    ir = WorkflowCompiler().compile(wf)
    storage = MemoryStorage()
    codec = DefaultCodec()

    # Resident baseline execution
    resident = Invocation(ir, input=0)
    res_susp = await resident.run()
    assert res_susp.state.status == "suspended"
    [res_sid] = res_susp.state.suspensions
    res_final = await resident.resume({res_sid: 2})

    # Checkpoint round-trip execution
    inv = Invocation(ir, input=0)
    susp = await inv.run()
    assert susp.state.status == "suspended"
    [sid] = susp.state.suspensions

    native_cp = inv.checkpoint()
    # Confirm real LoopIteration composite keys and real ErrorInfo exist in checkpoint!
    assert any(
        len(scope) > 0 and isinstance(scope[0], LoopIteration)
        for _, scope in native_cp["occurrences"]
    )
    assert len(native_cp["errors"]) == 1
    assert type(native_cp["errors"][0]) is ErrorInfo

    decoded_cp = await _persist_and_reload_checkpoint(
        storage, codec, checkpoint_id="cp-loop-1", native_cp=native_cp
    )
    assert type(decoded_cp["errors"][0]) is ErrorInfo

    restored = Invocation.from_checkpoint(ir, decoded_cp)
    cp_final = await restored.resume({sid: 2})

    assert cp_final.state.status == res_final.state.status == "failed"
    assert dict(cp_final.outputs) == dict(res_final.outputs) == {"done": 30}
    assert cp_final.errors == res_final.errors


# ---------------------------------------------------------------------------
# 4. Shared Reference Regression (Input + Context.history + Suspension Output)
# ---------------------------------------------------------------------------


async def test_core_checkpoint_preserves_shared_list_across_input_context_and_suspension() -> (
    None
):
    def suspend_with_shared(history: list[str]) -> Suspension:
        return RuntimeAPI.current().suspend(request="append-item", output=history)

    def append_in_continuation(history: list[str], extra: str) -> list[str]:
        history.append(extra)
        return list(history)

    wf = Workflow(
        id="cp-shared-ref",
        version="1.0",
        nodes=(
            Node(
                "exit",
                Operator(
                    "shared",
                    suspend_with_shared,
                    continuations={"append": append_in_continuation},
                ),
            ),
        ),
        edges=(),
    )
    ir = WorkflowCompiler().compile(wf)
    storage = MemoryStorage()
    codec = DefaultCodec()

    # 1. Direct resident baseline
    res_history = ["seed"]
    inv_resident = Invocation(ir, input=res_history, context={"history": res_history})
    r_susp = await inv_resident.run()
    assert r_susp.state.status == "suspended"
    [r_sid] = r_susp.state.suspensions
    r_final = await inv_resident.resume({r_sid: "approved-entry"})
    assert r_final.state.status == "completed"
    assert dict(r_final.outputs) == {"exit": ["seed", "approved-entry"]}
    assert r_final.context["history"] == ["seed", "approved-entry"]

    # 2. Checkpoint -> strict encode -> JSON dumps/loads -> MemoryStorage -> decode -> recover
    cp_history = ["seed"]
    inv_cp = Invocation(ir, input=cp_history, context={"history": cp_history})
    c_susp = await inv_cp.run()
    assert c_susp.state.status == "suspended"
    [c_sid] = c_susp.state.suspensions

    native_cp = inv_cp.checkpoint()
    assert native_cp["context"]["history"] is native_cp["waiting"][c_sid]["output"]

    decoded_cp = await _persist_and_reload_checkpoint(
        storage, codec, checkpoint_id="cp-shared-1", native_cp=native_cp
    )
    # Verify shared list identity survived JSON round-trip & MemoryStorage!
    assert decoded_cp["context"]["history"] is decoded_cp["waiting"][c_sid]["output"]
    if "input" in decoded_cp:
        assert decoded_cp["input"] is decoded_cp["context"]["history"]

    restored = Invocation.from_checkpoint(ir, decoded_cp)
    c_final = await restored.resume({c_sid: "approved-entry"})

    # Both output AND Context.history MUST match direct resident execution!
    assert c_final.state.status == "completed"
    assert (
        dict(c_final.outputs)
        == dict(r_final.outputs)
        == {"exit": ["seed", "approved-entry"]}
    )
    assert (
        c_final.context["history"]
        == r_final.context["history"]
        == [
            "seed",
            "approved-entry",
        ]
    )


# ---------------------------------------------------------------------------
# 5. save_context=False keeps Checkpoint complete & unrecoverable values rejected
# ---------------------------------------------------------------------------


async def test_save_context_false_does_not_trim_checkpoint_and_opaque_fails_strict() -> (
    None
):
    def suspend_op(val: int) -> Suspension:
        return RuntimeAPI.current().suspend(request="continue", output=val)

    def cont_op(val: int, delta: int) -> int:
        return val + delta

    wf = Workflow(
        id="cp-ctx-opt",
        version="1.0",
        nodes=(
            Node(
                "exit",
                Operator("op", suspend_op, continuations={"cont": cont_op}),
            ),
        ),
        edges=(),
    )
    ir = WorkflowCompiler().compile(wf)
    storage = MemoryStorage()
    codec = DefaultCodec(trusted_modules=(__name__,))

    shared_log = ["init"]
    note = _NoteModel.model_construct(label="n1", log=shared_log)
    counter = _CounterDC(step=1, log=shared_log)

    inv = Invocation(
        ir,
        input=10,
        context={"note": note, "counter": counter, "log": shared_log},
    )
    susp = await inv.run()
    assert susp.state.status == "suspended"
    [sid] = susp.state.suspensions

    # Save InvocationRecord with default StorageOptions (save_context=False).
    opts = StorageOptions(save_context=False)
    inv_rec = InvocationRecord.from_result(
        susp,
        workflow_id="cp-ctx-opt",
        workflow_version="1.0",
        created_at=100,
        input=10,
        storage_options=opts,
        codec=codec,
    )
    await storage.create_invocation(inv_rec)
    stored_inv = await storage.get_invocation(inv.id)
    assert stored_inv is not None
    assert stored_inv.context is NOT_SAVED

    # Checkpoint STILL contains full Context (including Pydantic/dataclass shared log)!
    decoded_cp = await _persist_and_reload_checkpoint(
        storage, codec, checkpoint_id="cp-ctx-1", native_cp=inv.checkpoint()
    )
    assert decoded_cp["context"]["note"].log is decoded_cp["context"]["log"]
    assert decoded_cp["context"]["counter"].log is decoded_cp["context"]["log"]

    restored = Invocation.from_checkpoint(ir, decoded_cp)
    final = await restored.resume({sid: 5})
    assert final.state.status == "completed"
    assert dict(final.outputs) == {"exit": 15}
    assert final.context["note"].label == "n1"
    assert final.context["counter"].step == 1
    assert (
        final.context["note"].log
        is final.context["counter"].log
        is final.context["log"]
    )

    # Unrecoverable value in Context MUST fail strict checkpoint encoding (no corrupt CP).
    class _NotSerializable:
        pass

    inv_bad = Invocation(ir, input=1, context={"bad": _NotSerializable()})
    assert (await inv_bad.run()).state.status == "suspended"
    with pytest.raises(CodecError, match=r"\$\['context'\]\['bad'\]"):
        CheckpointRecord.from_checkpoint(
            "cp-invalid", inv_bad.checkpoint(), codec=codec
        )
    assert await storage.get_checkpoint("cp-invalid") is None


# ---------------------------------------------------------------------------
# 6. P1-01 Regression: JSON key reordering (sort_keys=True) preserves shared refs
# ---------------------------------------------------------------------------


async def test_p1_01_core_checkpoint_shared_refs_survive_sorted_json_keys() -> None:
    def suspend_with_shared(history: list[str]) -> Suspension:
        return RuntimeAPI.current().suspend(request="append-item", output=history)

    def append_in_continuation(history: list[str], extra: str) -> list[str]:
        history.append(extra)
        return list(history)

    wf = Workflow(
        id="cp-shared-sorted-keys",
        version="1.0",
        nodes=(
            Node(
                "exit",
                Operator(
                    "shared",
                    suspend_with_shared,
                    continuations={"append": append_in_continuation},
                ),
            ),
        ),
        edges=(),
    )
    ir = WorkflowCompiler().compile(wf)
    storage = MemoryStorage()
    codec = DefaultCodec()

    # 1. Direct resident baseline with context keys ordered z before a.
    res_history = ["seed"]
    inv_resident = Invocation(
        ir, input=res_history, context={"z": res_history, "a": res_history}
    )
    r_susp = await inv_resident.run()
    assert r_susp.state.status == "suspended"
    [r_sid] = r_susp.state.suspensions
    r_final = await inv_resident.resume({r_sid: "from-resume"})
    assert r_final.state.status == "completed"
    assert dict(r_final.outputs) == {"exit": ["seed", "from-resume"]}
    assert r_final.context["a"] is r_final.context["z"]
    assert r_final.context["a"] == ["seed", "from-resume"]

    # 2. Checkpoint -> strict encode -> json.dumps(sort_keys=True) -> MemoryStorage ->
    # decode -> Core Invocation.from_checkpoint -> resume.
    cp_history = ["seed"]
    inv_cp = Invocation(
        ir, input=cp_history, context={"z": cp_history, "a": cp_history}
    )
    c_susp = await inv_cp.run()
    assert c_susp.state.status == "suspended"
    [c_sid] = c_susp.state.suspensions

    native_cp = inv_cp.checkpoint()
    encoded = codec.encode(native_cp, strict=True)
    # Sorting JSON keys places context["a"] (the ref) BEFORE context["z"] (the definition).
    sorted_wire = json.loads(json.dumps(encoded, sort_keys=True, allow_nan=False))

    record = CheckpointRecord(
        checkpoint_id="cp-sorted-1",
        invocation_id=native_cp["invocation_id"],
        workflow_id=native_cp["workflow_id"],
        workflow_version=native_cp["workflow_version"],
        status=native_cp["status"],
        checkpoint=sorted_wire,
        created_at=2000,
    )
    await storage.save_checkpoint(record)
    loaded = await storage.get_checkpoint("cp-sorted-1")
    assert loaded is not None

    decoded_cp = codec.decode(loaded.checkpoint)
    assert decoded_cp["context"]["a"] is decoded_cp["context"]["z"]
    assert decoded_cp["context"]["a"] is decoded_cp["waiting"][c_sid]["output"]

    # Mutate one reference and verify visibility through the other before Core recovery.
    decoded_cp["context"]["a"].append("probe")
    assert decoded_cp["context"]["z"] == ["seed", "probe"]
    assert decoded_cp["waiting"][c_sid]["output"] == ["seed", "probe"]
    decoded_cp["context"]["a"].pop()

    restored = Invocation.from_checkpoint(ir, decoded_cp)
    c_final = await restored.resume({c_sid: "from-resume"})

    assert c_final.state.status == "completed"
    assert (
        dict(c_final.outputs)
        == dict(r_final.outputs)
        == {"exit": ["seed", "from-resume"]}
    )
    assert c_final.context["a"] is c_final.context["z"]
    assert (
        c_final.context["a"]
        == c_final.context["z"]
        == r_final.context["a"]
        == ["seed", "from-resume"]
    )


# ---------------------------------------------------------------------------
# 7. Phase 3 R2 Regressions on Real Core Checkpoints (R2-01 & R2-03)
# ---------------------------------------------------------------------------


async def test_r2_01_core_checkpoint_model_post_init_not_rerun_across_two_rounds() -> (
    None
):
    wf = Workflow(
        id="cp-r2-01-history",
        version="1.0",
        nodes=(Node("exit", Operator("echo", lambda h: h)),),
        edges=(),
    )
    ir = WorkflowCompiler().compile(wf)
    storage = MemoryStorage()
    codec = DefaultCodec(trusted_modules=(__name__,))

    # 1. Resident baseline: History constructed once, post-construction items placed in Context.
    _CheckpointHistoryModel.post_init_calls = 0
    res_history = _CheckpointHistoryModel(items=[])
    assert res_history.items == ["created"]
    assert _CheckpointHistoryModel.post_init_calls == 1

    inv_res = Invocation(ir, input=res_history, context={"items": res_history.items})
    res_out = await inv_res.run()
    assert res_out.state.status == "completed"
    assert res_out.outputs["exit"].items == ["created"]
    assert res_out.context["items"] == ["created"]
    assert res_out.outputs["exit"].items is res_out.context["items"]

    # 2. Single-round Core checkpoint recovery through sorted JSON & MemoryStorage.
    _CheckpointHistoryModel.post_init_calls = 0
    cp1_history = _CheckpointHistoryModel(items=[])
    assert _CheckpointHistoryModel.post_init_calls == 1
    inv_1 = Invocation(ir, input=cp1_history, context={"items": cp1_history.items})
    wire_1 = json.loads(
        json.dumps(
            codec.encode(inv_1.checkpoint(), strict=True),
            sort_keys=True,
            allow_nan=False,
        )
    )
    await storage.save_checkpoint(
        CheckpointRecord(
            checkpoint_id="cp-r2-01-round1",
            invocation_id=inv_1.id,
            workflow_id="cp-r2-01-history",
            workflow_version="1.0",
            status="created",
            checkpoint=wire_1,
            created_at=3000,
        )
    )
    loaded_1 = await storage.get_checkpoint("cp-r2-01-round1")
    assert loaded_1 is not None
    restored_1 = Invocation.from_checkpoint(ir, codec.decode(loaded_1.checkpoint))
    assert _CheckpointHistoryModel.post_init_calls == 1

    out_1 = await restored_1.run()
    assert out_1.state.status == "completed"
    assert out_1.outputs["exit"].items == res_out.outputs["exit"].items == ["created"]
    assert out_1.context["items"] == res_out.context["items"] == ["created"]
    assert out_1.outputs["exit"].items is out_1.context["items"]

    # 3. Two consecutive Core checkpoint recoveries before execution.
    _CheckpointHistoryModel.post_init_calls = 0
    cp2_history = _CheckpointHistoryModel(items=[])
    assert _CheckpointHistoryModel.post_init_calls == 1
    inv_2a = Invocation(ir, input=cp2_history, context={"items": cp2_history.items})
    wire_2a = json.loads(
        json.dumps(
            codec.encode(inv_2a.checkpoint(), strict=True),
            sort_keys=True,
            allow_nan=False,
        )
    )
    await storage.save_checkpoint(
        CheckpointRecord(
            checkpoint_id="cp-r2-01-round2a",
            invocation_id=inv_2a.id,
            workflow_id="cp-r2-01-history",
            workflow_version="1.0",
            status="created",
            checkpoint=wire_2a,
            created_at=3001,
        )
    )
    loaded_2a = await storage.get_checkpoint("cp-r2-01-round2a")
    assert loaded_2a is not None
    inv_2b = Invocation.from_checkpoint(ir, codec.decode(loaded_2a.checkpoint))

    wire_2b = json.loads(
        json.dumps(
            codec.encode(inv_2b.checkpoint(), strict=True),
            sort_keys=True,
            allow_nan=False,
        )
    )
    await storage.save_checkpoint(
        CheckpointRecord(
            checkpoint_id="cp-r2-01-round2b",
            invocation_id=inv_2a.id,
            workflow_id="cp-r2-01-history",
            workflow_version="1.0",
            status="created",
            checkpoint=wire_2b,
            created_at=3002,
        )
    )
    loaded_2b = await storage.get_checkpoint("cp-r2-01-round2b")
    assert loaded_2b is not None
    restored_2 = Invocation.from_checkpoint(ir, codec.decode(loaded_2b.checkpoint))
    assert _CheckpointHistoryModel.post_init_calls == 1

    out_2 = await restored_2.run()
    assert out_2.state.status == "completed"
    assert out_2.outputs["exit"].items == res_out.outputs["exit"].items == ["created"]
    assert out_2.context["items"] == res_out.context["items"] == ["created"]
    assert out_2.outputs["exit"].items is out_2.context["items"]


async def test_r2_03_core_checkpoint_context_preserves_int_type_and_precision() -> None:
    wf = Workflow(
        id="cp-r2-03-precision",
        version="1.0",
        nodes=(Node("exit", Operator("ok", lambda x: x)),),
        edges=(),
    )
    ir = WorkflowCompiler().compile(wf)
    storage = MemoryStorage()
    codec = DefaultCodec(trusted_modules=(__name__,))
    large = 2**53 + 1

    # Verify both without shared references and with shared references in Checkpoint Context.
    for idx, extra_ctx in enumerate(
        (
            {},
            {"s1": (shared := ["ref"]), "s2": shared},
        )
    ):
        inv = Invocation(
            ir,
            input=idx,
            context={
                "large": _CheckpointFloatData(large),
                "small": _CheckpointFloatData(1),
                **extra_ctx,
            },
        )
        wire = json.loads(
            json.dumps(
                codec.encode(inv.checkpoint(), strict=True),
                sort_keys=True,
                allow_nan=False,
            )
        )
        cp_id = f"cp-r2-03-{idx}"
        await storage.save_checkpoint(
            CheckpointRecord(
                checkpoint_id=cp_id,
                invocation_id=inv.id,
                workflow_id="cp-r2-03-precision",
                workflow_version="1.0",
                status="created",
                checkpoint=wire,
                created_at=4000 + idx,
            )
        )
        loaded = await storage.get_checkpoint(cp_id)
        assert loaded is not None
        restored = Invocation.from_checkpoint(ir, codec.decode(loaded.checkpoint))
        result = await restored.run()
        assert result.state.status == "completed"
        assert type(result.context["large"].count) is int
        assert result.context["large"].count == 9007199254740993
        assert type(result.context["small"].count) is int
        assert result.context["small"].count == 1
        if "s1" in extra_ctx:
            assert result.context["s1"] is result.context["s2"]
