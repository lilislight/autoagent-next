"""Measure Runtime Event functions and delivery by type outside production code."""

from __future__ import annotations

import argparse
import asyncio
import cProfile
import importlib.util
import json
import platform
import pstats
import statistics
from collections import Counter
from hashlib import sha256
from pathlib import Path
from time import monotonic_ns, time_ns
from timeit import Timer
from types import MappingProxyType
from unittest.mock import patch

from autoagent import core
from autoagent.core import (
    Invocation,
    Map,
    Node,
    Operator,
    RuntimeEvent,
    RuntimeEventTiming,
    Workflow,
    WorkflowCompiler,
    _event_recording,
)

BENCHMARK = Path(__file__).resolve().parent.parent / "run_events.py"


def workloads():
    spec = importlib.util.spec_from_file_location("run_events", BENCHMARK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MeasuredSink:
    collect_runtime = True
    collect_user = False

    def __init__(self, level: str) -> None:
        self.level = self.runtime_level = level
        self.counts: Counter[str] = Counter()
        self.append_ns: Counter[str] = Counter()

    def append(self, event: RuntimeEvent) -> None:
        started = monotonic_ns()
        kind = event.event_type
        self.counts[kind] += 1
        self.append_ns[kind] += monotonic_ns() - started

    record_runtime = append

    def record_user(self, event: object) -> None:
        raise AssertionError("User Event collection is disabled.")


async def profile_case(ir, value, expected, level: str, repeats: int) -> dict:
    async def run(sink) -> None:
        invocation = Invocation(
            ir,
            input=value,
            runtime_event_handler=sink.record_runtime if sink is not None else None,
            runtime_event_level="standard" if sink is None else sink.runtime_level,
        )
        result = await invocation.run()
        assert result.outputs == expected

    class CounterSink:
        collect_runtime = True
        collect_user = False

        def __init__(self, level: str) -> None:
            self.level = self.runtime_level = level
            self.counts: Counter[str] = Counter()

        def append(self, event: RuntimeEvent) -> None:
            self.counts[event.event_type] += 1

        record_runtime = append

        def record_user(self, event: object) -> None:
            raise AssertionError("User Event collection is disabled.")

    def sink():
        return CounterSink(level) if level != "off" else None

    await run(sink())
    samples = []
    for _ in range(repeats):
        started = monotonic_ns()
        await run(sink())
        samples.append(monotonic_ns() - started)

    profiler = cProfile.Profile()
    profiler.enable()
    try:
        await run(sink())
    finally:
        profiler.disable()
    stats = pstats.Stats(profiler)
    functions = [
        {
            "file": str(Path(file).name) if not file.startswith("~") else file,
            "line": line,
            "function": name,
            "primitive_calls": calls,
            "calls": total_calls,
            "self_ns": round(exclusive * 1_000_000_000),
            "inclusive_ns": round(inclusive * 1_000_000_000),
        }
        for (file, line, name), (
            calls,
            total_calls,
            exclusive,
            inclusive,
            _,
        ) in stats.stats.items()
    ]
    functions.sort(key=lambda item: item["self_ns"], reverse=True)
    data = {"samples_ns": samples, "profile_functions": functions}
    if level == "off":
        return data

    emit = _event_recording.EventRecorder.emit
    per_type = []
    for _ in range(repeats):
        durations: Counter[str] = Counter()
        measured = MeasuredSink(level)

        def instrumented(recorder, kind, *args, _durations=durations, **kwargs):
            started = kwargs.get("started")
            if started is None:
                started = monotonic_ns()
            result = emit(recorder, kind, *args, **kwargs)
            _durations[kind] += monotonic_ns() - started
            return result

        with patch.object(_event_recording.EventRecorder, "emit", instrumented):
            await run(measured)
        per_type.append(
            {
                kind: {
                    "count": count,
                    "capture_emit_sink_ns": durations[kind],
                    "sink_body_ns": measured.append_ns[kind],
                    "capture_emit_minus_sink_ns": durations[kind]
                    - measured.append_ns[kind],
                }
                for kind, count in measured.counts.items()
            }
        )
    data["per_type_samples"] = per_type
    return data


def micro(samples: int) -> dict:
    ready = 250
    payload = {
        "unit_index": 1,
        "attempt": 1,
        "segment_index": 1,
        "handler": "entry",
        "handler_name": None,
    }
    scope = ()
    view = MappingProxyType({"node_id": "map", "scope": scope, **payload})
    timing = RuntimeEventTiming(queue_ns=ready)
    event = RuntimeEvent("example", 1, "OperatorCallStarted", 100, timing, view)
    counts: Counter[str] = Counter()

    def counting_append(event: RuntimeEvent) -> None:
        counts[event.event_type] += 1

    def identity_and_payload():
        identity = {
            "unit_index": 1,
            "attempt": 1,
            "segment_index": 1,
            "handler": "entry",
            "handler_name": None,
        }
        return MappingProxyType({"node_id": "map", "scope": scope, **identity})

    def flat_payload():
        return MappingProxyType(
            {
                "node_id": "map",
                "scope": scope,
                "unit_index": 1,
                "attempt": 1,
                "segment_index": 1,
                "handler": "entry",
                "handler_name": None,
            }
        )

    steps = {
        "empty": lambda: None,
        "monotonic": monotonic_ns,
        "wall_clock_microseconds": lambda: time_ns() // 1_000,
        "fresh_timing": lambda: RuntimeEventTiming(queue_ns=ready),
        "event_prepared_fields": lambda: RuntimeEvent(
            "example", 1, "OperatorCallStarted", 100, timing, view
        ),
        "identity_then_payload": identity_and_payload,
        "flat_payload": flat_payload,
        "counting_sink": lambda: counting_append(event),
    }
    rounds = 200_000
    result = {}
    for name, op in steps.items():
        timer = Timer(op)
        timer.timeit(number=rounds)
        raw = [v * 1_000_000_000 / rounds for v in timer.repeat(samples, rounds)]
        result[name] = {
            "samples_ns_per_call": raw,
            "median_ns_per_call": statistics.median(raw),
        }
    return result


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--map-units", type=int, default=10_000)
    parser.add_argument("--chain-size", type=int, default=1_000)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    previous = workloads()
    compile_graph = WorkflowCompiler().compile
    values = list(range(args.map_units))
    mapped = compile_graph(
        Workflow(
            "map", (Node("exit", Operator("id", previous.identity), map=Map(16)),), ()
        )
    )
    chain = compile_graph(previous.chain(args.chain_size, previous.identity))
    result = {
        "environment": {
            "revision": args.revision,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "source": str(Path(core.__file__).resolve()),
            "profile_script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
            "workload_script_sha256": sha256(BENCHMARK.read_bytes()).hexdigest(),
        },
        "parameters": {
            "repeats": args.repeats,
            "map_units": args.map_units,
            "map_concurrency": 16,
            "chain_size": args.chain_size,
        },
        "profile": {},
    }
    for workload, ir, value, expected, levels in (
        ("map", mapped, values, {"exit": values}, ("off", "basic", "standard", "full")),
        ("chain", chain, 1, {str(args.chain_size - 1): 1}, ("basic", "standard")),
    ):
        for level in levels:
            result["profile"][f"{workload}-{level}"] = await profile_case(
                ir, value, expected, level, args.repeats
            )
    result["micro"] = micro(args.repeats)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
