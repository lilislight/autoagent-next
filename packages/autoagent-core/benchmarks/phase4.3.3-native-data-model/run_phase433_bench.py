"""Benchmark Phase 4.3.3 (Native Data Model) vs fixed Phase 4.3.2 baseline.

Runs identical ContextPatch-based workloads against both revisions, covering
scalar/structured chains, Map 1K/10K/100K, Stream 100K (dict & DTO), nested
Pydantic DTOs, large nested containers, parallel read-only fan-out, Context
Patch (small patch, large list update, large value write), repeated-reference
DAGs, Retry/Suspend/Respond, high-frequency UserEventMapper, and Event Off/On.
"""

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
from collections import Counter
from collections.abc import Iterator
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from pydantic import BaseModel

from autoagent import core
from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    Stream,
    StreamContext,
    Suspension,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
    WorkflowCompiler,
    WorkflowIR,
)


class StepRecord(BaseModel):
    step: int
    tags: list[str]
    metrics: dict[str, int]


class UnitItem(BaseModel):
    unit_id: int
    values: list[int]
    attrs: dict[str, str]


class UnitSummary(BaseModel):
    unit_id: int
    total: int
    labels: list[str]


class AggregateReport(BaseModel):
    count: int
    input_checksum: int
    output_checksum: int


class ChunkItem(BaseModel):
    seq: int
    values: list[int]
    meta: dict[str, int]


class StreamSummary(BaseModel):
    count: int
    value_sum: int
    meta_sum: int


class AddressDTO(BaseModel):
    city: str
    zip_code: str
    coords: list[float]


class CustomerDTO(BaseModel):
    customer_id: str
    tier: str
    address: AddressDTO
    flags: dict[str, bool]


class LineItemDTO(BaseModel):
    sku: str
    qty: int
    price: float
    discounts: list[float]


class OrderDTO(BaseModel):
    order_id: int
    customer: CustomerDTO
    items: list[LineItemDTO]
    attributes: dict[str, list[str]]


class OrderResultDTO(BaseModel):
    order_id: int
    total_qty: int
    city: str


class CountingSink:
    def __init__(
        self, *, runtime_level: str | None = None, user_enabled: bool = False
    ) -> None:
        self.collect_runtime = runtime_level is not None
        self.collect_user = user_enabled
        self.runtime_level = runtime_level or "basic"
        self.runtime_counts: Counter[str] = Counter()
        self.user_counts: Counter[str] = Counter()

    def record_runtime(self, event: Any) -> None:
        self.runtime_counts[event.event_type] += 1

    def record_user(self, event: Any) -> None:
        self.user_counts[event.type] += 1


def current_rss_bytes() -> int:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


def max_rss_bytes() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


def scalar_inc(value: int) -> int:
    return value + 1


def step_advance(record: StepRecord) -> StepRecord:
    record.step += 1
    record.metrics["hops"] = record.metrics["hops"] + 1
    return record


def step_input_mapping(ctx: InputMappingContext) -> StepRecord:
    upstream = next(iter(ctx.incoming.values()))
    return StepRecord(
        step=upstream.step,
        tags=list(upstream.tags),
        metrics={"hops": upstream.metrics["hops"], "bias": upstream.metrics["bias"]},
    )


def step_condition(ctx: ConditionContext) -> bool:
    out = ctx.output
    return (
        out.step >= 0
        and out.metrics["hops"] == out.step
        and ctx.context["enabled"] is True
    )


def process_unit(item: UnitItem) -> UnitSummary:
    return UnitSummary(
        unit_id=item.unit_id,
        total=sum(item.values) + item.unit_id,
        labels=[item.attrs["group"], item.attrs["region"]],
    )


def aggregate_units(ctx: AggregationContext) -> AggregateReport:
    in_sum = sum(inp.unit_id + inp.values[0] for inp in ctx.inputs)
    out_sum = sum(out.total for out in ctx.outputs)
    return AggregateReport(
        count=len(ctx.outputs),
        input_checksum=in_sum,
        output_checksum=out_sum,
    )


def make_chunk_dicts(count: int) -> Iterator[dict[str, Any]]:
    for i in range(count):
        yield {"seq": i, "values": [i & 7, (i + 1) & 7], "meta": {"w": i & 3}}


