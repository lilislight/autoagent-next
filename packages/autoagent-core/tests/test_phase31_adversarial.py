"""Adversarial Phase 3.1 edge-case and hot-path regression tests."""

from __future__ import annotations

import asyncio
import gc
import time
import weakref
from collections.abc import AsyncIterator, Iterator
from typing import Annotated, Any

from pydantic import BaseModel, Field

from autoagent.core import (
    ContractError,
    Edge,
    Invocation,
    Map,
    Node,
    Operator,
    OperatorContract,
    RetryPolicy,
    RuntimeAPI,
    Stream,
    Suspension,
    TimeoutPolicy,
    UnitTimeoutError,
    ValueContract,
    Workflow,
    WorkflowCompiler,
)

PosInt = Annotated[int, Field(gt=0)]


class BigPayload(BaseModel):
    data: str


class _SumReducer:
    def initial(self, ctx: Any) -> int:
        return 0

    def add(self, ctx: Any, acc: int, chunk: int) -> int:
        return acc + chunk

    def finish(self, ctx: Any, acc: int) -> int:
        return acc


class _RecordingReducer:
    def __init__(self, seen: dict[str, Any]) -> None:
        self._seen = seen

    def initial(self, ctx: Any) -> int:
        self._seen["input"] = ctx.input
        self._seen["k"] = ctx.context.get("k")
        return 0

    def add(self, ctx: Any, acc: int, chunk: int) -> int:
        return acc + chunk

    def finish(self, ctx: Any, acc: int) -> int:
        return acc


def test_explicit_contract_only_suspension_without_continuations_compiles() -> None:
    def only_suspend(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"need": x}, output=x)

    op = Operator(
        id="only_suspend_no_cont",
        handler=only_suspend,
        contract=OperatorContract(input=ValueContract(int), output=ValueContract(str)),
    )
    wf = Workflow(id="wf_1a", nodes=(Node(id="n", operator=op),), edges=())
    ir = WorkflowCompiler().compile(wf)
    assert ir.workflow_id == "wf_1a"


def test_explicit_contract_indefinite_suspension_cycle_compiles() -> None:
    def only_suspend(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"need": x}, output=x)

    def cont_only_suspend(prev: int, resp: int) -> Suspension:
        return RuntimeAPI.current().suspend(
            request={"again": prev + resp}, output=prev + resp
        )

    op = Operator(
        id="only_suspend_cycle",
        handler=only_suspend,
        continuations={"loop": cont_only_suspend},
        contract=OperatorContract(input=ValueContract(int), output=ValueContract(str)),
    )
    wf = Workflow(id="wf_1b", nodes=(Node(id="n", operator=op),), edges=())
    ir = WorkflowCompiler().compile(wf)
    assert ir.workflow_id == "wf_1b"


async def test_suspend_without_suspension_in_return_annotation() -> None:
    def sneak_suspend(x: int) -> int:
        return RuntimeAPI.current().suspend(request={"x": x}, output=x)  # type: ignore[return-value]

    def sneak_cont(prev: int, resp: int) -> int:
        return prev + resp

    wf = Workflow(
        id="wf_1c",
        nodes=(
            Node(
                id="n",
                operator=Operator(
                    id="sneak", handler=sneak_suspend, continuations={"c": sneak_cont}
                ),
            ),
        ),
        edges=(),
    )
    inv = Invocation(wf, input=5)
    r1 = await inv.run()
    assert r1.state.status == "suspended"
    sid = next(iter(r1.state.suspensions))
    r2 = await inv.resume({sid: 7})
    assert r2.state.status == "completed"
    assert r2.outputs["n"] == 12


async def test_annotated_union_with_suspension_preserves_field_constraints() -> None:
    def ann_entry(x: int) -> PosInt | Suspension:
        if x < 0:
            return RuntimeAPI.current().suspend(request={"x": x}, output=x)
        return x

    def ann_cont(prev: int, resp: int) -> PosInt:
        return resp

    wf = Workflow(
        id="wf_1d",
        nodes=(
            Node(
                id="n",
                operator=Operator(
                    id="ann", handler=ann_entry, continuations={"c": ann_cont}
                ),
            ),
        ),
        edges=(),
    )
    inv = Invocation(wf, input=-1)
    r1 = await inv.run()
    sid = next(iter(r1.state.suspensions))
    r2 = await inv.resume({sid: 0})
    assert r2.state.status == "failed"
    assert r2.errors[0].phase == "output_contract"


