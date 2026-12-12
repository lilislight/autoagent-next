"""Compare ordinary and composed versions of the same Chain."""

import argparse
import asyncio
import gc
import json
import platform
import statistics
import tracemalloc
from collections.abc import Callable
from functools import partial
from itertools import pairwise
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from autoagent import core
from autoagent.core import (
    Edge,
    Invocation,
    InvocationResult,
    Node,
    Operator,
    RuntimeEvent,
    UserEvent,
    Workflow,
    WorkflowCompiler,
    WorkflowIR,
)


class CountingSink:
    collect_runtime = True
    collect_user = False
    runtime_level = "full"

    def __init__(self) -> None:
        self.events = 0

    def record_runtime(self, event: RuntimeEvent) -> None:
        self.events += 1

    def record_user(self, event: UserEvent) -> None:
        raise AssertionError("User Event collection is disabled.")


def increment(value: int) -> int:
    return value + 1


def build(placements: int, length: int) -> dict[str, Workflow]:
    op = Operator("increment", increment)
    child_nodes = tuple(Node(f"n{i}", op) for i in range(length))
    child_edges = tuple(Edge(f"e{i}", f"n{i}", f"n{i + 1}") for i in range(length - 1))
    child = Workflow("leaf", child_nodes, child_edges)
    names = tuple(f"box{i}" for i in range(placements))
    nodes = tuple(
        Node(f"{name}/{node.id}", op) for name in names for node in child_nodes
    )
    internal = tuple(
        Edge(f"{name}/{edge.id}", f"{name}/{edge.source}", f"{name}/{edge.target}")
        for name in names
        for edge in child_edges
    )
    bridges = tuple(
        Edge(f"bridge{i}", f"{left}/n{length - 1}", f"{right}/n0")
        for i, (left, right) in enumerate(pairwise(names))
    )
    cases = {"manual": Workflow("chain", nodes, (*internal, *bridges))}
    if hasattr(core, "SubWorkflow"):
        cases["subworkflow"] = Workflow(
            "chain",
            tuple(core.SubWorkflow(name, child) for name in names),
            tuple(
                Edge(edge.id, left, right)
                for edge, left, right in zip(
                    bridges, names[:-1], names[1:], strict=True
                )
            ),
        )
    return cases


def measure(action: Callable[[], Any], warmups: int, repeats: int) -> dict[str, Any]:
    for _ in range(warmups):
        action()
    samples = []
    for _ in range(repeats):
        gc.collect()
        start = perf_counter_ns()
        value = action()
        samples.append((perf_counter_ns() - start) / 1_000_000)
        del value
    gc.collect()
    tracemalloc.start()
    try:
        action()
        gc.collect()
        retained, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        "samples_ms": samples,
        "median_ms": statistics.median(samples),
        "peak_python_bytes": peak,
        "retained_python_bytes": retained,
    }


def execute(compiled: WorkflowIR, full: bool) -> tuple[InvocationResult, int]:
    sink = CountingSink() if full else None
    result = asyncio.run(
        Invocation(
            compiled,
            input=0,
            runtime_event_handler=sink.record_runtime if sink is not None else None,
            runtime_event_level="standard" if sink is None else sink.runtime_level,
        ).run()
    )
    return result, 0 if sink is None else sink.events


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-tree", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--placements", type=int, default=16)
    parser.add_argument("--length", type=int, default=64)
    parser.add_argument("--warmups", type=int, default=2)
    parser.add_argument("--repeats", type=int, default=7)
    args = parser.parse_args()
    compiler = WorkflowCompiler()
    cases = build(args.placements, args.length)
    runs = {}
    expected = {
        f"box{args.placements - 1}/n{args.length - 1}": args.placements * args.length
    }
    for label, definition in cases.items():
        compiled = compiler.compile(definition)
        result, event_count = execute(compiled, True)
        assert result.outputs == expected and not result.errors
        runs[label] = {
            "event_count_full": event_count,
            "result": dict(result.outputs),
            "compile": measure(
                partial(compiler.compile, definition), args.warmups, args.repeats
            ),
            "off": measure(
                partial(execute, compiled, False), args.warmups, args.repeats
            ),
            "full": measure(
                partial(execute, compiled, True), args.warmups, args.repeats
            ),
        }
    data = {
        "source_tree": args.source_tree,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "placements": args.placements,
        "length": args.length,
        "warmups": args.warmups,
        "repeats": args.repeats,
        "cases": runs,
    }
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