class ChunkDictReducer:
    def initial(self, ctx: StreamContext) -> list[int]:
        return [0, 0, 0]

    def add(
        self, ctx: StreamContext, state: list[int], chunk: dict[str, Any]
    ) -> list[int]:
        state[0] += 1
        state[1] += chunk["values"][0] + chunk["values"][1]
        state[2] += chunk["meta"]["w"]
        return state

    def finish(self, ctx: StreamContext, state: list[int]) -> dict[str, int]:
        return {"count": state[0], "value_sum": state[1], "meta_sum": state[2]}


def make_chunk_models(count: int) -> Iterator[ChunkItem]:
    for i in range(count):
        yield ChunkItem(seq=i, values=[i & 7, (i + 1) & 7], meta={"w": i & 3})


class ChunkModelReducer:
    def initial(self, ctx: StreamContext) -> list[int]:
        return [0, 0, 0]

    def add(self, ctx: StreamContext, state: list[int], chunk: ChunkItem) -> list[int]:
        state[0] += 1
        state[1] += chunk.values[0] + chunk.values[1]
        state[2] += chunk.meta["w"]
        return state

    def finish(self, ctx: StreamContext, state: list[int]) -> StreamSummary:
        return StreamSummary(count=state[0], value_sum=state[1], meta_sum=state[2])


def process_order(order: OrderDTO) -> OrderResultDTO:
    return OrderResultDTO(
        order_id=order.order_id,
        total_qty=sum(item.qty for item in order.items),
        city=order.customer.address.city,
    )


def aggregate_orders(ctx: AggregationContext) -> dict[str, int]:
    return {
        "count": len(ctx.outputs),
        "total_qty": sum(out.total_qty for out in ctx.outputs),
    }


def make_orders(count: int) -> list[OrderDTO]:
    return [
        OrderDTO(
            order_id=i,
            customer=CustomerDTO(
                customer_id=f"cust-{i % 100}",
                tier="gold" if i % 2 == 0 else "silver",
                address=AddressDTO(
                    city="Shanghai" if i % 3 == 0 else "Beijing",
                    zip_code=f"{100000 + (i % 900)}",
                    coords=[31.23, 121.47],
                ),
                flags={"vip": i % 2 == 0, "verified": True},
            ),
            items=[
                LineItemDTO(
                    sku=f"sku-{j}",
                    qty=(i + j) % 5 + 1,
                    price=19.5 + j,
                    discounts=[0.05, 0.1],
                )
                for j in range(3)
            ],
            attributes={"channels": ["web", "mobile"]},
        )
        for i in range(count)
    ]


def make_nested_container(groups: int, items_per_group: int) -> dict[str, Any]:
    return {
        "meta": {"version": 1, "groups": groups, "per_group": items_per_group},
        "groups": {
            f"g{g}": [
                {
                    "id": g * items_per_group + i,
                    "scores": [i & 7, (i + 1) & 7, (i + 2) & 7],
                    "info": {"active": True, "bucket": g % 4},
                }
                for i in range(items_per_group)
            ]
            for g in range(groups)
        },
    }


def passthrough_container(data: dict[str, Any]) -> dict[str, Any]:
    data["meta"]["touched"] = data["meta"].get("touched", 0) + 1
    return data


def summarize_container(data: dict[str, Any]) -> dict[str, int]:
    total = 0
    count = 0
    for items in data["groups"].values():
        for entry in items:
            total += entry["scores"][0] + entry["info"]["bucket"]
            count += 1
    return {"count": count, "total": total, "touched": data["meta"].get("touched", 0)}


def container_condition(ctx: ConditionContext) -> bool:
    out = ctx.output
    return out["meta"]["version"] == 1 and out["groups"]["g0"][0]["info"]["active"]


def container_mapping(ctx: InputMappingContext) -> dict[str, Any]:
    src = next(iter(ctx.incoming.values()))
    return {"meta": dict(src["meta"]), "groups": src["groups"]}


def branch_input_mapping(ctx: InputMappingContext) -> dict[str, Any]:
    shared = next(iter(ctx.incoming.values()))
    total = 0
    for items in shared["groups"].values():
        for entry in items:
            total += entry["scores"][0] + entry["scores"][1]
    return {"branch_sum": total, "groups": shared["meta"]["groups"]}


def branch_op(payload: dict[str, Any]) -> dict[str, Any]:
    payload["branch_sum"] += payload["groups"]
    return payload


