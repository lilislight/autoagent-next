"""Measure execution and residency by Runtime Event mode."""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import logging
import os
import platform
import statistics
import sys
import tracemalloc
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import fields, is_dataclass
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns, sleep
from typing import Any

from autoagent import core
from autoagent.core import (
    ConditionContext,
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    Stream,
    StreamContext,
    Workflow,
    WorkflowCompiler,
    WorkflowIR,
)


def identity(value: int) -> int:
    return value


async def yielding(value: int) -> int:
    await asyncio.sleep(0)
    return value


def increment(value: int) -> int:
    return value + 1


def chain(size: int, handler: Any) -> Workflow:
    op = Operator("identity", handler)
    return Workflow(
        "chain",
        tuple(Node(str(i), op) for i in range(size)),
        tuple(Edge(str(i), str(i), str(i + 1)) for i in range(size - 1)),
    )


def join(size: int) -> Workflow:
    op = Operator("identity", identity)

    def combine(ctx: InputMappingContext) -> int:
        return sum(ctx.incoming.values())

    return Workflow(
        "join",
        (
            Node("start", op),
            *(Node(f"p{i}", op) for i in range(size)),
            Node("exit", op, input_mapping=combine),
        ),
        tuple(
            edge
            for i in range(size)
            for edge in (
                Edge(f"from{i}", "start", f"p{i}"),
                Edge(f"to{i}", f"p{i}", "exit"),
            )
        ),
    )


def loop(rounds: int) -> Workflow:
    def again(ctx: ConditionContext) -> bool:
        return ctx.output < rounds

    def leave(ctx: ConditionContext) -> bool:
        return ctx.output >= rounds

    op = Operator("identity", identity)
    return Workflow(
        "loop",
        (
            Node("start", op),
            Node("body", Operator("increment", increment)),
            Node("exit", op),
        ),
        (
            Edge("enter", "start", "body"),
            Edge("back", "body", "body", again),
            Edge("exit", "body", "exit", leave),
        ),
    )


def chunks(count: int) -> Iterator[int]:
    yield from range(count)


class Count:
    def initial(self, ctx: StreamContext) -> int:
        return 0

    def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
        return state + 1

    def finish(self, ctx: StreamContext, state: int) -> int:
        return state


def payload(value: int) -> str:
    return "x" * value


def length(value: str) -> int:
    return len(value)


