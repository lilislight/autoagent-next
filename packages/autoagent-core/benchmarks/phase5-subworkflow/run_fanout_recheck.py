"""Repeat the v2 32-way Event Off fanout in a separate process."""

from __future__ import annotations

import argparse
import json
import platform
import runpy
from pathlib import Path
from typing import Any

from autoagent.core import Invocation, InvocationResult


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-tree", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    runner = (
        Path(__file__).resolve().parents[1]
        / "core-simplification"
        / "run_simplification_bench_v2.py"
    )
    bench = runpy.run_path(str(runner))
    workflow = bench["_build_large_object_fanout"](32)
    data = bench["_make_large_payload"](1000)

    def verify(result: InvocationResult, sink: Any) -> str:
        bench["_assert_completed"](result)
        assert result.outputs == {f"b{i}": 1999 for i in range(32)}
        return "32x1999"

    result = bench["_measure_case"](
        "large_object_fanout_32",
        "off",
        32,
        lambda sink: Invocation(workflow, input=data, event_sink=sink).run(),
        verify,
        warmups=3,
        repeats=30,
    )
    result.update(
        source_tree=args.source_tree,
        platform=platform.platform(),
        python=platform.python_version(),
        warmups=3,
        repeats=30,
    )
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