def join_branches(ctx: InputMappingContext) -> dict[str, int]:
    return {
        "branches": len(ctx.incoming),
        "total": sum(item["branch_sum"] for item in ctx.incoming.values()),
    }


def identity_dict(value: dict[str, int]) -> dict[str, int]:
    return value


def make_large_context(buckets: int, items_per_bucket: int) -> dict[str, Any]:
    ctx: dict[str, Any] = {"latest": 0, "ephemeral": 0}
    for i in range(16):
        ctx[f"c{i}"] = 0
    for b in range(buckets):
        ctx[f"k{b}"] = {
            "title": f"bucket-{b}",
            "entries": [{"v": i, "ok": True} for i in range(items_per_bucket)],
        }
    return ctx


def map_user_event_unit(ctx: UserEventContext) -> UserEventSpec:
    out = ctx.value
    return UserEventSpec(
        "unit_done",
        {"unit_id": out.unit_id, "total": out.total, "labels": list(out.labels)},
    )


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def build_scalar_chain(size: int) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    op = Operator("inc", scalar_inc)
    wf = Workflow(
        "scalar-chain",
        tuple(Node(f"n{i}", op) for i in range(size)),
        tuple(Edge(f"e{i}", f"n{i}", f"n{i + 1}") for i in range(size - 1)),
    )
    return wf, 0, None, size


def build_structured_chain(
    size: int,
) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    op = Operator("step", step_advance)
    nodes = (
        Node("n0", op),
        *(Node(f"n{i}", op, input_mapping=step_input_mapping) for i in range(1, size)),
    )
    edges = tuple(
        Edge(f"e{i}", f"n{i}", f"n{i + 1}", condition=step_condition)
        for i in range(size - 1)
    )
    wf = Workflow("structured-chain", nodes, edges)
    inp = StepRecord(step=0, tags=["core", "bench"], metrics={"hops": 0, "bias": 7})
    expected = StepRecord(
        step=size, tags=["core", "bench"], metrics={"hops": size, "bias": 7}
    )
    return wf, inp, {"enabled": True}, expected


def build_map_aggregation(
    units: int, *, with_user_events: bool = False
) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    items = [
        UnitItem(
            unit_id=i,
            values=[i & 15, (i + 1) & 15, (i + 2) & 15],
            attrs={"group": f"g{i % 8}", "region": "cn"},
        )
        for i in range(units)
    ]
    wf = Workflow(
        f"map-agg-{units}",
        (
            Node(
                "map",
                Operator("process_unit", process_unit),
                map=Map(max_concurrency=32, aggregate=aggregate_units),
                user_events=UserEvents(call_output=map_user_event_unit)
                if with_user_events
                else None,
            ),
        ),
        (),
    )
    in_sum = sum(i + (i & 15) for i in range(units))
    out_sum = sum((i & 15) + ((i + 1) & 15) + ((i + 2) & 15) + i for i in range(units))
    expected = AggregateReport(
        count=units, input_checksum=in_sum, output_checksum=out_sum
    )
    return wf, items, None, expected


def build_stream_dict(chunks: int) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    wf = Workflow(
        "stream-dict",
        (
            Node(
                "stream",
                Operator("chunks", make_chunk_dicts),
                stream=Stream(ChunkDictReducer()),
            ),
        ),
        (),
    )
    val_sum = sum((i & 7) + ((i + 1) & 7) for i in range(chunks))
    meta_sum = sum(i & 3 for i in range(chunks))
    return (
        wf,
        chunks,
        None,
        {"count": chunks, "value_sum": val_sum, "meta_sum": meta_sum},
    )


def build_stream_model(chunks: int) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    wf = Workflow(
        "stream-model",
        (
            Node(
                "stream",
                Operator("chunks", make_chunk_models),
                stream=Stream(ChunkModelReducer()),
            ),
        ),
        (),
    )
    val_sum = sum((i & 7) + ((i + 1) & 7) for i in range(chunks))
    meta_sum = sum(i & 3 for i in range(chunks))
    return (
        wf,
        chunks,
        None,
        StreamSummary(count=chunks, value_sum=val_sum, meta_sum=meta_sum),
    )


def build_nested_dto(count: int) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    orders = make_orders(count)
    wf = Workflow(
        "nested-dto",
        (
            Node(
                "orders",
                Operator("process_order", process_order),
                map=Map(max_concurrency=32, aggregate=aggregate_orders),
            ),
        ),
        (),
    )
    total_qty = sum(sum((i + j) % 5 + 1 for j in range(3)) for i in range(count))
    return wf, orders, None, {"count": count, "total_qty": total_qty}


