"""Measure compilation, runtime scaling, and payload release."""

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
import weakref
from collections.abc import Awaitable, Callable
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from typing import Any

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
    WorkflowIR,
)
from autoagent.core.contract import UNSET
from autoagent.core.runtime.state import RuntimeState
from autoagent.core.scheduler import loop


def identity(value: int) -> int:
    return value


def increment(value: int) -> int:
    return value + 1


def chain(size: int) -> Workflow:
    operator = Operator("identity", identity)
    return Workflow(
        "chain",
        tuple(Node(str(index), operator) for index in range(size)),
        tuple(
            Edge(str(index), str(index), str(index + 1)) for index in range(size - 1)
        ),
    )


def counter(
    limit: int, observe: Callable[[ConditionContext], None] | None = None
) -> Workflow:
    def again(ctx: ConditionContext) -> bool:
        if observe is not None:
            observe(ctx)
        return ctx.output < limit

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= limit

    def remember(ctx: OutputBindingContext) -> None:
        ctx.context["count"] = ctx.output

    operator = Operator("identity", identity)
    return Workflow(
        "counter",
        (
            Node("enter", operator),
            Node("count", Operator("increment", increment), output_binding=remember),
            Node("leave", operator),
        ),
        (
            Edge("first", "enter", "count"),
            Edge("loop", "count", "count", again),
            Edge("last", "count", "leave", done),
        ),
    )


def live_loop_counts(workflow: Workflow, count: int) -> dict[str, int]:
    ir = WorkflowCompiler().compile(workflow)
    state = RuntimeState(ir, "enter", UNSET, {})
    state.apply(loop.initialize(ir, state))
    peaks = {
        "occurrences": 0,
        "resolutions": 0,
        "boundaries": 0,
        "scopes": 0,
        "payloads": 0,
    }
    number = 0
    while state.ready:
        occurrence = state.occurrences[state.ready.popleft()]
        occurrence.status = "running"
        state.consume_inputs(occurrence)
        selected = set()
        if occurrence.node_id == "enter":
            selected = {"first"}
        elif occurrence.node_id == "count":
            number += 1
            selected = {"loop" if number < count else "last"}
        delta = loop.complete(ir, state, occurrence.id, selected)
        state.complete(occurrence, number, delta)
        for key, size in (
            ("occurrences", len(state.occurrences)),
            ("resolutions", len(state.resolutions)),
            ("boundaries", len(state.boundaries)),
            ("scopes", len(state.by_scope)),
            ("payloads", len(state.outputs) + len(state.observation.outputs)),
        ):
            peaks[key] = max(peaks[key], size)
    if state.observation.outputs != {"leave": count}:
        raise RuntimeError(f"Unexpected loop exit {state.observation.outputs!r}")
    return peaks


async def samples(
    run: Callable[..., Awaitable[Any]], repeats: int, *args: Any
) -> dict[str, Any]:
    await run(*args)
    values = []
    for _ in range(repeats):
        started = perf_counter()
        await run(*args)
        values.append(round((perf_counter() - started) * 1000, 3))
    return {"samples_ms": values, "median_ms": statistics.median(values)}


