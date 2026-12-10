"""Compare Runtime and User Event modes without retaining delivered events."""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import platform
import runpy
import statistics
import sys
import tracemalloc
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from autoagent import core
from autoagent.core import (
    Edge,
    Invocation,
    Map,
    Node,
    Operator,
    Stream,
    Workflow,
    WorkflowCompiler,
    WorkflowIR,
)

_REFERENCE = (
    Path(__file__).resolve().parents[1] / "phase4.2-runtime-event" / "run_events.py"
)
_USER_EVENTS = getattr(core, "UserEvents", None)


class LegacyRuntimeSink:
    level = "standard"

    def __init__(self) -> None:
        self.runtime_counts: Counter[str] = Counter()

    def append(self, event: Any) -> None:
        self.runtime_counts[event.event_type] += 1


class LegacyUserSink:
    def __init__(self) -> None:
        self.user_counts: Counter[str] = Counter()

    def append(self, event: Any) -> None:
        self.user_counts[event.phase] += 1


class Sink:
    runtime_level = "standard"

    def __init__(self, mode: str) -> None:
        self.runtime_event_enabled = mode in ("runtime", "both")
        self.user_event_enabled = mode in ("user", "both")
        self.runtime_counts: Counter[str] = Counter()
        self.user_counts: Counter[str] = Counter()

    append_runtime_event = LegacyRuntimeSink.append
    append_user_event = LegacyUserSink.append


async def run(
    ir: WorkflowIR,
    value: Any,
    exit_id: str,
    expected: Any,
    mode: str,
) -> tuple[Counter[str], Counter[str]]:
    if _USER_EVENTS is None:
        # Replay the archived pre-unification sources with their original API.
        runtime = LegacyRuntimeSink() if mode in ("runtime", "both") else None
        user = LegacyUserSink() if mode in ("user", "both") else None
        options = {} if user is None else {"user_event_sink": user}
        sink = runtime
    else:
        sink = None if mode == "off" else Sink(mode)
        runtime = user = sink
        options = {}
    invocation = Invocation(ir, input=value, event_sink=sink, **options)
    result = await invocation.run()
    assert result.state.status == "completed"
    assert result.outputs == {exit_id: expected}
    return (
        Counter() if runtime is None else runtime.runtime_counts,
        Counter() if user is None else user.user_counts,
    )


async def benchmark(args: argparse.Namespace) -> dict[str, Any]:
    ref = runpy.run_path(str(_REFERENCE))
    identity = ref["identity"]
    size, units, chunks, mib = (
        (100, 500, 1_000, 1) if args.quick else (2_000, 50_000, 100_000, 16)
    )
    payload_bytes = mib * 1024**2
    map_graph = Workflow(
        "map", (Node("exit", Operator("identity", identity), map=Map(16)),), ()
    )
    stream_graph = Workflow(
        "stream",
        (
            Node(
                "exit", Operator("chunks", ref["chunks"]), stream=Stream(ref["Count"]())
            ),
        ),
        (),
    )
    large_graph = Workflow(
        "large-output",
        (
            Node("make", Operator("payload", ref["payload"])),
            Node("exit", Operator("length", ref["length"])),
        ),
        (Edge("measure", "make", "exit"),),
    )
    cases = {
        "sync_chain": (ref["chain"](size, identity), 1, 1, ("node_output",)),
        "async_chain": (ref["chain"](size, ref["yielding"]), 1, 1, ("node_output",)),
        "map": (
            map_graph,
            list(range(units)),
            list(range(units)),
            ("call_output", "node_output"),
        ),
        "stream_node_only": (stream_graph, chunks, chunks, ("node_output",)),
        "stream_chunks": (
            stream_graph,
            chunks,
            chunks,
            ("chunk", "call_output", "node_output"),
        ),
        "large_output": (large_graph, payload_bytes, payload_bytes, ("node_output",)),
    }
    modes = ("off", "runtime") if args.baseline else ("off", "user", "runtime", "both")
    compiler = WorkflowCompiler()
    results = {}

    def map_output(ctx: Any) -> Any:
        return core.UserEventSpec(ctx.phase, ctx.value)

    for name, (graph, value, expected, phases) in cases.items():
        if not args.baseline:
            mappers = dict.fromkeys(phases, map_output)
            config = mappers if _USER_EVENTS is None else _USER_EVENTS(**mappers)
            graph = replace(
                graph,
                nodes=tuple(replace(node, user_events=config) for node in graph.nodes),
            )
        ir = compiler.compile(graph)
        [exit_id] = ir.exit_node_ids

        for mode in modes:
            await run(ir, value, exit_id, expected, mode)
            samples = []
            for _ in range(args.repeats):
                started = perf_counter_ns()
                runtime_counts, user_counts = await run(
                    ir, value, exit_id, expected, mode
                )
                samples.append(perf_counter_ns() - started)
            gc.collect()
            tracemalloc.start()
            try:
                await run(ir, value, exit_id, expected, mode)
                gc.collect()
                current, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            results[f"{name}/{mode}"] = {
                "samples_ns": samples,
                "median_ns": statistics.median(samples),
                "runtime_events": runtime_counts,
                "user_events": user_counts,
                "memory": {"current_bytes": current, "peak_bytes": peak},
            }

    return {
        "environment": {
            "source_tree": args.source_tree,
            "source_path": str(Path(core.__file__).resolve()),
            "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
            "reference_script_sha256": sha256(_REFERENCE.read_bytes()).hexdigest(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "logical_cpus": os.cpu_count(),
            "pydantic": version("pydantic"),
            "command": ["uv", "run", "--no-sync", "python", *sys.argv],
        },
        "parameters": {
            "repeats": args.repeats,
            "warmups": 1,
            "chain_nodes": size,
            "map_units": units,
            "map_concurrency": 16,
            "chunks": chunks,
            "large_payload_bytes": payload_bytes,
            "runtime_level": "standard",
        },
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--source-tree", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    data = asyncio.run(benchmark(args))
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