def encode(value: Any) -> Any:
    if is_dataclass(value):
        return {
            field.name: encode(getattr(value, field.name))
            for field in fields(value)
            if field.name != "data" or value.has_data
        }
    if isinstance(value, Mapping):
        return {key: encode(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, str):
        return [encode(item) for item in value]
    return value


class Sink:
    collect_runtime = True
    collect_user = False

    def __init__(self, level: str, mode: str = "count") -> None:
        self.level = self.runtime_level = level
        self.mode = mode
        self.count: Counter[str] = Counter()
        self.delivery_ns = 0
        self.encoded_bytes = 0
        self.attempted = 0
        self.failed = 0

    def append(self, event: Any) -> None:
        start = perf_counter_ns() if self.mode != "count" else 0
        self.count[event.event_type] += 1
        self.attempted += 1
        try:
            if self.mode == "slow":
                sleep(0.0001)
            elif self.mode == "error" and self.attempted % 4 == 0:
                self.failed += 1
                raise ValueError("benchmark sink failure")
            elif self.mode == "json":
                self.encoded_bytes += len(
                    json.dumps(encode(event), separators=(",", ":")).encode("utf-8")
                )
        finally:
            if start:
                self.delivery_ns += perf_counter_ns() - start

    record_runtime = append

    def record_user(self, event: Any) -> None:
        raise AssertionError("User Event collection is disabled.")


async def run(
    ir: WorkflowIR,
    value: Any,
    exit_id: str,
    expected: Any,
    sink: Sink | None,
) -> None:
    kwargs = (
        {}
        if sink is None
        else {"runtime_event_handler": sink.append, "runtime_event_level": sink.level}
    )
    invocation = Invocation(ir, input=value, **kwargs)
    result = await invocation.run()
    assert result.state.status == "completed" and result.outputs == {exit_id: expected}


async def benchmark(args: argparse.Namespace) -> dict[str, Any]:
    size = 150 if args.quick else 2_000
    units = 1_000 if args.quick else 50_000
    chunk_count = 2_000 if args.quick else 100_000
    payload_size = (1 if args.quick else 16) * 1024 * 1024
    map_graph = Workflow(
        "map",
        (Node("exit", Operator("identity", identity), map=Map(16)),),
        (),
    )
    stream_graph = Workflow(
        "stream",
        (Node("exit", Operator("chunks", chunks), stream=Stream(Count())),),
        (),
    )
    payload_graph = Workflow(
        "payload",
        (
            Node("make", Operator("payload", payload)),
            Node("exit", Operator("length", length)),
        ),
        (Edge("measure", "make", "exit"),),
    )
    cases = {
        "sync_chain": (chain(size, identity), 1, "last", 1),
        "async_chain": (chain(size, yielding), 1, "last", 1),
        "join": (join(size), 1, "exit", size),
        "loop": (loop(size), 0, "exit", size),
        "map": (map_graph, list(range(units)), "exit", list(range(units))),
        "stream": (stream_graph, chunk_count, "exit", chunk_count),
        "large_output": (payload_graph, payload_size, "exit", payload_size),
        "small_chain": (chain(16, identity), 1, "last", 1),
    }
    results = {}
    compiler = WorkflowCompiler()
    for name, (workflow, value, exit_id, expected) in cases.items():
        ir = compiler.compile(workflow)
        if exit_id == "last":
            [exit_id] = ir.exit_node_ids

        for level in (
            ("off",) if args.baseline else ("off", "basic", "standard", "full")
        ):
            modes = (
                ("count", "slow", "error", "json")
                if name == "small_chain" and level != "off"
                else ("count", "json")
                if name == "large_output" and level != "off"
                else ("count",)
            )
            for mode in modes:
                await run(
                    ir,
                    value,
                    exit_id,
                    expected,
                    None if level == "off" else Sink(level, mode),
                )
                samples, sink_samples = [], []
                for _ in range(args.repeats):
                    sink = None if level == "off" else Sink(level, mode)
                    started = perf_counter_ns()
                    await run(ir, value, exit_id, expected, sink)
                    samples.append(perf_counter_ns() - started)
                    if sink is not None:
                        sink_samples.append(sink.delivery_ns)
                case = {
                    "samples_ns": samples,
                    "median_ns": statistics.median(samples),
                    "event_counts": {} if sink is None else sink.count,
                    "sink_samples_ns": sink_samples,
                    "json_bytes": 0 if sink is None else sink.encoded_bytes,
                    "failed_appends": 0 if sink is None else sink.failed,
                }
                if mode == "count":
                    gc.collect()
                    tracemalloc.start()
                    try:
                        await run(
                            ir,
                            value,
                            exit_id,
                            expected,
                            None if level == "off" else Sink(level),
                        )
                        gc.collect()
                        current, peak = tracemalloc.get_traced_memory()
                    finally:
                        tracemalloc.stop()
                    case["memory"] = {"current_bytes": current, "peak_bytes": peak}
                results[f"{name}/{level}/{mode}"] = case
    return {
        "environment": {
            "revision": args.revision,
            "source": str(Path(core.__file__).resolve()),
            "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "logical_cpus": os.cpu_count(),
            "pydantic": version("pydantic"),
            "command": ["uv", "run", "--no-sync", "python", *sys.argv],
        },
        "parameters": {
            "repeats": args.repeats,
            "warmups": 1,
            "size": size,
            "map_units": units,
            "chunks": chunk_count,
            "payload_bytes": payload_size,
            "slow_sink_sleep_s": 0.0001,
            "failure_sink_every": 4,
            "failure_logger": "disabled for reproducibility",
        },
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    logging.disable(logging.CRITICAL)
    data = asyncio.run(benchmark(args))
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
