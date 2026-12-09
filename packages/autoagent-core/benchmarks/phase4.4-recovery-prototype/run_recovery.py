"""Benchmark real Core workloads and recover the latest and historical commits."""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import platform
import random
import sys
import tempfile
import tracemalloc
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from storage import Journal
from workloads import Workload, cases, settled

from autoagent import core
from autoagent.core import Invocation, UserEvents, UserEventSpec, WorkflowCompiler

VERSION = "phase44-workload-v1"
MODES = ("off", "full", "delta", "h10", "h100", "h1000")
ALLOCATIONS = {
    "sync_chain",
    "map_1000_16",
    "map_100000_16",
    "stream",
    "payload_16MiB",
    "context",
    "suspension_1000",
}


class BudgetExceeded(RuntimeError):
    pass


class Events:
    runtime_event_enabled = True
    user_event_enabled = True
    runtime_level = "standard"

    def __init__(self):
        self.runtime = 0
        self.user = 0

    def append_runtime_event(self, event):
        self.runtime += 1

    def append_user_event(self, event):
        self.user += 1


def message(ctx):
    return UserEventSpec("ready", None)


def stats(samples):
    if not samples:
        return {}
    sorted_ns = sorted(samples)
    return {
        "count": len(samples),
        "min_ns": sorted_ns[0],
        "median_ns": median(samples),
        "p95_ns": sorted_ns[int((len(samples) - 1) * 0.95)],
        "p99_ns": sorted_ns[int((len(samples) - 1) * 0.99)],
        "max_ns": sorted_ns[-1],
    }


class Sink:
    def __init__(self, args, path, recovery, *, timing=True):
        self.backend = args.backend
        self.recovery = recovery
        self.timing = timing
        self.store = None
        if self.backend.startswith("sqlite"):
            self.store = Journal(
                path, batch=args.batch if self.backend.endswith("batch") else 1
            )
        self.records = []
        self.anchors = []
        self.types = Counter()
        self.rows = self.bytes = self.largest = self.confirmed = 0
        self.capture = []
        self.encoding = []
        self.writes = []
        self.commit = []
        self.max_bytes = args.max_bytes
        self.max_rows = args.max_rows
        self.max_transactions = args.max_transactions
        self.deadline = perf_counter_ns() + int(args.max_seconds * 1e9)
        self.incoming = 0

    def append(self, entry):
        start = perf_counter_ns()
        rows = len(entry["put"]) + len(entry["remove"])
        if self.rows + rows > self.max_rows or start > self.deadline:
            raise BudgetExceeded("projected-row or elapsed-time budget reached")
        if self.store and entry["commit"] > self.max_transactions * self.store.batch:
            raise BudgetExceeded("SQLite transaction budget reached")
        if self.backend != "count":
            body = self.recovery.seal(entry)
            if self.bytes + len(body) > self.max_bytes:
                raise BudgetExceeded("encoded-byte budget reached")
            encode_done = perf_counter_ns()
            if self.store is not None:
                self.store.append(entry["commit"], entry["full"], body)
                self.confirmed = self.store.confirmed
            else:
                self.records.append(body)
            if self.timing:
                self.encoding.append(encode_done - start)
                if self.store is not None:
                    self.writes.append(perf_counter_ns() - encode_done)
            self.bytes += len(body)
            self.largest = max(self.largest, len(body))
            if entry["full"]:
                self.anchors.append(entry["commit"])
        self.rows += rows
        self.types[entry["kind"]] += 1
        if self.timing:
            self.capture.append(start - self.incoming)

    def fetch(self, target):
        if self.store is not None:
            return self.store.records(target)
        anchor = max(number for number in self.anchors if number <= target)
        return self.records[anchor - 1 : target]