async def test_explicit_union_output_contract_across_entry_and_continuation() -> None:
    def entry_int(x: int) -> int | Suspension:
        return RuntimeAPI.current().suspend(request={"x": x}, output=x)

    def cont_str(prev: int, resp: str) -> str:
        return resp

    wf = Workflow(
        id="wf_1e",
        nodes=(
            Node(
                id="n",
                operator=Operator(
                    id="u",
                    handler=entry_int,
                    continuations={"c": cont_str},
                    contract=OperatorContract(
                        input=ValueContract(int), output=ValueContract(int | str)
                    ),
                ),
            ),
        ),
        edges=(),
    )
    inv = Invocation(wf, input=1)
    r1 = await inv.run()
    sid = next(iter(r1.state.suspensions))
    r2 = await inv.resume({sid: "ok"})
    assert r2.state.status == "completed"
    assert r2.outputs["n"] == "ok"


async def test_sync_timeout_then_exception_classified_as_timeout() -> None:
    def slow_sync_fail(x: int) -> int:
        time.sleep(0.05)
        raise ValueError("late business error")

    wf = Workflow(
        id="wf_2",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="slow", handler=slow_sync_fail),
                timeout=TimeoutPolicy(seconds=0.015),
            ),
        ),
        edges=(),
    )
    res = await Invocation(wf, input=1).run()
    assert res.state.status == "failed"
    assert res.errors[0].phase == "timeout"


async def test_stream_continuation_illegal_suspend_not_retried() -> None:
    attempts = 0

    def entry(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"x": x}, output=x * 10)

    async def bad_stream_cont(prev: int, resp: int) -> AsyncIterator[int]:
        nonlocal attempts
        attempts += 1
        yield prev + resp
        RuntimeAPI.current().suspend(request={"illegal": True}, output=0)

    wf = Workflow(
        id="wf_3",
        nodes=(
            Node(
                id="n",
                operator=Operator(
                    id="s", handler=entry, continuations={"stream": bad_stream_cont}
                ),
                stream=Stream(reducer=_SumReducer()),
                retry=RetryPolicy(max_attempts=3),
            ),
        ),
        edges=(),
    )
    inv = Invocation(wf, input=2)
    r1 = await inv.run()
    sid = next(iter(r1.state.suspensions))
    r2 = await inv.resume({sid: 5})
    assert r2.state.status == "failed"
    assert r2.errors[0].phase == "suspension_contract"
    assert attempts == 1


async def test_stream_continuation_preserves_original_input_and_context_snapshot() -> (
    None
):
    seen: dict[str, Any] = {}

    def entry(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"x": x}, output={"seg": x * 100})

    async def stream_cont(prev: dict[str, int], resp: int) -> AsyncIterator[int]:
        yield prev["seg"] + resp
        yield 1

    def side_writer(x: int) -> int:
        return x + 1

    def bind_side(ctx: Any) -> None:
        ctx.context["k"] = "mutated_by_sibling"

    wf = Workflow(
        id="wf_4",
        nodes=(
            Node(
                id="start",
                operator=Operator(
                    id="st",
                    handler=lambda x: x,
                    contract=OperatorContract(ValueContract(int), ValueContract(int)),
                ),
            ),
            Node(
                id="stream_node",
                operator=Operator(
                    id="sn", handler=entry, continuations={"go": stream_cont}
                ),
                stream=Stream(reducer=_RecordingReducer(seen)),
            ),
            Node(
                id="side",
                operator=Operator(id="sd", handler=side_writer),
                output_binding=bind_side,
            ),
        ),
        edges=(
            Edge(id="e1", source="start", target="stream_node"),
            Edge(id="e2", source="start", target="side"),
        ),
    )
    inv = Invocation(wf, input=7, context={"k": "original"})
    r1 = await inv.run()
    assert r1.state.status == "suspended"
    assert r1.outputs == {"side": 8}
    sid = next(iter(r1.state.suspensions))
    r2 = await inv.resume({sid: 3})
    assert r2.state.status == "completed"
    assert r2.outputs["stream_node"] == 704
    assert seen == {"input": 7, "k": "original"}