async def retained_output(size: int) -> dict[str, int | bool]:
    observed = {}
    reference = None

    def produce(value: int) -> dict[str, str]:
        return {"payload": "x" * size}

    def project(ctx: InputMappingContext) -> str:
        nonlocal reference
        output = ctx.incoming["transfer"]
        reference = weakref.ref(output)
        return output["payload"][:1024]

    async def check(value: str) -> int:
        observed["collected_before_downstream_return"] = reference() is None
        live, peak = tracemalloc.get_traced_memory()
        observed.update(live_bytes=live, peak_bytes=peak)
        return len(value)

    graph = Workflow(
        "release",
        (
            Node("producer", Operator("produce", produce)),
            Node("consumer", Operator("check", check), input_mapping=project),
        ),
        (Edge("transfer", "producer", "consumer"),),
    )
    ir = WorkflowCompiler().compile(graph)
    tracemalloc.start()
    try:
        result = await Invocation(ir, input=0).run()
    finally:
        tracemalloc.stop()
    if (
        result.outputs != {"consumer": 1024}
        or not observed["collected_before_downstream_return"]
    ):
        raise RuntimeError(f"Payload release did not hold: {result!r}, {observed!r}")
    return {"input_payload_bytes": size, **observed}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")

    logging.basicConfig(level=logging.WARNING)
    compiler = WorkflowCompiler()
    data = {
        "environment": {
            "python": platform.python_version(),
            "os": platform.platform(),
            "architecture": platform.machine(),
            "logical_cpus": os.cpu_count(),
            "pydantic": version("pydantic"),
            "typing_extensions": version("typing-extensions"),
            "command": [Path(sys.argv[0]).name, *sys.argv[1:]],
            "warmups": 1,
            "repeats": args.repeats,
            "logging": "WARNING",
            "execution_includes_compile": False,
        },
        "chain": [],
        "loop": [],
        "map": [],
    }

    async def compile_chain(workflow: Workflow) -> None:
        compiler.compile(workflow)

    async def run_chain(ir: WorkflowIR) -> None:
        result = await Invocation(ir, input=1).run()
        assert result.outputs == {ir.exit_node_ids[0]: 1}

    for size in (100, 1000) if args.quick else (1000, 10_000):
        workflow = chain(size)
        ir = compiler.compile(workflow)
        data["chain"].append(
            {
                "nodes": size,
                "compile": await samples(compile_chain, args.repeats, workflow),
                "execute": await samples(run_chain, args.repeats, ir),
            }
        )

    async def run_loop(ir: WorkflowIR, size: int) -> None:
        result = await Invocation(ir, input=0, context={"count": 0}).run()
        assert result.outputs == {"leave": size}

    for size in (100, 1000) if args.quick else (1000, 10_000, 100_000):
        workflow = counter(size)
        ir = compiler.compile(workflow)
        data["loop"].append(
            {
                "iterations": size,
                **await samples(run_loop, args.repeats, ir, size),
                "scheduler_peak_counts": live_loop_counts(workflow, size),
            }
        )

    concurrency = 32
    active = peak = 0

    async def async_identity(value: int) -> int:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            return value
        finally:
            active -= 1

    map_graph = compiler.compile(
        Workflow(
            "map",
            (
                Node(
                    "map",
                    Operator("async_identity", async_identity),
                    map=Map(concurrency),
                ),
            ),
            (),
        )
    )

    async def run_map(inputs: list[int]) -> None:
        result = await Invocation(map_graph, input=inputs).run()
        assert result.outputs == {"map": inputs}

    for size in (100, 1000) if args.quick else (1000, 10_000, 100_000):
        inputs = list(range(size))
        peak = 0
        data["map"].append(
            {
                "units": size,
                "max_concurrency": concurrency,
                **await samples(run_map, args.repeats, inputs),
                "peak_active_operators": peak,
            }
        )

    context_size = 2_000 if args.quick else 20_000
    large_context = {"shared": {str(index): [index] for index in range(context_size)}}
    previous_snapshot = None

    def observe_context(ctx: ConditionContext) -> None:
        nonlocal previous_snapshot
        shared = ctx.context["shared"]
        if previous_snapshot is not None:
            assert shared is previous_snapshot
        previous_snapshot = shared

    context_graph = compiler.compile(counter(500, observe_context))

    async def run_context() -> None:
        nonlocal previous_snapshot
        previous_snapshot = None
        result = await Invocation(context_graph, input=0, context=large_context).run()
        assert result.outputs == {"leave": 500}

    data["large_context"] = {
        "nested_keys": context_size,
        "small_updates": 500,
        "includes_initial_context_capture": True,
        "unchanged_subtree_shared": True,
        **await samples(run_context, args.repeats),
    }
    data["payload_release"] = await retained_output(
        2**20 if args.quick else 100_000_000
    )
    contents = json.dumps(data, indent=2) + "\n"
    if args.output is None:
        print(contents, end="")
    else:
        args.output.write_text(contents, encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
