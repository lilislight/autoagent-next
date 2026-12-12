"""Repeat the ordinary Event Off scalar Chain using the existing v2 workload."""

import argparse
import json
import platform
import runpy
from pathlib import Path

from autoagent.core import Invocation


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
    workflow = bench["_build_scalar_chain"](2000)

    def verify(result, sink) -> str:
        bench["_assert_completed"](result)
        assert result.outputs == {"n1999": 2000}
        return "n1999=2000"

    result = bench["_measure_case"](
        "scalar_chain_2k",
        "off",
        2000,
        lambda sink: Invocation(workflow, input=0, event_sink=sink).run(),
        verify,
        warmups=2,
        repeats=10,
    )
    result.update(
        source_tree=args.source_tree,
        platform=platform.platform(),
        python=platform.python_version(),
        warmups=2,
        repeats=10,
    )
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
