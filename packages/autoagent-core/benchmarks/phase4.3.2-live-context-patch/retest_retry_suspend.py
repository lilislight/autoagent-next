"""Targeted ABAB interleaved re-measurement of retry_suspend_respond (Phase 4.3.2 vs 4.3.1)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_phase432_bench import CountingSink, build_retry_suspend_respond, run_once

from autoagent import core
from autoagent.core import WorkflowCompiler


async def measure_one(
    rounds: int, level: str | None, warmups: int, repeats: int
) -> dict[str, Any]:
    wf, inp, ctx, expected = build_retry_suspend_respond(rounds)
    ir = WorkflowCompiler().compile(wf)
    [exit_id] = ir.exit_node_ids

    def make_sink() -> CountingSink | None:
        return None if level is None else CountingSink(level)

    for _ in range(warmups):
        await run_once(
            ir, inp, ctx, exit_id, expected, make_sink(), is_suspend_case=True
        )

    samples_ns: list[int] = []
    for _ in range(repeats):
        started = perf_counter_ns()
        await run_once(
            ir, inp, ctx, exit_id, expected, make_sink(), is_suspend_case=True
        )
        samples_ns.append(perf_counter_ns() - started)

    return {
        "samples_ns": samples_ns,
        "median_ns": int(statistics.median(samples_ns)),
        "median_ms": round(statistics.median(samples_ns) / 1e6, 3),
        "source_path": str(Path(core.__file__).resolve()),
    }


def worker(args: argparse.Namespace) -> None:
    results = {}
    for rounds in (500, 2000):
        for level in (None, "standard"):
            tag = f"rounds_{rounds}/{'off' if level is None else level}"
            results[tag] = asyncio.run(
                measure_one(rounds, level, args.warmups, args.repeats)
            )
    print(json.dumps(results))


def orchestrate(args: argparse.Namespace) -> None:
    env_base = os.environ.copy()
    env_base["PYTHONPATH"] = str(args.baseline_src)
    env_cand = os.environ.copy()
    env_cand.pop("PYTHONPATH", None)

    order = [
        ("baseline", env_base),
        ("candidate", env_cand),
        ("baseline", env_base),
        ("candidate", env_cand),
    ]
    runs: list[dict[str, Any]] = []
    for idx, (label, env) in enumerate(order, start=1):
        proc = subprocess.run(
            [
                sys.executable,
                __file__,
                "--worker",
                "--warmups",
                str(args.warmups),
                "--repeats",
                str(args.repeats),
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        runs.append({"round": idx, "label": label, "results": json.loads(proc.stdout)})

    summary: dict[str, Any] = {}
    keys = list(runs[0]["results"].keys())
    for k in keys:
        b_samples = [
            s
            for r in runs
            if r["label"] == "baseline"
            for s in r["results"][k]["samples_ns"]
        ]
        c_samples = [
            s
            for r in runs
            if r["label"] == "candidate"
            for s in r["results"][k]["samples_ns"]
        ]
        bm = statistics.median(b_samples)
        cm = statistics.median(c_samples)
        summary[k] = {
            "baseline_median_ms": round(bm / 1e6, 3),
            "candidate_median_ms": round(cm / 1e6, 3),
            "delta_pct": round((cm - bm) / bm * 100, 2),
            "baseline_round_medians_ms": [
                r["results"][k]["median_ms"] for r in runs if r["label"] == "baseline"
            ],
            "candidate_round_medians_ms": [
                r["results"][k]["median_ms"] for r in runs if r["label"] == "candidate"
            ],
        }
        print(
            f"{k:24s} | base={summary[k]['baseline_median_ms']:7.3f}ms "
            f"| cand={summary[k]['candidate_median_ms']:7.3f}ms "
            f"| delta={summary[k]['delta_pct']:+6.2f}% "
            f"| rounds B={summary[k]['baseline_round_medians_ms']} C={summary[k]['candidate_round_medians_ms']}"
        )

    payload = {
        "environment": {
            "baseline_revision": args.baseline_revision,
            "candidate_revision": args.candidate_revision,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "logical_cpus": os.cpu_count(),
            "pydantic": version("pydantic"),
        },
        "parameters": {
            "pattern": "ABAB",
            "warmups": args.warmups,
            "repeats_per_round": args.repeats,
            "total_samples_per_side": args.repeats * 2,
        },
        "summary": summary,
        "runs": runs,
    }
    args.output.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--baseline-src", type=Path)
    parser.add_argument(
        "--baseline-revision", default="2c5c3e89be738d14f75ca78f0b6c7ebd048f4e51"
    )
    parser.add_argument("--candidate-revision", default="working-tree-r1-r3")
    parser.add_argument("--warmups", type=int, default=2)
    parser.add_argument("--repeats", type=int, default=9)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.worker:
        worker(args)
    else:
        orchestrate(args)


if __name__ == "__main__":
    main()
