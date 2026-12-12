"""Strengthened 4-baseline benchmark (v2) with full business-output equivalence verification."""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import platform
import resource
import statistics
import sys
import tracemalloc
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path
from time import perf_counter
from typing import Any

from pydantic import BaseModel

from autoagent import core
from autoagent.core import (
    AggregationContext,
    ConditionContext,
    Edge,
    InputMappingContext,
    Invocation,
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
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
    WorkflowCompiler,
)

SCRIPT_ID = "run_simplification_bench_v2.py"
HAS_CONTEXT_PATCH = hasattr(core, "ContextPatch")
ContextPatch = getattr(core, "ContextPatch", None)


class LeafDTO(BaseModel):
    code: str
    score: int
    tags: list[str]


class NestedDTO(BaseModel):
    id: int
    title: str
    leaf: LeafDTO
    metrics: dict[str, int]


class ChunkDTO(BaseModel):
    seq: int
    label: str
    value: int


class RetentionBox(BaseModel):
    i: int
    blob: str


class CountingSink:
    def __init__(
        self,
        *,
        runtime_enabled: bool = False,
        user_enabled: bool = False,
        runtime_level: RuntimeEventLevel = "basic",
        read_data: bool = False,
    ) -> None:
        self.collect_runtime = runtime_enabled
        self.collect_user = user_enabled
        self.runtime_level = runtime_level
        self.read_data = read_data
        self.runtime_count = 0
        self.user_count = 0
        self.data_reads = 0

    def record_runtime(self, event: RuntimeEvent) -> None:
        self.runtime_count += 1
        if self.read_data and event.has_data:
            data = event.data
            if isinstance(data, (dict, list)):
                self.data_reads += len(data)
            else:
                self.data_reads += 1

    def record_user(self, event: UserEvent) -> None:
        self.user_count += 1


def _handler_options(collector: CountingSink | None) -> dict[str, Any]:
    if collector is None:
        return {}
    return {
        "runtime_event_handler": collector.record_runtime
        if collector.collect_runtime
        else None,
        "user_event_handler": collector.record_user if collector.collect_user else None,
        "runtime_event_level": collector.runtime_level,
    }


def _make_sink(mode: str, *, read_data: bool = False) -> CountingSink | None:
    if mode == "off":
        return None
    if mode in ("basic", "standard", "full"):
        return CountingSink(
            runtime_enabled=True,
            user_enabled=False,
            runtime_level=mode,  # type: ignore[arg-type]
            read_data=read_data,
        )
    if mode == "user+off":
        return CountingSink(runtime_enabled=False, user_enabled=True)
    if mode == "user+standard":
        return CountingSink(
            runtime_enabled=True, user_enabled=True, runtime_level="standard"
        )
    raise ValueError(f"Unknown mode: {mode}")


def _make_large_payload(entries: int) -> dict[str, Any]:
    return {
        "header": {"version": 1, "source": "bench", "flags": [True, False, True]},
        "rows": [
            {
                "id": i,
                "name": f"row-{i}",
                "scores": [i, i + 1, i + 2],
                "meta": {"group": f"g-{i % 16}", "active": (i % 2) == 0},
            }
            for i in range(entries)
        ],
    }


def _build_repeated_refs_dag(depth: int, fanout: int, steps: int) -> tuple[Any, Any]:
    leaf: Any = {"nums": list(range(32)), "meta": {"v": 1}}
    dag: Any = leaf
    for _ in range(depth):
        dag = [dag] * fanout

    def inc(value: int) -> int:
        return value + 1

    def inspect_input(ctx: InputMappingContext) -> int:
        cur = ctx.invocation_input
        for _ in range(depth):
            cur = cur[0]
        return len(cur["nums"]) + cur["meta"]["v"]

    if HAS_CONTEXT_PATCH:

        def bind_dag(ctx: OutputBindingContext) -> Any:
            return ContextPatch(set={"dag": dag, "count": ctx.output})
    else:

        def bind_dag(ctx: OutputBindingContext) -> None:
            ctx.context["dag"] = dag
            ctx.context["count"] = ctx.output

    def check_dag(ctx: ConditionContext) -> bool:
        cur = ctx.context["dag"]
        for _ in range(depth):
            cur = cur[0]
        return cur["meta"]["v"] == 1

    op = Operator("inc", inc)
    nodes = [Node("n0", op, input_mapping=inspect_input, output_binding=bind_dag)]
    nodes.extend(Node(f"n{i}", op, output_binding=bind_dag) for i in range(1, steps))
    edges = [
        Edge(f"e{i}", f"n{i}", f"n{i + 1}", condition=check_dag)
        for i in range(steps - 1)
    ]
    return (
        WorkflowCompiler().compile(
            Workflow("repeated-refs-dag", tuple(nodes), tuple(edges))
        ),
        dag,
    )