def build_large_container(
    groups: int, items_per_group: int
) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    payload = make_nested_container(groups, items_per_group)
    wf = Workflow(
        "large-container",
        (
            Node("n0", Operator("pass0", passthrough_container)),
            Node(
                "n1",
                Operator("pass1", passthrough_container),
                input_mapping=container_mapping,
            ),
            Node("exit", Operator("sum", summarize_container)),
        ),
        (
            Edge("e0", "n0", "n1", condition=container_condition),
            Edge("e1", "n1", "exit", condition=container_condition),
        ),
    )
    expected = summarize_container(
        {
            "meta": {
                "version": 1,
                "groups": groups,
                "per_group": items_per_group,
                "touched": 2,
            },
            "groups": payload["groups"],
        }
    )
    return wf, payload, None, expected


def build_parallel_shared(
    fanout: int, groups: int, items_per_group: int
) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    payload = make_nested_container(groups, items_per_group)
    branch_operator = Operator("branch", branch_op)
    nodes = [Node("root", Operator("root", passthrough_container))]
    edges = []
    for i in range(fanout):
        bid = f"b{i}"
        nodes.append(Node(bid, branch_operator, input_mapping=branch_input_mapping))
        edges.append(Edge(f"to_{bid}", "root", bid, condition=container_condition))
        edges.append(Edge(f"from_{bid}", bid, "join"))
    nodes.append(
        Node("join", Operator("join", identity_dict), input_mapping=join_branches)
    )
    wf = Workflow(f"parallel-shared-{fanout}", tuple(nodes), tuple(edges))
    single_sum = (
        sum(
            (i & 7) + ((i + 1) & 7)
            for _ in range(groups)
            for i in range(items_per_group)
        )
        + groups
    )
    return wf, payload, None, {"branches": fanout, "total": single_sum * fanout}


def build_context_small_patch(
    steps: int, buckets: int, items_per_bucket: int
) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    initial_ctx = make_large_context(buckets, items_per_bucket)
    op = Operator("inc", scalar_inc)

    def make_bind(idx: int):
        bucket = f"c{idx % 16}"

        def bind(ctx: OutputBindingContext) -> ContextPatch:
            return ContextPatch(
                set={
                    bucket: ctx.context[bucket] + ctx.output,
                    "latest": ctx.output,
                },
                delete=("ephemeral",) if idx % 2 == 0 else (),
            )

        return bind

    def check_ctx(ctx: ConditionContext) -> bool:
        return (
            ctx.context["latest"] == ctx.output
            and ctx.context["k0"]["entries"][0]["ok"] is True
        )

    def final_read(ctx: InputMappingContext) -> dict[str, int]:
        return {
            "total": sum(ctx.context[f"c{i}"] for i in range(16)),
            "latest": ctx.context["latest"],
        }

    nodes = [Node(f"n{i}", op, output_binding=make_bind(i)) for i in range(steps)]
    nodes.append(
        Node("exit", Operator("exit", identity_dict), input_mapping=final_read)
    )
    edges = [
        Edge(f"e{i}", f"n{i}", f"n{i + 1}", condition=check_ctx)
        for i in range(steps - 1)
    ]
    edges.append(Edge("e_exit", f"n{steps - 1}", "exit", condition=check_ctx))
    wf = Workflow("context-small-patch", tuple(nodes), tuple(edges))
    return wf, 0, initial_ctx, {"total": steps * (steps + 1) // 2, "latest": steps}


def build_context_large_list_update(
    steps: int, initial_len: int
) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    initial_ctx: dict[str, Any] = {"items": list(range(initial_len))}
    op = Operator("inc", scalar_inc)

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"items": [*ctx.context["items"], ctx.output]})

    def read_sum(ctx: InputMappingContext) -> dict[str, int]:
        items = ctx.context["items"]
        return {"length": len(items), "last": items[-1]}

    nodes = [Node(f"n{i}", op, output_binding=bind) for i in range(steps)]
    nodes.append(Node("exit", Operator("exit", identity_dict), input_mapping=read_sum))
    edges = [Edge(f"e{i}", f"n{i}", f"n{i + 1}") for i in range(steps - 1)]
    edges.append(Edge("e_exit", f"n{steps - 1}", "exit"))
    wf = Workflow("context-large-list", tuple(nodes), tuple(edges))
    return wf, 0, initial_ctx, {"length": initial_len + steps, "last": steps}