async def test_boundary_result_immutable_while_live_result_tracks_state() -> None:
    def entry(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"v": x}, output=x)

    def cont(prev: int, resp: int) -> int:
        return prev + resp

    wf = Workflow(
        id="wf_5",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="op", handler=entry, continuations={"c": cont}),
            ),
        ),
        edges=(),
    )
    inv = Invocation(wf, input=10)
    boundary1 = await inv.run()
    live1 = inv.result
    sid = next(iter(boundary1.state.suspensions))
    boundary2 = await inv.resume({sid: 5})
    assert boundary1.state.status == "suspended"
    assert sid in boundary1.state.suspensions
    assert boundary2.state.status == "completed"
    assert boundary2.outputs["n"] == 15
    assert live1.state.status == "completed"


async def test_nested_loop_inner_body_suspension_quiescence() -> None:
    def header_op(x: int) -> int:
        return x

    def inner_body(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"inner": x}, output=x)

    def inner_cont(prev: int, resp: int) -> int:
        return prev + resp

    def after_inner(x: int) -> int:
        return x + 1

    def exit_op(x: int) -> int:
        return x

    wf = Workflow(
        id="wf_6a",
        nodes=(
            Node(id="start", operator=Operator(id="st6a", handler=header_op)),
            Node(id="outer_h", operator=Operator(id="oh", handler=header_op)),
            Node(id="inner_h", operator=Operator(id="ih", handler=header_op)),
            Node(
                id="inner_b",
                operator=Operator(
                    id="ib", handler=inner_body, continuations={"c": inner_cont}
                ),
            ),
            Node(id="after_i", operator=Operator(id="ai", handler=after_inner)),
            Node(id="done", operator=Operator(id="dn", handler=exit_op)),
        ),
        edges=(
            Edge(id="e0", source="start", target="outer_h"),
            Edge(id="e1", source="outer_h", target="inner_h"),
            Edge(id="e2", source="inner_h", target="inner_b"),
            Edge(
                id="e3",
                source="inner_b",
                target="inner_h",
                condition=lambda ctx: ctx.output < 2,
            ),
            Edge(
                id="e4",
                source="inner_b",
                target="after_i",
                condition=lambda ctx: ctx.output >= 2,
            ),
            Edge(
                id="e5",
                source="after_i",
                target="outer_h",
                condition=lambda ctx: ctx.output < 4,
            ),
            Edge(
                id="e6",
                source="after_i",
                target="done",
                condition=lambda ctx: ctx.output >= 4,
            ),
        ),
    )
    inv = Invocation(wf, input=0)
    r = await inv.run()
    assert r.state.status == "suspended"
    while r.state.status == "suspended":
        sid = next(iter(r.state.suspensions))
        r = await inv.resume({sid: 1})
    assert r.state.status == "completed"
    assert r.outputs["done"] == 5


async def test_shared_header_sibling_loop_suspension_quiescence() -> None:
    def header_op(x: int) -> int:
        return x

    def susp_body(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"b1": x}, output=x)

    def susp_cont(prev: int, resp: int) -> int:
        return prev + resp

    wf = Workflow(
        id="wf_6b",
        nodes=(
            Node(id="start", operator=Operator(id="st6b", handler=header_op)),
            Node(id="h", operator=Operator(id="h", handler=header_op)),
            Node(
                id="b1",
                operator=Operator(
                    id="b1", handler=susp_body, continuations={"c": susp_cont}
                ),
            ),
            Node(
                id="b2",
                operator=Operator(
                    id="b2",
                    handler=lambda x: x + 10,
                    contract=OperatorContract(ValueContract(int), ValueContract(int)),
                ),
            ),
            Node(id="done", operator=Operator(id="dn", handler=header_op)),
        ),
        edges=(
            Edge(id="e0", source="start", target="h"),
            Edge(
                id="e1",
                source="h",
                target="b1",
                condition=lambda ctx: ctx.output < 2,
            ),
            Edge(
                id="e2",
                source="h",
                target="b2",
                condition=lambda ctx: ctx.output == 2,
            ),
            Edge(
                id="e3",
                source="h",
                target="done",
                condition=lambda ctx: ctx.output > 2,
            ),
            Edge(id="e4", source="b1", target="h"),
            Edge(id="e5", source="b2", target="h"),
        ),
    )
    inv = Invocation(wf, input=0)
    r = await inv.run()
    assert r.state.status == "suspended"
    while r.state.status == "suspended":
        sid = next(iter(r.state.suspensions))
        r = await inv.resume({sid: 1})
    assert r.state.status == "completed"
    assert r.outputs["done"] == 12