def _build_scalar_chain(length: int) -> Any:
    def inc(value: int) -> int:
        return value + 1

    op = Operator("inc", inc)
    nodes = tuple(Node(f"n{i}", op) for i in range(length))
    edges = tuple(Edge(f"e{i}", f"n{i}", f"n{i + 1}") for i in range(length - 1))
    return WorkflowCompiler().compile(Workflow("scalar-chain", nodes, edges))


def _build_structured_chain(length: int) -> Any:
    def step(value: dict[str, Any]) -> dict[str, Any]:
        return {
            "count": value["count"] + 1,
            "items": [value["count"], value["count"] + 1],
            "meta": {"step": value["count"]},
        }

    def map_in(ctx: InputMappingContext) -> dict[str, Any]:
        incoming = next(iter(ctx.incoming.values()))
        return {
            "count": incoming["count"],
            "items": incoming["items"],
            "meta": incoming["meta"],
        }

    def cond(ctx: ConditionContext) -> bool:
        return ctx.output["count"] >= 0

    op = Operator("step", step)
    nodes = tuple(
        Node(f"n{i}", op, input_mapping=map_in if i > 0 else None)
        for i in range(length)
    )
    edges = tuple(
        Edge(f"e{i}", f"n{i}", f"n{i + 1}", condition=cond) for i in range(length - 1)
    )
    return WorkflowCompiler().compile(Workflow("structured-chain", nodes, edges))


def _build_large_object_chain(length: int) -> Any:
    def passthrough(value: dict[str, Any]) -> dict[str, Any]:
        return value

    op = Operator("pass", passthrough)
    nodes = tuple(Node(f"n{i}", op) for i in range(length))
    edges = tuple(Edge(f"e{i}", f"n{i}", f"n{i + 1}") for i in range(length - 1))
    return WorkflowCompiler().compile(Workflow("large-chain", nodes, edges))


def _build_large_object_fanout(branches: int) -> Any:
    def source(value: dict[str, Any]) -> dict[str, Any]:
        return value

    def consume(value: dict[str, Any]) -> int:
        rows = value["rows"]
        return len(rows) + rows[0]["id"] + rows[-1]["id"]

    src = Operator("src", source)
    con = Operator("con", consume)
    nodes = (Node("src", src),) + tuple(Node(f"b{i}", con) for i in range(branches))
    edges = tuple(Edge(f"e{i}", "src", f"b{i}") for i in range(branches))
    return WorkflowCompiler().compile(Workflow("large-fanout", nodes, edges))


def _build_map_structured(*, aggregate: bool = False) -> Any:
    def work(item: dict[str, Any]) -> dict[str, Any]:
        return {"id": item["id"], "v": item["v"] * 2, "tags": item["tags"]}

    def agg(ctx: AggregationContext) -> int:
        total = 0
        for item in ctx.outputs:
            total += item["v"]
        return total

    return WorkflowCompiler().compile(
        Workflow(
            "map-struct",
            (
                Node(
                    "m",
                    Operator("work", work),
                    map=Map(64, agg if aggregate else None),
                ),
            ),
            (),
        )
    )


def _build_stream_dict() -> Any:
    def produce(n: int) -> Iterator[dict[str, Any]]:
        for i in range(n):
            yield {"seq": i, "label": "tok", "value": i % 7}

    class Reducer:
        def initial(self, ctx: StreamContext) -> int:
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: dict[str, Any]) -> int:
            return state + chunk["value"]

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    return WorkflowCompiler().compile(
        Workflow(
            "stream-dict",
            (Node("s", Operator("gen", produce), stream=Stream(Reducer())),),
            (),
        )
    )


def _build_stream_model() -> Any:
    def produce(n: int) -> Iterator[ChunkDTO]:
        for i in range(n):
            yield ChunkDTO(seq=i, label="tok", value=i % 7)

    class Reducer:
        def initial(self, ctx: StreamContext) -> int:
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: ChunkDTO) -> int:
            return state + chunk.value

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    return WorkflowCompiler().compile(
        Workflow(
            "stream-model",
            (Node("s", Operator("gen", produce), stream=Stream(Reducer())),),
            (),
        )
    )