def build_context_large_value_write(
    steps: int, groups: int, items_per_group: int
) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    """R3 workload: write a large nested dict into Context via ContextPatch."""
    payload = make_nested_container(groups, items_per_group)
    op = Operator("pass", passthrough_container)

    def bind_large(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"snapshot": ctx.output})

    def check_large(ctx: ConditionContext) -> bool:
        snap = ctx.context["snapshot"]
        return (
            snap["meta"]["version"] == 1
            and snap["groups"]["g0"][0]["info"]["active"] is True
        )

    def final_read(ctx: InputMappingContext) -> dict[str, int]:
        snap = ctx.context["snapshot"]
        return summarize_container(snap)

    nodes = [Node(f"n{i}", op, output_binding=bind_large) for i in range(steps)]
    nodes.append(
        Node("exit", Operator("exit", identity_dict), input_mapping=final_read)
    )
    edges = [
        Edge(f"e{i}", f"n{i}", f"n{i + 1}", condition=check_large)
        for i in range(steps - 1)
    ]
    edges.append(Edge("e_exit", f"n{steps - 1}", "exit", condition=check_large))
    wf = Workflow("context-large-value-write", tuple(nodes), tuple(edges))
    expected = summarize_container(
        {
            "meta": {
                "version": 1,
                "groups": groups,
                "per_group": items_per_group,
                "touched": steps,
            },
            "groups": payload["groups"],
        }
    )
    return wf, payload, {"snapshot": {}}, expected


def build_repeated_references_dag(
    depth: int, fanout: int, steps: int
) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    """R3 workload: DAG with heavy repeated references captured into Context & Hooks."""
    leaf: Any = {"nums": list(range(32)), "meta": {"v": 1}}
    dag: Any = leaf
    for _ in range(depth):
        dag = [dag] * fanout

    def inspect_input(ctx: InputMappingContext) -> int:
        cur = ctx.invocation_input
        for _ in range(depth):
            cur = cur[0]
        return len(cur["nums"]) + cur["meta"]["v"]

    def bind_dag(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"dag": dag, "count": ctx.output})

    def check_dag(ctx: ConditionContext) -> bool:
        cur = ctx.context["dag"]
        for _ in range(depth):
            cur = cur[0]
        return cur["meta"]["v"] == 1

    op = Operator("inc", scalar_inc)
    nodes = [Node("n0", op, input_mapping=inspect_input, output_binding=bind_dag)]
    nodes.extend(Node(f"n{i}", op, output_binding=bind_dag) for i in range(1, steps))
    edges = [
        Edge(f"e{i}", f"n{i}", f"n{i + 1}", condition=check_dag)
        for i in range(steps - 1)
    ]
    wf = Workflow("repeated-refs-dag", tuple(nodes), tuple(edges))
    return wf, dag, {"dag": dag}, 33 + steps


def build_retry_suspend_respond(
    rounds: int,
) -> tuple[Workflow, Any, dict[str, Any] | None, Any]:
    attempts: dict[int, int] = {}

    def entry(value: int) -> Suspension:
        seen = attempts.get(value, 0) + 1
        attempts[value] = seen
        if seen == 1:
            raise ValueError("transient retry")
        return RuntimeAPI.current().suspend(request={"unit": value}, output=value)

    def cont(output: int, response: int) -> int:
        return output + response

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"done": len(ctx.output)})

    def read_done(ctx: InputMappingContext) -> dict[str, int]:
        vals = next(iter(ctx.incoming.values()))
        return {"done": ctx.context["done"], "sum": sum(vals)}

    wf = Workflow(
        "retry-suspend-respond",
        (
            Node(
                "work",
                Operator("entry", entry, continuations={"cont": cont}),
                map=Map(max_concurrency=32),
                retry=RetryPolicy(2),
                output_binding=bind,
            ),
            Node("exit", Operator("exit", identity_dict), input_mapping=read_done),
        ),
        (Edge("next", "work", "exit"),),
    )
    expected = {"done": rounds, "sum": sum(i + 1 for i in range(rounds))}
    return wf, (list(range(rounds)), attempts), {"done": 0}, expected