async def test_runtime_api_isolation_and_cross_segment_forgery() -> None:
    leaked_api: list[RuntimeAPI] = []
    leaked_suspension: list[Suspension] = []

    async def seg1(x: int) -> int | Suspension:
        api = RuntimeAPI.current()
        leaked_api.append(api)
        leaked_suspension.append(api.suspend(request={"unused": True}, output=999))

        async def child() -> None:
            RuntimeAPI.current()

        try:
            await asyncio.create_task(child())
            raise AssertionError("child task must not access RuntimeAPI.current()")
        except ContractError:
            pass
        return api.suspend(request={"real": x}, output=x)

    def seg2(prev: int, resp: int) -> int:
        try:
            leaked_api[0].suspend(request={"stale": True}, output=0)
            raise AssertionError("stale API must fail")
        except ContractError:
            pass
        return prev + resp

    wf = Workflow(
        id="wf_7",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="iso", handler=seg1, continuations={"c": seg2}),
            ),
        ),
        edges=(),
    )
    inv = Invocation(wf, input=3)
    r1 = await inv.run()
    assert r1.state.status == "suspended"
    assert len(r1.state.suspensions) == 1
    sid = next(iter(r1.state.suspensions))
    assert r1.state.suspensions[sid].request == {"real": 3}
    r2 = await inv.resume({sid: 4})
    assert r2.state.status == "completed"
    assert r2.outputs["n"] == 7

    def seg_forge(prev: int, resp: int) -> int | Suspension:
        return leaked_suspension[0]

    wf_forge = Workflow(
        id="wf_7b",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="f", handler=seg1, continuations={"c": seg_forge}),
            ),
        ),
        edges=(),
    )
    inv_f = Invocation(wf_forge, input=1)
    rf1 = await inv_f.run()
    sid_f = next(iter(rf1.state.suspensions))
    rf2 = await inv_f.resume({sid_f: 2})
    assert rf2.state.status == "failed"
    assert rf2.errors[0].phase == "suspension_contract"


async def test_competing_controls_waiter_and_owner_cancellation() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_op(x: int) -> int:
        entered.set()
        await release.wait()
        return x * 2

    def susp_op(x: int) -> Suspension:
        return RuntimeAPI.current().suspend(request={"x": x}, output=x)

    def cont_op(prev: int, resp: int) -> int:
        return prev + resp

    wf = Workflow(
        id="wf_8",
        nodes=(
            Node(
                id="start",
                operator=Operator(
                    id="s",
                    handler=lambda x: x,
                    contract=OperatorContract(ValueContract(int), ValueContract(int)),
                ),
            ),
            Node(id="slow", operator=Operator(id="sl", handler=slow_op)),
            Node(
                id="susp",
                operator=Operator(
                    id="sp", handler=susp_op, continuations={"c": cont_op}
                ),
            ),
        ),
        edges=(
            Edge(id="e1", source="start", target="slow"),
            Edge(id="e2", source="start", target="susp"),
        ),
    )
    inv = Invocation(wf, input=5)
    run_task = asyncio.create_task(inv.run())
    await entered.wait()
    while not inv.result.state.suspensions:
        await asyncio.sleep(0.001)
    sid = next(iter(inv.result.state.suspensions))

    resume_task = asyncio.create_task(inv.resume({sid: 10}))
    await asyncio.sleep(0.005)
    assert not inv.result.state.suspensions
    resume_task.cancel()
    try:
        await resume_task
    except asyncio.CancelledError:
        pass
    release.set()
    final = await run_task
    assert final.state.status == "completed"
    assert final.outputs == {"slow": 10, "susp": 15}

    entered.clear()
    release.clear()
    inv2 = Invocation(wf, input=5)
    run_task2 = asyncio.create_task(inv2.run())
    await entered.wait()
    pause_task = asyncio.create_task(inv2.pause())
    await asyncio.sleep(0.005)
    run_task2.cancel()
    try:
        await run_task2
        raise AssertionError("run_task2 must propagate CancelledError")
    except asyncio.CancelledError:
        pass
    pause_res = await pause_task
    assert pause_res.state.status == "cancelled"
    assert inv2.result.state.status == "cancelled"