def _build_nested_dto_map() -> Any:
    def transform(dto: NestedDTO) -> NestedDTO:
        return NestedDTO(
            id=dto.id,
            title=dto.title,
            leaf=LeafDTO(
                code=dto.leaf.code, score=dto.leaf.score + 1, tags=list(dto.leaf.tags)
            ),
            metrics={"a": dto.metrics["a"] + 1, "b": dto.metrics["b"]},
        )

    return WorkflowCompiler().compile(
        Workflow("nested-dto", (Node("m", Operator("t", transform), map=Map(64)),), ())
    )


def _build_context_small_patch(steps: int) -> Any:
    def op_fn(value: int) -> int:
        return value + 1

    if HAS_CONTEXT_PATCH:

        def bind(ctx: OutputBindingContext) -> Any:
            return ContextPatch(set={"counter": ctx.output, "last": {"n": ctx.output}})
    else:

        def bind(ctx: OutputBindingContext) -> None:
            ctx.context["counter"] = ctx.output
            ctx.context["last"] = {"n": ctx.output}

    def read_ctx(ctx: InputMappingContext) -> int:
        return ctx.context["counter"] + len(ctx.context["k0"])

    op = Operator("inc", op_fn)
    nodes = tuple(
        Node(
            f"n{i}",
            op,
            input_mapping=read_ctx if i > 0 else None,
            output_binding=bind,
        )
        for i in range(steps)
    )
    edges = tuple(Edge(f"e{i}", f"n{i}", f"n{i + 1}") for i in range(steps - 1))
    return WorkflowCompiler().compile(Workflow("ctx-small", nodes, edges))


def _build_context_large_write(steps: int, entries: int) -> Any:
    def make_large(step: int) -> dict[str, Any]:
        return _make_large_payload(entries)

    if HAS_CONTEXT_PATCH:

        def bind(ctx: OutputBindingContext) -> Any:
            return ContextPatch(set={"latest_large": ctx.output})
    else:

        def bind(ctx: OutputBindingContext) -> None:
            ctx.context["latest_large"] = ctx.output

    def next_step(ctx: InputMappingContext) -> int:
        return len(ctx.context["latest_large"]["rows"])

    op = Operator("make", make_large)
    nodes = tuple(
        Node(
            f"n{i}",
            op,
            input_mapping=next_step if i > 0 else None,
            output_binding=bind,
        )
        for i in range(steps)
    )
    edges = tuple(Edge(f"e{i}", f"n{i}", f"n{i + 1}") for i in range(steps - 1))
    return WorkflowCompiler().compile(Workflow("ctx-large", nodes, edges))


def _build_retry_suspend_respond() -> Any:
    attempts = 0

    def entry(payload: dict[str, Any]) -> Suspension:
        nonlocal attempts
        attempts += 1
        if attempts % 2 == 1:
            raise ValueError("transient")
        return RuntimeAPI.current().suspend(
            request={"ask": payload["id"]},
            output=payload,
        )

    def cont(output: dict[str, Any], response: dict[str, Any]) -> dict[str, Any]:
        return {"id": output["id"], "ans": response["v"]}

    return WorkflowCompiler().compile(
        Workflow(
            "retry-suspend",
            (
                Node(
                    "work",
                    Operator("ask", entry, continuations={"cont": cont}),
                    retry=RetryPolicy(2, retry_on=(ValueError,)),
                ),
            ),
            (),
        )
    )