async def run_once(
    ir: WorkflowIR,
    input_value: Any,
    context: dict[str, Any] | None,
    exit_id: str,
    expected: Any,
    sink: CountingSink | None,
    *,
    is_suspend_case: bool = False,
) -> Invocation:
    actual_input = input_value
    if is_suspend_case:
        actual_input, attempts_map = input_value
        attempts_map.clear()
    kwargs: dict[str, Any] = {"input": actual_input}
    if context is not None:
        kwargs["context"] = context
    if sink is not None:
        kwargs.update(
            runtime_event_handler=sink.record_runtime if sink.collect_runtime else None,
            user_event_handler=sink.record_user if sink.collect_user else None,
            runtime_event_level=sink.runtime_level,
        )
    inv = Invocation(ir, **kwargs)
    result = await inv.run()
    while result.state.status == "suspended":
        batch = {sid: 1 for sid in result.state.suspensions}
        inv.respond(batch)
        result = await inv.run()
    assert result.state.status == "completed", f"Failed: {result.errors}"
    assert result.outputs == {exit_id: expected}, (
        f"Output mismatch: {result.outputs!r} != {expected!r}"
    )
    return inv


async def measure_case(
    ir: WorkflowIR,
    input_value: Any,
    context: dict[str, Any] | None,
    exit_id: str,
    expected: Any,
    *,
    work_units: int,
    unit_label: str,
    runtime_level: str | None,
    user_events: bool,
    warmups: int,
    repeats: int,
    is_suspend_case: bool = False,
) -> dict[str, Any]:
    def make_sink() -> CountingSink | None:
        if runtime_level is None and not user_events:
            return None
        return CountingSink(runtime_level=runtime_level, user_enabled=user_events)

    for _ in range(warmups):
        await run_once(
            ir,
            input_value,
            context,
            exit_id,
            expected,
            make_sink(),
            is_suspend_case=is_suspend_case,
        )

    samples_ns: list[int] = []
    last_sink: CountingSink | None = None
    for _ in range(repeats):
        sink = make_sink()
        started = perf_counter_ns()
        await run_once(
            ir,
            input_value,
            context,
            exit_id,
            expected,
            sink,
            is_suspend_case=is_suspend_case,
        )
        samples_ns.append(perf_counter_ns() - started)
        last_sink = sink

    gc.collect()
    rss_before = current_rss_bytes()
    tracemalloc.start()
    try:
        sink = make_sink()
        inv = await run_once(
            ir,
            input_value,
            context,
            exit_id,
            expected,
            sink,
            is_suspend_case=is_suspend_case,
        )
        gc.collect()
        retained_bytes, peak_bytes = tracemalloc.get_traced_memory()
        del inv, sink
        gc.collect()
        after_drop_bytes, peak_after_drop = tracemalloc.get_traced_memory()
        peak_bytes = max(peak_bytes, peak_after_drop)
    finally:
        tracemalloc.stop()
    rss_after = current_rss_bytes()

    median_ns = int(statistics.median(samples_ns))
    throughput = work_units / (median_ns / 1e9) if median_ns > 0 else 0.0
    return {
        "work_units": work_units,
        "unit_label": unit_label,
        "samples_ns": samples_ns,
        "median_ns": median_ns,
        "median_ms": round(median_ns / 1e6, 3),
        "throughput_per_s": round(throughput, 1),
        "tracemalloc": {
            "peak_bytes": peak_bytes,
            "retained_with_result_bytes": retained_bytes,
            "after_drop_bytes": after_drop_bytes,
        },
        "rss": {
            "before_bytes": rss_before,
            "after_bytes": rss_after,
            "max_rss_bytes": max_rss_bytes(),
        },
        "runtime_events": dict(last_sink.runtime_counts) if last_sink else {},
        "user_events": dict(last_sink.user_counts) if last_sink else {},
    }


