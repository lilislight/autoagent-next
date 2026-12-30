"""Time representative FileTools calls and sample Python allocation peaks."""

import argparse
import asyncio
import hashlib
import json
import os
import platform
import statistics
import time
import tracemalloc
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from autoagent.agent.builtins import FileTools, files
from autoagent.agent.models import LLMToolCall, TextContent
from autoagent.agent.tools import FunctionTool


async def measure(workspace: Path, repeats: int) -> dict[str, Any]:
    tools = FileTools(workspace, on_change=lambda change: None)
    rows = 240_000
    corpus = b"line with ordinary text and enough data to scan efficiently\n" * rows
    (workspace / "scan.txt").write_bytes(corpus + b"final needle#123\n")
    for index in range(100):
        candidate = workspace / "tree" / str(index)
        candidate.mkdir(parents=True)
        (candidate / ("a" * 140 + "b.txt")).write_bytes(b"data")
    adversarial = "a*" * 100 + "z"
    dense = b"ab" * 300_000
    small = b"regular row\n" * 500 + b"replace this\n"
    edit = "edit_file"

    cases: list[tuple[str, str, dict[str, Any], bytes | None, str]] = [
        (
            "ordinary_edit",
            edit,
            {
                "path": "edit.txt",
                "edits": [
                    {"old_text": "replace this", "new_text": "updated"},
                ],
            },
            small,
            "Edited",
        ),
        (
            "dense_single_edit",
            edit,
            {
                "path": "edit.txt",
                "edits": [
                    {"old_text": "a", "new_text": "c", "replace_all": True},
                ],
            },
            dense,
            "Edited",
        ),
        (
            "dense_batch_edit",
            edit,
            {
                "path": "edit.txt",
                "edits": [
                    {"old_text": "a", "new_text": "c", "replace_all": True},
                    {"old_text": "b", "new_text": "", "replace_all": True},
                ],
            },
            dense,
            "Edited",
        ),
        (
            "reject_expansion",
            edit,
            {
                "path": "edit.txt",
                "edits": [
                    {"old_text": "a", "new_text": "c" * 4096, "replace_all": True},
                ],
            },
            dense,
            "8 MiB",
        ),
        (
            "read_late_offset",
            "read_file",
            {"path": "scan.txt", "offset": rows + 1},
            None,
            "final needle#123",
        ),
        (
            "grep_large_text",
            "grep",
            {"path": "scan.txt", "pattern": r"needle#[0-9]+", "context": 1},
            None,
            "1 matching lines",
        ),
        (
            "pathological_glob",
            "glob",
            {"path": "tree", "pattern": "**/" * 300 + adversarial},
            None,
            "No entries matched",
        ),
        (
            "pathological_include",
            "grep",
            {"path": "tree", "pattern": "data", "include": adversarial},
            None,
            "No matching lines",
        ),
    ]

    async def invoke(tool: FunctionTool, call: LLMToolCall, expected: str) -> None:
        result = await tool.ainvoke(call)
        assert result.is_error == (call.call_id == "reject_expansion"), result
        [text] = result.content
        assert isinstance(text, TextContent) and expected in text.text, result

    results = {}
    for case, name, args, reset, expected in cases:
        tool = getattr(tools, name)
        call = LLMToolCall(call_id=case, name=name, arguments=json.dumps(args))
        if reset is not None:
            (workspace / "edit.txt").write_bytes(reset)
        await invoke(tool, call, expected)
        samples = []
        for _ in range(repeats):
            if reset is not None:
                (workspace / "edit.txt").write_bytes(reset)
            started = time.perf_counter()
            await invoke(tool, call, expected)
            samples.append(round((time.perf_counter() - started) * 1000, 3))
        if reset is not None:
            (workspace / "edit.txt").write_bytes(reset)
        tracemalloc.start()
        try:
            await invoke(tool, call, expected)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        if case == "reject_expansion":
            assert (workspace / "edit.txt").read_bytes() == dense
        results[case] = {
            "samples_ms": samples,
            "median_ms": statistics.median(samples),
            "python_peak_bytes": peak,
        }
    return {
        "scan_rows_before_match": rows,
        "scan_bytes": (workspace / "scan.txt").stat().st_size,
        "dense_input_bytes": len(dense),
        "dense_matches_per_edit": len(dense) // 2,
        "tree_files": 100,
        "results": results,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--base-revision", required=True)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive.")
    source = Path(files.__file__).parent
    environment = {
        "base_revision": args.base_revision,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpus": os.cpu_count(),
        "pathspec": version("pathspec"),
        "regex": version("regex"),
        "source_sha256": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(source.glob("*.py"))
        },
        "repeats": args.repeats,
        "warmups": 1,
    }
    with TemporaryDirectory(prefix="agent-file-tools-bench-") as work:
        result = await measure(Path(work), args.repeats)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump({"environment": environment, **result}, output, indent=2)
        output.write("\n")


if __name__ == "__main__":
    asyncio.run(main())