def _build_user_event_map() -> Any:
    def work(item: dict[str, Any]) -> dict[str, Any]:
        return {"id": item["id"], "v": item["v"] + 1}

    def mapper(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("item.done", {"id": ctx.value["id"], "v": ctx.value["v"]})

    return WorkflowCompiler().compile(
        Workflow(
            "user-event-map",
            (
                Node(
                    "m",
                    Operator("w", work),
                    map=Map(64),
                    user_events=UserEvents(call_output=mapper),
                ),
            ),
            (),
        )
    )


def _build_long_loop(iterations: int) -> Any:
    def start(state: dict[str, Any]) -> dict[str, Any]:
        return state

    def step(state: dict[str, Any]) -> dict[str, Any]:
        return {
            "i": state["i"] + 1,
            "blob": "x" * 4096,
            "items": [state["i"], state["i"] + 1],
        }

    def keep_going(ctx: ConditionContext) -> bool:
        return ctx.output["i"] < iterations

    def done(ctx: ConditionContext) -> bool:
        return ctx.output["i"] >= iterations

    def finish(state: dict[str, Any]) -> int:
        return state["i"]

    return WorkflowCompiler().compile(
        Workflow(
            "long-loop",
            (
                Node("start", Operator("start", start)),
                Node("loop", Operator("step", step)),
                Node("exit", Operator("finish", finish)),
            ),
            (
                Edge("enter", "start", "loop"),
                Edge("back", "loop", "loop", condition=keep_going),
                Edge("out", "loop", "exit", condition=done),
            ),
        )
    )


def _assert_completed(result: Any) -> None:
    assert result.state.status == "completed", (
        f"Expected completed, got {result.state.status!r} with errors {result.errors!r}"
    )
    assert result.errors == (), f"Unexpected errors: {result.errors!r}"
    assert result.state.suspensions == {}, (
        f"Unexpected suspensions: {result.state.suspensions!r}"
    )


def _measure_case(
    name: str,
    mode: str,
    units: int,
    runner: Callable[[CountingSink | None], Any],
    verifier: Callable[[Any, CountingSink | None], str],
    *,
    warmups: int,
    repeats: int,
    read_data: bool = False,
) -> dict[str, Any]:
    # 1. Dedicated equivalence verification pass outside timed/tracemalloc regions.
    verify_sink = _make_sink(mode, read_data=read_data)
    verify_result = asyncio.run(runner(verify_sink))
    verified_summary = verifier(verify_result, verify_sink)
    verified_rt_events = 0 if verify_sink is None else verify_sink.runtime_count
    verified_user_events = 0 if verify_sink is None else verify_sink.user_count
    del verify_result, verify_sink

    # 2. Warmup pass(es).
    for _ in range(warmups):
        sink = _make_sink(mode, read_data=read_data)
        asyncio.run(runner(sink))

    # 3. Formal timed repeats (tracemalloc OFF; no extra result.outputs validation).
    times_ms: list[float] = []
    runtime_events = 0
    user_events = 0

    for _ in range(repeats):
        gc.collect()
        sink = _make_sink(mode, read_data=read_data)
        t0 = perf_counter()
        result = asyncio.run(runner(sink))
        elapsed_ms = (perf_counter() - t0) * 1000.0
        if sink is not None:
            runtime_events = sink.runtime_count
            user_events = sink.user_count
            assert runtime_events == verified_rt_events, (
                f"{name}/{mode}: runtime_events drift {runtime_events} != {verified_rt_events}"
            )
            assert user_events == verified_user_events, (
                f"{name}/{mode}: user_events drift {user_events} != {verified_user_events}"
            )
        del result, sink
        times_ms.append(elapsed_ms)

    # 4. Separate tracemalloc pass so profiling never distorts wall-clock timings.
    gc.collect()
    tracemalloc.start()
    sink = _make_sink(mode, read_data=read_data)
    result = asyncio.run(runner(sink))
    _, tm_peak = tracemalloc.get_traced_memory()
    del result, sink
    gc.collect()
    tm_retained, _ = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    med_ms = statistics.median(times_ms)
    return {
        "name": name,
        "mode": mode,
        "units": units,
        "verified": True,
        "verified_summary": verified_summary,
        "median_ms": round(med_ms, 4),
        "min_ms": round(min(times_ms), 4),
        "max_ms": round(max(times_ms), 4),
        "samples_ms": [round(t, 4) for t in times_ms],
        "throughput_per_s": round(units / (med_ms / 1000.0), 2) if med_ms > 0 else 0.0,
        "tm_peak_bytes": int(tm_peak),
        "tm_retained_bytes": int(tm_retained),
        "runtime_events": runtime_events,
        "user_events": user_events,
    }


def _run_retention_check() -> dict[str, Any]:
    """Verify prompt consumer-driven release inside a 2,000-iteration loop."""
    alive_midway = 0
    refs: list[weakref.ref[RetentionBox]] = []

    def start(state: RetentionBox) -> RetentionBox:
        return state

    def step(state: RetentionBox) -> RetentionBox:
        nxt = RetentionBox(i=state.i + 1, blob="z" * 4096)
        refs.append(weakref.ref(nxt))
        return nxt

    def keep_going(ctx: ConditionContext) -> bool:
        return ctx.output.i < 2000

    def done(ctx: ConditionContext) -> bool:
        return ctx.output.i >= 2000

    def finish(state: RetentionBox) -> int:
        nonlocal alive_midway
        gc.collect()
        alive_midway = sum(1 for r in refs[:-1] if r() is not None)
        return state.i

    ir = WorkflowCompiler().compile(
        Workflow(
            "retention-loop",
            (
                Node("start", Operator("start", start)),
                Node("loop", Operator("step", step)),
                Node("exit", Operator("finish", finish)),
            ),
            (
                Edge("enter", "start", "loop"),
                Edge("back", "loop", "loop", condition=keep_going),
                Edge("out", "loop", "exit", condition=done),
            ),
        )
    )
    gc.collect()
    tracemalloc.start()
    res = asyncio.run(Invocation(ir, input=RetentionBox(i=0, blob="z" * 4096)).run())
    _assert_completed(res)
    assert res.outputs == {"exit": 2000}
    _, peak = tracemalloc.get_traced_memory()
    del res
    gc.collect()
    alive_after = sum(1 for r in refs if r() is not None)
    retained, _ = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert alive_midway == 0 and alive_after == 0
    return {
        "iterations": 2000,
        "verified": True,
        "alive_prior_items_at_exit": alive_midway,
        "alive_items_after_release": alive_after,
        "tm_peak_bytes": peak,
        "tm_retained_bytes": retained,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--src-tree", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()

    # Pre-compile all workflows once (execution benchmark, not compilation).
    scalar_2k_ir = _build_scalar_chain(2000)
    struct_2k_ir = _build_structured_chain(2000)
    large_chain_100_ir = _build_large_object_chain(100)
    large_fanout_32_ir = _build_large_object_fanout(32)
    map_ir = _build_map_structured(aggregate=False)
    map_agg_ir = _build_map_structured(aggregate=True)
    stream_dict_ir = _build_stream_dict()
    stream_model_ir = _build_stream_model()
    nested_dto_ir = _build_nested_dto_map()
    ctx_small_ir = _build_context_small_patch(200)
    ctx_large_ir = _build_context_large_write(20, 2000)
    retry_suspend_ir = _build_retry_suspend_respond()
    user_event_map_ir = _build_user_event_map()
    long_loop_ir = _build_long_loop(2000)
    repeated_dag_ir, shared_dag = _build_repeated_refs_dag(10, 4, 200)

    large_payload_500 = _make_large_payload(500)
    large_payload_1000 = _make_large_payload(1000)
    map_1k_items = [{"id": i, "v": i, "tags": ["a", "b"]} for i in range(1000)]
    map_10k_items = [{"id": i, "v": i, "tags": ["a", "b"]} for i in range(10_000)]
    map_100k_items = [{"id": i, "v": i, "tags": ["a", "b"]} for i in range(100_000)]
    dto_10k_items = [
        NestedDTO(
            id=i,
            title=f"item-{i}",
            leaf=LeafDTO(code=f"c-{i % 10}", score=i, tags=["x", "y"]),
            metrics={"a": i, "b": i * 2},
        )
        for i in range(10_000)
    ]
    ctx_500 = {f"k{i}": [i, i + 1] for i in range(500)}
    ctx_500["counter"] = 0

    def _v_scalar_2k(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        assert res.outputs == {"n1999": 2000}
        return "n1999=2000"

    def _v_struct_2k(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        assert res.outputs == {
            "n1999": {"count": 2000, "items": [1999, 2000], "meta": {"step": 1999}}
        }
        return "n1999.count=2000"

    def _v_large_chain_100(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        out = res.outputs["n99"]
        assert out["header"]["version"] == 1
        assert len(out["rows"]) == 500
        assert out["rows"][0]["id"] == 0 and out["rows"][499]["id"] == 499
        return "n99.rows=500"

    def _v_large_fanout_32(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        outs = dict(res.outputs)
        assert len(outs) == 32
        assert all(outs[f"b{i}"] == 1999 for i in range(32))
        return "32x1999"

    def _v_map(size: int) -> Callable[[Any, CountingSink | None], str]:
        def check(res: Any, sink: CountingSink | None) -> str:
            _assert_completed(res)
            items = res.outputs["m"]
            assert len(items) == size
            assert items[0] == {"id": 0, "v": 0, "tags": ["a", "b"]}
            assert items[-1] == {
                "id": size - 1,
                "v": 2 * (size - 1),
                "tags": ["a", "b"],
            }
            return f"len={size},last_v={2 * (size - 1)}"

        return check

    def _v_map_agg_10k(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        assert res.outputs == {"m": 99_990_000}
        return "sum=99990000"

    def _v_stream_100k(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        expected = sum(i % 7 for i in range(100_000))
        assert res.outputs == {"s": expected}
        return f"sum={expected}"

    def _v_nested_dto_10k(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        items = res.outputs["m"]
        assert len(items) == 10_000
        assert type(items[0]) is NestedDTO
        assert items[0].leaf.score == 1 and items[0].metrics["a"] == 1
        assert items[-1].leaf.score == 10_000 and items[-1].metrics["a"] == 10_000
        return "len=10000,last_score=10000"

    def _v_repeated_dag(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        assert res.outputs == {"n199": 233}
        return "n199=233"

    def _v_ctx_small_200(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        assert res.outputs == {"n199": 598}
        return "n199=598"

    def _v_ctx_large_20(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        out = res.outputs["n19"]
        assert len(out["rows"]) == 2000
        assert out["rows"][0]["id"] == 0 and out["rows"][1999]["id"] == 1999
        return "n19.rows=2000"

    def _v_user_map_10k(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        items = res.outputs["m"]
        assert len(items) == 10_000
        assert items[0] == {"id": 0, "v": 1}
        assert items[-1] == {"id": 9999, "v": 10_000}
        assert sink is not None and sink.user_count == 10_000
        return "len=10000,user_events=10000"

    def _v_long_loop_2k(res: Any, sink: CountingSink | None) -> str:
        _assert_completed(res)
        assert res.outputs == {"exit": 2000}
        return "exit=2000"

    async def _run_retry_suspend_500(
        sink: CountingSink | None, *, verify_boundaries: bool = False
    ) -> int:
        total = 0
        for i in range(500):
            inv = Invocation(
                retry_suspend_ir,
                input={"id": i, "tags": ["a", "b"]},
                **_handler_options(sink),
            )
            first = await inv.run()
            if verify_boundaries:
                assert first.state.status == "suspended" and first.errors == ()
                assert len(first.state.suspensions) == 1
                [(sid, info)] = first.state.suspensions.items()
                assert info.request == {"ask": i}
            else:
                [sid] = first.state.suspensions
            final = await inv.resume({sid: {"v": i}})
            if verify_boundaries:
                _assert_completed(final)
                assert final.outputs == {"work": {"id": i, "ans": i}}
            total += final.outputs["work"]["ans"]
        return total

    async def _run_result_read_100(
        sink: CountingSink | None, *, verify_boundaries: bool = False
    ) -> int:
        res = await Invocation(
            large_fanout_32_ir, input=large_payload_1000, **_handler_options(sink)
        ).run()
        res_large = await Invocation(
            large_chain_100_ir, input=large_payload_500, **_handler_options(sink)
        ).run()
        if verify_boundaries:
            _assert_completed(res)
            _assert_completed(res_large)
            assert all(res.outputs[f"b{i}"] == 1999 for i in range(32))
        total = len(res.outputs)
        for _ in range(100):
            out = res_large.outputs["n99"]
            rows = len(out["rows"])
            if verify_boundaries:
                assert rows == 500
            total += rows
        return total

    def _v_retry_suspend(res: Any, sink: CountingSink | None) -> str:
        # Run a full boundary-checked 500-round pass to verify every suspend/resume boundary.
        checked_sink = _make_sink(
            "off" if sink is None else sink.runtime_level, read_data=False
        )
        total = asyncio.run(
            _run_retry_suspend_500(checked_sink, verify_boundaries=True)
        )
        assert res == total == 124_750
        return "500_rounds_sum=124750"

    def _v_result_read(res: Any, sink: CountingSink | None) -> str:
        checked_sink = _make_sink(
            "off" if sink is None else sink.runtime_level,
            read_data=sink is not None and sink.read_data,
        )
        total = asyncio.run(_run_result_read_100(checked_sink, verify_boundaries=True))
        assert res == total == 50_032
        return "32+100x500=50032"

    workloads: list[
        tuple[
            str,
            str,
            int,
            Callable[[CountingSink | None], Any],
            Callable[[Any, CountingSink | None], str],
            bool,
        ]
    ] = [
        (
            "scalar_chain_2k",
            "off",
            2000,
            lambda sink: Invocation(
                scalar_2k_ir, input=0, **_handler_options(sink)
            ).run(),
            _v_scalar_2k,
            False,
        ),
        (
            "scalar_chain_2k",
            "basic",
            2000,
            lambda sink: Invocation(
                scalar_2k_ir, input=0, **_handler_options(sink)
            ).run(),
            _v_scalar_2k,
            False,
        ),
        (
            "scalar_chain_2k",
            "standard",
            2000,
            lambda sink: Invocation(
                scalar_2k_ir, input=0, **_handler_options(sink)
            ).run(),
            _v_scalar_2k,
            False,
        ),
        (
            "scalar_chain_2k",
            "full",
            2000,
            lambda sink: Invocation(
                scalar_2k_ir, input=0, **_handler_options(sink)
            ).run(),
            _v_scalar_2k,
            False,
        ),
        (
            "structured_chain_2k",
            "off",
            2000,
            lambda sink: Invocation(
                struct_2k_ir,
                input={"count": 0, "items": [0, 1], "meta": {"step": 0}},
                **_handler_options(sink),
            ).run(),
            _v_struct_2k,
            False,
        ),
        (
            "structured_chain_2k",
            "full",
            2000,
            lambda sink: Invocation(
                struct_2k_ir,
                input={"count": 0, "items": [0, 1], "meta": {"step": 0}},
                **_handler_options(sink),
            ).run(),
            _v_struct_2k,
            False,
        ),
        (
            "large_object_chain_100",
            "off",
            100,
            lambda sink: Invocation(
                large_chain_100_ir, input=large_payload_500, **_handler_options(sink)
            ).run(),
            _v_large_chain_100,
            False,
        ),
        (
            "large_object_chain_100",
            "full",
            100,
            lambda sink: Invocation(
                large_chain_100_ir, input=large_payload_500, **_handler_options(sink)
            ).run(),
            _v_large_chain_100,
            True,
        ),
        (
            "large_object_fanout_32",
            "off",
            32,
            lambda sink: Invocation(
                large_fanout_32_ir, input=large_payload_1000, **_handler_options(sink)
            ).run(),
            _v_large_fanout_32,
            False,
        ),
        (
            "large_object_fanout_32",
            "full",
            32,
            lambda sink: Invocation(
                large_fanout_32_ir, input=large_payload_1000, **_handler_options(sink)
            ).run(),
            _v_large_fanout_32,
            True,
        ),
        (
            "map_1k",
            "off",
            1000,
            lambda sink: Invocation(
                map_ir, input=map_1k_items, **_handler_options(sink)
            ).run(),
            _v_map(1000),
            False,
        ),
        (
            "map_10k",
            "off",
            10_000,
            lambda sink: Invocation(
                map_ir, input=map_10k_items, **_handler_options(sink)
            ).run(),
            _v_map(10_000),
            False,
        ),
        (
            "map_10k",
            "basic",
            10_000,
            lambda sink: Invocation(
                map_ir, input=map_10k_items, **_handler_options(sink)
            ).run(),
            _v_map(10_000),
            False,
        ),
        (
            "map_10k",
            "standard",
            10_000,
            lambda sink: Invocation(
                map_ir, input=map_10k_items, **_handler_options(sink)
            ).run(),
            _v_map(10_000),
            False,
        ),
        (
            "map_10k",
            "full",
            10_000,
            lambda sink: Invocation(
                map_ir, input=map_10k_items, **_handler_options(sink)
            ).run(),
            _v_map(10_000),
            False,
        ),
        (
            "map_100k",
            "off",
            100_000,
            lambda sink: Invocation(
                map_ir, input=map_100k_items, **_handler_options(sink)
            ).run(),
            _v_map(100_000),
            False,
        ),
        (
            "map_aggregate_10k",
            "off",
            10_000,
            lambda sink: Invocation(
                map_agg_ir, input=map_10k_items, **_handler_options(sink)
            ).run(),
            _v_map_agg_10k,
            False,
        ),
        (
            "stream_dict_100k",
            "off",
            100_000,
            lambda sink: Invocation(
                stream_dict_ir, input=100_000, **_handler_options(sink)
            ).run(),
            _v_stream_100k,
            False,
        ),
        (
            "stream_model_100k",
            "off",
            100_000,
            lambda sink: Invocation(
                stream_model_ir, input=100_000, **_handler_options(sink)
            ).run(),
            _v_stream_100k,
            False,
        ),
        (
            "nested_dto_10k",
            "off",
            10_000,
            lambda sink: Invocation(
                nested_dto_ir, input=dto_10k_items, **_handler_options(sink)
            ).run(),
            _v_nested_dto_10k,
            False,
        ),
        (
            "nested_dto_10k",
            "full",
            10_000,
            lambda sink: Invocation(
                nested_dto_ir, input=dto_10k_items, **_handler_options(sink)
            ).run(),
            _v_nested_dto_10k,
            False,
        ),
        (
            "repeated_references_dag",
            "off",
            200,
            lambda sink: Invocation(
                repeated_dag_ir,
                input=shared_dag,
                context={"dag": shared_dag},
                **_handler_options(sink),
            ).run(),
            _v_repeated_dag,
            False,
        ),
        (
            "context_small_patch_200",
            "off",
            200,
            lambda sink: Invocation(
                ctx_small_ir, input=0, context=ctx_500, **_handler_options(sink)
            ).run(),
            _v_ctx_small_200,
            False,
        ),
        (
            "context_small_patch_200",
            "full",
            200,
            lambda sink: Invocation(
                ctx_small_ir, input=0, context=ctx_500, **_handler_options(sink)
            ).run(),
            _v_ctx_small_200,
            False,
        ),
        (
            "context_large_value_write",
            "off",
            20,
            lambda sink: Invocation(
                ctx_large_ir, input=0, context={"init": 1}, **_handler_options(sink)
            ).run(),
            _v_ctx_large_20,
            False,
        ),
        (
            "context_large_value_write",
            "full",
            20,
            lambda sink: Invocation(
                ctx_large_ir, input=0, context={"init": 1}, **_handler_options(sink)
            ).run(),
            _v_ctx_large_20,
            False,
        ),
        (
            "retry_suspend_respond_500",
            "off",
            500,
            _run_retry_suspend_500,
            _v_retry_suspend,
            False,
        ),
        (
            "retry_suspend_respond_500",
            "standard",
            500,
            _run_retry_suspend_500,
            _v_retry_suspend,
            False,
        ),
        (
            "result_and_event_read_100",
            "off",
            100,
            _run_result_read_100,
            _v_result_read,
            False,
        ),
        (
            "result_and_event_read_100",
            "full",
            100,
            _run_result_read_100,
            _v_result_read,
            True,
        ),
        (
            "user_event_mapper_map_10k",
            "user+off",
            10_000,
            lambda sink: Invocation(
                user_event_map_ir, input=map_10k_items, **_handler_options(sink)
            ).run(),
            _v_user_map_10k,
            False,
        ),
        (
            "user_event_mapper_map_10k",
            "user+standard",
            10_000,
            lambda sink: Invocation(
                user_event_map_ir, input=map_10k_items, **_handler_options(sink)
            ).run(),
            _v_user_map_10k,
            False,
        ),
        (
            "long_loop_2k",
            "off",
            2000,
            lambda sink: Invocation(
                long_loop_ir,
                input={"i": 0, "blob": "x" * 4096, "items": [0, 1]},
                **_handler_options(sink),
            ).run(),
            _v_long_loop_2k,
            False,
        ),
    ]

    results = []
    for name, mode, units, runner, verifier, read_data in workloads:
        entry = _measure_case(
            name,
            mode,
            units,
            runner,
            verifier,
            warmups=args.warmups,
            repeats=args.repeats,
            read_data=read_data,
        )
        results.append(entry)
        print(
            f"[{args.label}] {name}/{mode}: {entry['median_ms']:.2f} ms "
            f"(ok:{entry['verified_summary']}, tm_peak={entry['tm_peak_bytes'] / (1024 * 1024):.2f} MiB)",
            flush=True,
        )

    retention = _run_retention_check()
    peak_rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    output = {
        "script": SCRIPT_ID,
        "label": args.label,
        "sha": args.sha,
        "src_tree": args.src_tree,
        "has_context_patch": HAS_CONTEXT_PATCH,
        "measurement_boundary": (
            "WorkflowIR compiled and input payloads pre-constructed before timing. "
            "Dedicated equivalence verification runs outside timed and tracemalloc passes. "
            "Timed repeats run with tracemalloc disabled; peak and post-GC retained memory "
            "are collected in a separate tracemalloc pass."
        ),
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "logical_cpus": os.cpu_count(),
            "warmups": args.warmups,
            "repeats": args.repeats,
        },
        "peak_rss_mib": round(peak_rss_kb / 1024.0, 2),
        "retention_check": retention,
        "workloads": results,
    }
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(
        f"[{args.label}] DONE peak_rss={output['peak_rss_mib']:.2f} MiB "
        f"retention={retention}",
        flush=True,
    )


if __name__ == "__main__":
    main()