async def test_terminal_gc_releases_runtime_state_and_ir() -> None:
    def entry(x: BigPayload) -> Suspension:
        return RuntimeAPI.current().suspend(request={"size": len(x.data)}, output=x)

    def cont(prev: BigPayload, resp: str) -> str:
        return resp

    wf = Workflow(
        id="wf_9",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="op", handler=entry, continuations={"c": cont}),
            ),
        ),
        edges=(),
    )
    inv = Invocation(wf, input=BigPayload(data="x" * 100_000))
    state_ref = weakref.ref(inv._state)
    r1 = await inv.run()
    sid = next(iter(r1.state.suspensions))
    r2 = await inv.resume({sid: "small"})
    assert r2.state.status == "completed"
    del r1, r2
    gc.collect()
    assert state_ref() is None
    assert inv._ir is None
    assert inv._state is None
    assert inv._owner is None
    assert inv.result.outputs["n"] == "small"


async def test_continue_running_node_with_suspended_map() -> None:
    fail_gate = asyncio.Event()

    async def failing_branch(x: int) -> int:
        await fail_gate.wait()
        raise RuntimeError("branch boom")

    def map_entry(item: int) -> int | Suspension:
        if item == 1:
            return RuntimeAPI.current().suspend(request={"item": item}, output=item)
        return item * 10

    def map_cont(prev: int, resp: int) -> int:
        return prev * 10 + resp

    wf = Workflow(
        id="wf_10",
        failure_policy="continue_running_node",
        nodes=(
            Node(
                id="start",
                operator=Operator(
                    id="s",
                    handler=lambda x: x,
                    contract=OperatorContract(ValueContract(int), ValueContract(int)),
                ),
            ),
            Node(id="fail_node", operator=Operator(id="f", handler=failing_branch)),
            Node(
                id="map_node",
                operator=Operator(
                    id="m", handler=map_entry, continuations={"c": map_cont}
                ),
                input_mapping=lambda ctx: [0, 1, 2],
                map=Map(max_concurrency=2),
            ),
        ),
        edges=(
            Edge(id="e1", source="start", target="fail_node"),
            Edge(id="e2", source="start", target="map_node"),
        ),
    )
    inv = Invocation(wf, input=1)
    run_task = asyncio.create_task(inv.run())
    while not inv.result.state.suspensions:
        await asyncio.sleep(0.001)
    fail_gate.set()
    r1 = await run_task
    assert r1.state.status == "suspended"
    assert len(r1.errors) == 1
    assert r1.errors[0].node_id == "fail_node"
    sid = next(iter(r1.state.suspensions))
    r2 = await inv.resume({sid: 5})
    assert r2.state.status == "failed"
    assert r2.outputs["map_node"] == [0, 15, 20]
    assert len(r2.errors) == 1


