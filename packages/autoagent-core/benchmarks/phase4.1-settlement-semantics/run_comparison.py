"""Compare committed Core revisions using the same Phase 3.1 workload driver."""

import argparse
import os
import subprocess
import sys
import tarfile
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

BASELINE = "4892ff66e971eb66c59f6baa20a2b15babdcaddf"
CORE_SOURCE = "packages/autoagent-core/src"
BENCHMARKS = Path(__file__).resolve().parents[1]
ROOT = BENCHMARKS.parents[2]


def extract_source(revision: str, destination: Path) -> Path:
    archive = subprocess.check_output(
        ["git", "archive", revision, CORE_SOURCE], cwd=ROOT
    )
    with tarfile.open(fileobj=BytesIO(archive)) as files:
        files.extractall(destination, filter="data")
    return destination / CORE_SOURCE


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args()
    baseline = BASELINE
    candidate = subprocess.check_output(
        [
            "git",
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{args.candidate}^{{commit}}",
        ],
        cwd=ROOT,
        text=True,
    ).strip()
    output_dir = args.output_dir.resolve()
    rounds = (
        (baseline, "phase3-baseline-first"),
        (candidate, "phase41-candidate-first"),
        (candidate, "phase41-candidate-second"),
        (baseline, "phase3-baseline-second"),
    )
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    if any((output_dir / f"{name}.json").exists() for _, name in rounds):
        parser.error("Choose an output directory without existing comparison results.")
    output_dir.mkdir(parents=True, exist_ok=True)
    workload = BENCHMARKS / "phase3.1-resumable-execution" / "run_phase11.py"

    with TemporaryDirectory(prefix="phase41-core-") as temporary:
        scratch = Path(temporary)
        sources = {
            baseline: extract_source(baseline, scratch / "baseline"),
            candidate: extract_source(candidate, scratch / "candidate"),
        }
        for revision, name in rounds:
            subprocess.run(
                [
                    sys.executable,
                    str(workload),
                    "--revision",
                    revision,
                    "--output",
                    str(output_dir / f"{name}.json"),
                    "--repeats",
                    str(args.repeats),
                    *(("--quick",) if args.quick else ()),
                ],
                cwd=ROOT,
                env={**os.environ, "PYTHONPATH": str(sources[revision])},
                check=True,
            )


if __name__ == "__main__":
    main()