async def run_suite(args: argparse.Namespace) -> dict[str, Any]:
    compiler = WorkflowCompiler()
    specs: list[
        tuple[
            str,
            tuple[Workflow, Any, dict[str, Any] | None, Any],
            int,
            str,
            tuple[str | None, ...],
            bool,
            bool,
        ]
    ] = [
        (
            "scalar_chain_2k",
            build_scalar_chain(2_000),
            2_000,
            "nodes",
            (None, "standard"),
            False,
            False,
        ),
        (
            "structured_chain_2k",
            build_structured_chain(2_000),
            2_000,
            "nodes",
            (None, "standard", "full"),
            False,
            False,
        ),
        ("map_1k", build_map_aggregation(1_000), 1_000, "units", (None,), False, False),
        (
            "map_10k",
            build_map_aggregation(10_000),
            10_000,
            "units",
            (None, "standard", "full"),
            False,
            False,
        ),
        (
            "map_100k",
            build_map_aggregation(100_000),
            100_000,
            "units",
            (None,),
            False,
            False,
        ),
        (
            "stream_dict_100k",
            build_stream_dict(100_000),
            100_000,
            "chunks",
            (None,),
            False,
            False,
        ),
        (
            "stream_model_100k",
            build_stream_model(100_000),
            100_000,
            "chunks",
            (None, "standard"),
            False,
            False,
        ),
        (
            "nested_dto_10k",
            build_nested_dto(10_000),
            10_000,
            "calls",
            (None, "standard", "full"),
            False,
            False,
        ),
        (
            "large_container",
            build_large_container(50, 100),
            5_000,
            "records",
            (None, "full"),
            False,
            False,
        ),
        (
            "parallel_shared_32",
            build_parallel_shared(32, 20, 50),
            32,
            "branches",
            (None,),
            False,
            False,
        ),
        (
            "context_small_patch",
            build_context_small_patch(500, 500, 10),
            500,
            "patches",
            (None, "full"),
            False,
            False,
        ),
        (
            "context_large_list_update",
            build_context_large_list_update(200, 1_000),
            200,
            "updates",
            (None,),
            False,
            False,
        ),
        (
            "context_large_value_write",
            build_context_large_value_write(10, 50, 100),
            10,
            "writes",
            (None, "full"),
            False,
            False,
        ),
        (
            "repeated_references_dag",
            build_repeated_references_dag(10, 4, 200),
            200,
            "steps",
            (None,),
            False,
            False,
        ),
        (
            "retry_suspend_respond",
            build_retry_suspend_respond(500),
            500,
            "units",
            (None, "standard"),
            False,
            True,
        ),
        (
            "user_event_mapper_map",
            build_map_aggregation(10_000, with_user_events=True),
            10_000,
            "events",
            (None, "standard"),
            True,
            False,
        ),
    ]

    results: dict[str, Any] = {}
    for name, (
        wf,
        inp,
        ctx,
        expected,
    ), work_units, unit_label, modes, user_ev, is_susp in specs:
        ir = compiler.compile(wf)
        [exit_id] = ir.exit_node_ids
        for rt_level in modes:
            mode_tag = "off" if rt_level is None else rt_level
            if user_ev:
                mode_tag = f"user+{mode_tag}"
            key = f"{name}/{mode_tag}"
            print(f"[{args.label}] running {key} ...", flush=True)
            results[key] = await measure_case(
                ir,
                inp,
                ctx,
                exit_id,
                expected,
                work_units=work_units,
                unit_label=unit_label,
                runtime_level=rt_level,
                user_events=user_ev,
                warmups=args.warmups,
                repeats=args.repeats,
                is_suspend_case=is_susp,
            )
            r = results[key]
            print(
                f"  -> median={r['median_ms']:.2f}ms  "
                f"throughput={r['throughput_per_s']:.1f} {unit_label}/s  "
                f"tm_peak={r['tracemalloc']['peak_bytes'] / (1024 * 1024):.2f}MiB  "
                f"rss={r['rss']['after_bytes'] / (1024 * 1024):.1f}MiB",
                flush=True,
            )

    return {
        "label": args.label,
        "environment": {
            "revision": args.revision,
            "source_tree": args.source_tree,
            "source_path": str(Path(core.__file__).resolve()),
            "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "logical_cpus": os.cpu_count(),
            "pydantic": version("pydantic"),
            "command": ["uv", "run", "--no-sync", "python", *sys.argv],
        },
        "parameters": {
            "warmups": args.warmups,
            "repeats": args.repeats,
            "repeated_refs_dag_shape": {
                "depth": 10,
                "fanout": 4,
                "logical_paths": 4**10,
                "steps": 200,
            },
            "context_large_value_write_shape": {
                "steps": 10,
                "groups": 50,
                "items_per_group": 100,
            },
        },
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--source-tree", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    data = asyncio.run(run_suite(args))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {args.output}", flush=True)


if __name__ == "__main__":
    main()