async def test_unannotated_entry_and_intermediate_streaming_continuation_boundaries() -> (
    None
):
    def entry_unannotated(x: int):
        if x < 0:
            return 999
        return RuntimeAPI.current().suspend(request={"x": x}, output=x)

    async def finish_stream(prev: int, resp: int) -> AsyncIterator[int]:
        yield prev
        yield resp

    op = Operator(
        id="s1a",
        handler=entry_unannotated,
        continuations={"finish": finish_stream},
        contract=OperatorContract(
            input=ValueContract(int),
            output=ValueContract(int),
            chunk=ValueContract(int),
        ),
    )
    wf = Workflow(
        id="wf_s1a",
        nodes=(
            Node(
                id="n",
                operator=op,
                stream=Stream(reducer=_SumReducer()),
                retry=RetryPolicy(max_attempts=3),
            ),
        ),
        edges=(),
    )
    inv1 = Invocation(wf, input=10)
    r1 = await inv1.run()
    sid = next(iter(r1.state.suspensions))
    r2 = await inv1.resume({sid: 5})
    assert r2.state.status == "completed"
    assert r2.outputs["n"] == 15

    r_bad = await Invocation(wf, input=-1).run()
    assert r_bad.state.status == "failed"
    assert r_bad.errors[0].phase == "operator_contract"

    calls = 0

    def entry_to_mid(x: int):
        return RuntimeAPI.current().suspend(
            request="step1", output=x, continuation="mid"
        )

    def mid_bad(prev: int, resp: int) -> Any:
        nonlocal calls
        calls += 1
        return prev + resp

    wf_mid = Workflow(
        id="wf_s1b",
        nodes=(
            Node(
                id="n",
                operator=Operator(
                    id="s1b",
                    handler=entry_to_mid,
                    continuations={"mid": mid_bad, "finish": finish_stream},
                    contract=OperatorContract(
                        input=ValueContract(int),
                        output=ValueContract(int),
                        chunk=ValueContract(int),
                    ),
                ),
                stream=Stream(reducer=_SumReducer()),
                retry=RetryPolicy(max_attempts=3),
            ),
        ),
        edges=(),
    )
    inv_mid = Invocation(wf_mid, input=1)
    rm1 = await inv_mid.run()
    rm2 = await inv_mid.resume({next(iter(rm1.state.suspensions)): 2})
    assert rm2.state.status == "failed"
    assert rm2.errors[0].phase == "operator_contract"
    assert calls == 1


async def test_same_map_slot_stale_api_forged_suspension_and_to_thread() -> None:
    leaked_api: list[RuntimeAPI] = []
    leaked_susp: list[Suspension] = []

    async def map_op_stale_api(item: int) -> int:
        if item == 0:
            api = RuntimeAPI.current()
            leaked_api.append(api)
            leaked_susp.append(api.suspend(request="unused", output=0))
            return 10
        leaked_api[0].suspend(request="stolen", output=1)
        return 20

    wf_stale = Workflow(
        id="wf_s3a",
        nodes=(
            Node(
                id="m",
                operator=Operator(id="ms", handler=map_op_stale_api),
                map=Map(max_concurrency=1),
                retry=RetryPolicy(max_attempts=3),
            ),
        ),
        edges=(),
    )
    res_s = await Invocation(wf_stale, input=[0, 1]).run()
    assert res_s.state.status == "failed"
    assert res_s.errors[0].phase == "suspension_contract"
    assert res_s.errors[0].unit_index == 1

    def map_op_forged(item: int) -> int | Suspension:
        if item == 0:
            return 10
        return leaked_susp[0]

    wf_forged = Workflow(
        id="wf_s3b",
        nodes=(
            Node(
                id="m",
                operator=Operator(id="mf", handler=map_op_forged),
                map=Map(max_concurrency=1),
                retry=RetryPolicy(max_attempts=3),
            ),
        ),
        edges=(),
    )
    res_f = await Invocation(wf_forged, input=[0, 1]).run()
    assert res_f.state.status == "failed"
    assert res_f.errors[0].phase == "suspension_contract"
    assert res_f.errors[0].unit_index == 1

    async def thread_caller(x: int) -> int:
        await asyncio.to_thread(RuntimeAPI.current)
        return x

    wf_thr = Workflow(
        id="wf_s3c",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="th", handler=thread_caller),
                retry=RetryPolicy(max_attempts=3),
            ),
        ),
        edges=(),
    )
    res_t = await Invocation(wf_thr, input=1).run()
    assert res_t.state.status == "failed"
    assert res_t.errors[0].phase == "suspension_contract"