async def measure_recovery(ir, work, sink, recovery, args, *, replay):
    count = sum(sink.types.values())
    points = sorted({max(1, count // 4), max(1, count // 2), count})
    metrics = []
    for point in points:
        started = perf_counter_ns()
        history = sink.fetch(point)
        read_ns = perf_counter_ns() - started
        started = perf_counter_ns()
        _, _, deltas = recovery.rebuild(history, point)
        rebuild_ns = perf_counter_ns() - started
        started = perf_counter_ns()
        redo = Counter()

        def tally(entry, counter=redo):
            counter[entry["kind"]] += 1

        recorder = (
            recovery.RecoveryRecorder("delta", VERSION, tally) if replay else None
        )
        recovered = recovery.restore(
            ir, history, version=VERSION, target=point, recorder=recorder
        )
        restore_ns = perf_counter_ns() - started
        entry = {
            "point": point,
            "fetch_ns": read_ns,
            "rebuild_ns": rebuild_ns,
            "restore_ns_including_rebuild": restore_ns,
            "delta_length": deltas,
            "status": recovered.result.state.status,
        }
        if replay:
            started = perf_counter_ns()
            await settled(recovered, work)
            entry["continue_ns"] = perf_counter_ns() - started
            entry["redo_segments"] = sum(
                n for key, n in redo.items() if key.startswith("segment_")
            )
        metrics.append(entry)
    return metrics


async def sample(
    ir,
    work: Workload,
    mode,
    args,
    recovery,
    *,
    replay=False,
    allocate=False,
    history_times=True,
):
    work.reset()
    with tempfile.TemporaryDirectory(prefix="core-recovery-") as folder:
        sink = None
        recorder = None
        stats_events = Events() if args.events else None
        if mode != "off":
            sink = Sink(
                args, Path(folder) / "commits.db", recovery, timing=not allocate
            )

            class Timed(recovery.RecoveryRecorder):
                def commit(self, kind):
                    if not allocate:
                        sink.incoming = perf_counter_ns()
                    super().commit(kind)
                    if not allocate:
                        sink.commit.append(perf_counter_ns() - sink.incoming)

            strategy = "hybrid" if mode.startswith("h") else mode
            interval = int(mode[1:]) if strategy == "hybrid" else 100
            recorder = Timed(strategy, VERSION, sink.append, interval=interval)

        if allocate:
            gc.collect()
            tracemalloc.start()
        started = perf_counter_ns()
        record = {}
        try:
            options = {} if recorder is None else {"_recovery": recorder}
            invocation = Invocation(
                ir,
                input=work.value,
                context=work.context,
                event_sink=stats_events,
                **options,
            )
            await settled(invocation, work)
            if sink is not None and sink.store is not None:
                flush_started = perf_counter_ns()
                sink.store.flush()
                record["final_flush_ns"] = perf_counter_ns() - flush_started
                sink.confirmed = sink.store.confirmed
            record["verified"] = True
        except BaseException as exc:
            if not (
                recovery is not None
                and isinstance(exc, recovery.RecoveryWriteError)
                and isinstance(exc.__cause__, BudgetExceeded)
            ):
                raise
            record["verified"] = False
            record["stop"] = str(exc.__cause__)
        finally:
            record["elapsed_ns"] = perf_counter_ns() - started
            if allocate:
                # Observe allocation after releasing Core, then release external history.
                options.clear()
                invocation = recorder = None
                gc.collect()
                retained, peak = tracemalloc.get_traced_memory()
                if sink is not None:
                    sink.records.clear()
                gc.collect()
                no_history, _ = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                record["allocation"] = {
                    "peak_bytes": peak,
                    "retained_with_history_bytes": retained,
                    "retained_without_history_bytes": no_history,
                }
        if stats_events is not None:
            record["events"] = {
                "runtime": stats_events.runtime,
                "user": stats_events.user,
            }
        if sink is not None:
            record.update(
                types=dict(sink.types),
                records=sum(sink.types.values()),
                rows=sink.rows,
                record_bytes=sink.bytes,
                largest_record=sink.largest,
                acknowledged=sink.confirmed,
                capture=stats(sink.capture),
                encode=stats(sink.encoding),
                write=stats(sink.writes),
                commit=stats(sink.commit),
            )
            if sink.store is not None:
                record["disk_bytes_including_wal_and_shm"] = sink.store.bytes_on_disk
            if (
                history_times
                and not allocate
                and record["verified"]
                and sink.backend != "count"
            ):
                record["recovery"] = await measure_recovery(
                    ir, work, sink, recovery, args, replay=replay
                )
            if sink.store is not None:
                sink.store.close()
        return record


async def benchmark(args):
    if args.base:
        recovery = None
    else:
        from autoagent.core.runtime import _recovery as recovery

    modes = args.modes.split(",")
    if args.base:
        modes = ["off"]
    rng = random.Random(args.seed)
    results = {}
    manifest = {
        "source_tree": args.source_tree,
        "source_path": str(Path(core.__file__).resolve()),
        "python": platform.python_version(),
        "pydantic": version("pydantic"),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "command": sys.argv,
        "parameters": {
            name: str(value) if isinstance(value, Path) else value
            for name, value in vars(args).items()
        },
        "sqlite": "WAL, synchronous=FULL; batch group explicitly buffers before transaction",
        "runner_sha256": {
            name: sha256((Path(__file__).parent / name).read_bytes()).hexdigest()
            for name in ("run_recovery.py", "workloads.py", "storage.py")
        },
        "results": results,
    }
    selected = None if args.case is None else set(args.case.split(","))
    for name, work in cases(args.quick).items():
        if selected is not None and name not in selected:
            continue
        if args.events:
            work = replace(
                work,
                graph=replace(
                    work.graph,
                    nodes=tuple(
                        replace(node, user_events=UserEvents(node_output=message))
                        for node in work.graph.nodes
                    ),
                ),
            )
        ir = WorkflowCompiler().compile(work.graph)
        results[name] = groups = {mode: {"samples": []} for mode in modes}
        order = list(modes)
        rng.shuffle(order)
        for mode in order:
            warm = await sample(ir, work, mode, args, recovery, history_times=False)
            groups[mode]["warmup"] = warm
        for repeat in range(args.repeats):
            for mode in order if repeat % 2 == 0 else reversed(order):
                group = groups[mode]
                if group["warmup"]["verified"] and (
                    not group["samples"] or group["samples"][-1]["verified"]
                ):
                    group["samples"].append(
                        await sample(
                            ir,
                            work,
                            mode,
                            args,
                            recovery,
                            replay=repeat == 0 and not args.no_replay,
                            history_times=repeat < args.restore_samples,
                        )
                    )
        for mode, group in groups.items():
            group["timing"] = stats(
                [s["elapsed_ns"] for s in group["samples"] if s["verified"]]
            )
            if (
                args.allocation
                and (name in ALLOCATIONS or args.quick)
                and group["timing"]
            ):
                group["allocation"] = await sample(
                    ir, work, mode, args, recovery, allocate=True, history_times=False
                )
        args.output.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(
            f"{args.backend} {name} "
            + " ".join(
                f"{mode}={'ok' if group['timing'] else 'stopped'}"
                for mode, group in groups.items()
            ),
            flush=True,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", action="store_true")
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--events", action="store_true")
    parser.add_argument("--allocation", action="store_true")
    parser.add_argument("--no-replay", action="store_true")
    parser.add_argument("--case")
    parser.add_argument(
        "--backend",
        choices=("count", "memory", "sqlite", "sqlite-batch"),
        default="memory",
    )
    parser.add_argument("--modes", default=",".join(MODES))
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--restore-samples", type=int, default=5)
    parser.add_argument("--seed", type=int, default=441)
    parser.add_argument("--batch", type=int, default=32)
    parser.add_argument("--max-bytes", type=int, default=192 * 1024**2)
    parser.add_argument("--max-rows", type=int, default=3_000_000)
    parser.add_argument("--max-transactions", type=int, default=6000)
    parser.add_argument("--max-seconds", type=float, default=14)
    parser.add_argument("--source-tree", required=True)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(benchmark(parser.parse_args()))


if __name__ == "__main__":
    main()
