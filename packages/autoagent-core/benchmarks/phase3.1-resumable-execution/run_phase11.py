"""Run the shared Phase 1.1 workload matrix using the Core on PYTHONPATH."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import statistics
import sys
import tracemalloc
from collections.abc import Awaitable, Callable
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from typing import Any

from pydantic import BaseModel
from typing_extensions import TypedDict

from autoagent import core
from autoagent.core import (
    ConditionContext,
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    Workflow,
    WorkflowCompiler,
)
from autoagent.core.values import freeze


class ModelPayload(BaseModel):
    values: list[int]


class DictPayload(TypedDict):
    values: list[int]


def identity(value: int) -> int:
    return value


async def immediate(value: int) -> int:
    return value


async def suspended(value: int) -> int:
    await asyncio.sleep(0)
    return value


def model_step(value: ModelPayload) -> ModelPayload:
    value.values[0] += 1
    return value


def dict_step(value: DictPayload) -> DictPayload:
    value["values"][0] += 1
    return value


def chain(size: int, handler: Callable[..., Any]) -> Workflow:
    operator = Operator("step", handler)
    return Workflow(
        "chain",
        tuple(Node(str(i), operator) for i in range(size)),
        tuple(Edge(str(i), str(i), str(i + 1)) for i in range(size - 1)),
    )


def join_graph(width: int, rounds: int = 0) -> Workflow:
    def join(ctx: InputMappingContext) -> int:
        return max(ctx.incoming.values()) + 1

    def again(ctx: ConditionContext) -> bool:
        return ctx.output < rounds

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= rounds

    operator = Operator("step", identity)
    sources = tuple(Node(f"branch{i}", operator) for i in range(width))
    nodes = (
        Node("entry", operator),
        Node("head", operator),
        *sources,
        Node("join", operator, input_mapping=join),
        Node("exit", operator),
    )
    edges = (
        Edge("enter", "entry", "head"),
        *(Edge(f"dispatch{i}", "head", node.id) for i, node in enumerate(sources)),
        *(Edge(f"join{i}", node.id, "join") for i, node in enumerate(sources)),
        Edge("done", "join", "exit", done),
    )
    if rounds:
        edges = (*edges, Edge("again", "join", "head", again))
    return Workflow("join", nodes, edges)


def context_loop(rounds: int, key: str) -> Workflow:
    def update(ctx: OutputBindingContext) -> None:
        if key == "list_read":
            assert ctx.context["nested"][0]["x"] == 0
        if key == "mapping":
            ctx.context["nested"]["0"]["x"] = ctx.output
        if key == "list":
            ctx.context["nested"][0]["x"] = ctx.output
        ctx.context["step"] = ctx.output

    def increment(value: int) -> int:
        return value + 1

    def again(ctx: ConditionContext) -> bool:
        return ctx.output < rounds

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= rounds

    noop = Operator("identity", identity)
    return Workflow(
        "context_loop",
        (
            Node("entry", noop),
            Node("step", Operator("increment", increment), output_binding=update),
            Node("exit", noop),
        ),
        (
            Edge("enter", "entry", "step"),
            Edge("again", "step", "step", again),
            Edge("done", "step", "exit", done),
        ),
    )


async def retention(size: int, *, map_input: bool) -> dict[str, int]:
    samples: dict[str, int] = {}

    def observe() -> None:
        samples["live_bytes"], samples["peak_bytes"] = tracemalloc.get_traced_memory()

    if map_input:

        def prepare(ctx: InputMappingContext) -> list[list[str]]:
            return [["x" * size], ["last"]]

        async def reduce_input(value: list[str]) -> int:
            if value == ["last"]:
                # Let the first attempt settle before sampling during the last one.
                await asyncio.sleep(0)
                observe()
            return len(value[0])

        workflow = Workflow(
            "map-retention",
            (
                Node(
                    "map",
                    Operator("worker", reduce_input),
                    input_mapping=prepare,
                    map=Map(1),
                ),
            ),
            (),
        )
        expected = [size, 4]
    else:

        def produce(value: int) -> str:
            return "x" * size

        def project(ctx: InputMappingContext) -> str:
            return ctx.incoming["next"][:1024]

        async def consume(value: str) -> int:
            observe()
            return len(value)

        workflow = Workflow(
            "output-retention",
            (
                Node("start", Operator("produce", produce)),
                Node("end", Operator("consume", consume), input_mapping=project),
            ),
            (Edge("next", "start", "end"),),
        )
        expected = 1024
    ir = WorkflowCompiler().compile(workflow)
    tracemalloc.start()
    try:
        result = await Invocation(ir, input=0).run()
        assert result.outputs == {ir.exit_node_ids[0]: expected}, result
    finally:
        tracemalloc.stop()
    return {"payload_bytes": size, **samples}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    logging.basicConfig(level=logging.WARNING)
    compiler = WorkflowCompiler()
    data: dict[str, Any] = {
        "environment": {
            "revision": args.revision,
            "core_source": str(Path(core.__file__).resolve()),
            "command": ["uv", "run", "--no-sync", "python", *sys.argv],
            "python": platform.python_version(),
            "platform": platform.platform(),
            "logical_cpus": os.cpu_count(),
            "pydantic": version("pydantic"),
            "typing_extensions": version("typing-extensions"),
            "warmups": 1,
            "repeats": args.repeats,
            "logging": "WARNING",
            "memory": "tracemalloc live and peak allocations during downstream execution",
        },
        "timings": {},
        "retention": {},
    }

    async def measure(name: str, run: Callable[[], Awaitable[Any]]) -> None:
        await run()
        samples = []
        for _ in range(args.repeats):
            started = perf_counter()
            await run()
            samples.append(round(1000 * (perf_counter() - started), 3))
        data["timings"][name] = {
            "samples_ms": samples,
            "median_ms": statistics.median(samples),
        }

    async def workflow_case(
        name: str,
        workflow: Workflow,
        value: Any,
        expected: Any,
        *,
        context: Any = None,
        compile_timing: bool = False,
    ) -> None:
        async def compile_graph() -> None:
            compiler.compile(workflow)

        if compile_timing:
            await measure(f"{name}/compile", compile_graph)
        ir = compiler.compile(workflow)

        async def run() -> None:
            result = await Invocation(ir, input=value, context=context).run()
            assert result.state.status == "completed" and result.outputs == {
                ir.exit_node_ids[0]: expected
            }, (
                name,
                result,
            )

        await measure(name, run)

    sizes = (100, 500) if args.quick else (1000, 10_000)
    for size in sizes:
        await workflow_case(
            f"chain_sync/{size}", chain(size, identity), 1, 1, compile_timing=True
        )
        await workflow_case(f"chain_async/{size}", chain(size, suspended), 1, 1)
        await workflow_case(f"dag_join/{size}", join_graph(size), 0, 1)
    for size in (*sizes, 1000 if args.quick else 100_000):
        await workflow_case(
            f"fixed_loop/{size}", context_loop(size, ""), 0, size, context={"step": 0}
        )
        for label, handler in (
            ("sync", identity),
            ("async_immediate", immediate),
            ("async_suspended", suspended),
        ):
            values = list(range(size))
            graph = Workflow(
                "map", (Node("map", Operator("worker", handler), map=Map(32)),), ()
            )
            await workflow_case(f"map_{label}/{size}", graph, values, values)
    for width in (8, 32) if args.quick else (32, 256):
        await workflow_case(
            f"parallel_loop/{width}", join_graph(width, rounds=24), 0, 24
        )

    model = ModelPayload(values=[0])
    for kind, handler, value, expected in (
        ("model", model_step, model, ModelPayload(values=[1000])),
        ("typed_dict", dict_step, {"values": [0]}, {"values": [1000]}),
    ):
        await workflow_case(
            f"payload_chain/{kind}", chain(1000, handler), value, expected
        )

        annotation = ModelPayload if kind == "model" else DictPayload
        factory = getattr(core.ValueContract, "from_annotation", core.ValueContract)
        contract = factory(annotation)

        async def convert(contract: Any = contract, value: Any = value) -> None:
            capture = getattr(contract, "capture", None)
            for _ in range(1000):
                snapshot = (
                    capture(value)
                    if capture is not None
                    else freeze(contract.validate(value))
                )
                contract.materialize(snapshot)

        # The reference exposes its Python validation and materialization methods too.
        await measure(f"payload_conversion/{kind}", convert)

    width = 500 if args.quick else 20_000
    for key in ("mapping", "list", "list_read"):
        nested = (
            {str(i): {"x": i} for i in range(width)}
            if key == "mapping"
            else [{"x": i} for i in range(width)]
        )
        await workflow_case(
            f"context/{key}", context_loop(100, key), 0, 100, context={"nested": nested}
        )

    latencies = []
    ir = compiler.compile(chain(1000, identity))

    async def parallel_runs() -> None:
        next_tick = perf_counter()
        stop = asyncio.Event()

        async def pulse() -> None:
            nonlocal next_tick
            while not stop.is_set():
                await asyncio.sleep(0)
                now = perf_counter()
                latencies.append((now - next_tick) * 1000)
                next_tick = now

        monitor = asyncio.create_task(pulse())
        try:
            results = await asyncio.gather(
                *(Invocation(ir, input=1).run() for _ in range(8))
            )
            assert all(result.outputs == {ir.exit_node_ids[0]: 1} for result in results)
        finally:
            stop.set()
            await monitor

    await measure("parallel_invocations/8x1000", parallel_runs)
    ordered = sorted(latencies)
    data["event_loop_latency_ms"] = {
        "samples": len(ordered),
        "p95": round(ordered[int(0.95 * (len(ordered) - 1))], 3),
        "max": round(ordered[-1], 3),
    }
    size = 1_000_000 if args.quick else 100_000_000
    data["retention"] = {
        "output": await retention(size, map_input=False),
        "map_input": await retention(size, map_input=True),
    }
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