async def test_user_contract_error_retried_while_reducer_suspend_rejected() -> None:
    attempts = 0

    def user_contract_err(x: int) -> int:
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            raise ContractError("user business contract error")
        return x + 1

    wf_u = Workflow(
        id="wf_s4a",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="uc", handler=user_contract_err),
                retry=RetryPolicy(max_attempts=2),
            ),
        ),
        edges=(),
    )
    res_u = await Invocation(wf_u, input=5).run()
    assert res_u.state.status == "completed"
    assert res_u.outputs["n"] == 6
    assert attempts == 2

    red_calls = 0

    class _BadReducer:
        def initial(self, ctx: Any) -> int:
            return 0

        def add(self, ctx: Any, acc: int, chunk: int) -> int:
            nonlocal red_calls
            red_calls += 1
            RuntimeAPI.current().suspend(request="bad", output=acc)
            return acc + chunk

        def finish(self, ctx: Any, acc: int) -> int:
            return acc

    def gen(x: int) -> Iterator[int]:
        yield x

    wf_r = Workflow(
        id="wf_s4b",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="g", handler=gen),
                stream=Stream(reducer=_BadReducer()),
                retry=RetryPolicy(max_attempts=3),
            ),
        ),
        edges=(),
    )
    res_r = await Invocation(wf_r, input=1).run()
    assert res_r.state.status == "failed"
    assert res_r.errors[0].phase == "suspension_contract"
    assert red_calls == 1


async def test_timeout_classification_boundaries_across_sync_async_and_api_errors() -> (
    None
):
    attempts = 0

    def slow_then_err(x: int) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            time.sleep(0.05)
            raise ValueError("late err")
        return x * 2

    wf_t1 = Workflow(
        id="wf_r7a",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="st", handler=slow_then_err),
                timeout=TimeoutPolicy(seconds=0.015),
                retry=RetryPolicy(max_attempts=2, retry_on=(UnitTimeoutError,)),
            ),
        ),
        edges=(),
    )
    res_t1 = await Invocation(wf_t1, input=4).run()
    assert res_t1.state.status == "completed"
    assert res_t1.outputs["n"] == 8
    assert attempts == 2

    async def fast_user_timeout(x: int) -> int:
        await asyncio.sleep(0.001)
        raise TimeoutError("upstream rpc timeout")

    wf_t2 = Workflow(
        id="wf_r7b",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="ft", handler=fast_user_timeout),
                timeout=TimeoutPolicy(seconds=1.0),
            ),
        ),
        edges=(),
    )
    res_t2 = await Invocation(wf_t2, input=1).run()
    assert res_t2.state.status == "failed"
    assert res_t2.errors[0].phase == "operator"
    assert res_t2.errors[0].type == "TimeoutError"

    def slow_api_err(x: int) -> int:
        time.sleep(0.05)
        RuntimeAPI(streaming=False).suspend(request="fake", output=0)
        return x

    wf_t3 = Workflow(
        id="wf_r7c",
        nodes=(
            Node(
                id="n",
                operator=Operator(id="sa", handler=slow_api_err),
                timeout=TimeoutPolicy(seconds=0.015),
                retry=RetryPolicy(max_attempts=2, retry_on=(UnitTimeoutError,)),
            ),
        ),
        edges=(),
    )
    res_t3 = await Invocation(wf_t3, input=1).run()
    assert res_t3.state.status == "failed"
    assert res_t3.errors[0].phase == "suspension_contract"


async def test_budget_split_across_suspend_and_resume() -> None:
    def entry_near_budget(x: int) -> Suspension:
        time.sleep(0.01)
        return RuntimeAPI.current().suspend(request={"x": x}, output=x)

    def cont_fast(prev: int, resp: int) -> int:
        return prev + resp

    wf = Workflow(
        id="wf_r1",
        nodes=(
            Node(
                id="n",
                operator=Operator(
                    id="r1", handler=entry_near_budget, continuations={"c": cont_fast}
                ),
                timeout=TimeoutPolicy(seconds=0.05),
            ),
        ),
        edges=(),
    )
    inv = Invocation(wf, input=1)
    r1 = await inv.run()
    assert r1.state.status == "suspended"
    sid = next(iter(r1.state.suspensions))
    r2 = await inv.resume({sid: 2})
    assert r2.state.status == "completed"
    assert r2.outputs["n"] == 3
