"""Time representative CommandTools workloads and sample Python allocation peaks."""

import argparse
import asyncio
import hashlib
import json
import os
import platform
import statistics
import sys
import time
import tracemalloc
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from autoagent.agent.builtins import CommandTools, commands
from autoagent.agent.models import LLMToolCall, TextContent


async def invoke(tool: Any, **args: Any) -> dict[str, Any]:
    result = await tool.ainvoke(
        LLMToolCall(
            call_id="bench",
            name=tool.definition.name,
            arguments=json.dumps(args),
        )
    )
    assert not result.is_error, result
    [text] = result.content
    assert isinstance(text, TextContent)
    return json.loads(text.text)


async def run_large_output(
    workspace: Path, total_bytes: int, retained_bytes: int
) -> dict[str, Any]:
    chunk = "a" * 4095 + "\n"
    count = total_bytes // len(chunk)
    cmd = [
        sys.executable,
        "-c",
        f"import sys; c = {chunk!r}; w = sys.stdout.write\nfor _ in range({count}): w(c)\n",
    ]
    async with CommandTools(workspace, max_retained_bytes=retained_bytes) as api:
        res = await invoke(api.execute_command, command=cmd, yield_seconds=30)
        assert res["state"] == "exited" and res["exit_code"] == 0
        record = api._records[res["process_id"]]
        assert record.handle is not None
        return {
            "total_output_bytes": record.handle.end_offset,
            "retained_bytes": record.handle.end_offset - res["retained_start"],
            "retained_start": res["retained_start"],
            "truncated": res["truncated"],
        }


async def run_concurrent_processes(
    workspace: Path, concurrency: int, per_process_bytes: int, retained_bytes: int
) -> dict[str, Any]:
    chunk = "b" * 4095 + "\n"
    count = per_process_bytes // len(chunk)
    cmd = [
        sys.executable,
        "-c",
        f"import sys; c = {chunk!r}; w = sys.stdout.write\nfor _ in range({count}): w(c)\n",
    ]
    async with CommandTools(
        workspace,
        max_running_processes=concurrency,
        max_records=max(concurrency, 16),
        max_retained_bytes=retained_bytes,
    ) as api:
        started = await asyncio.gather(
            *(
                invoke(api.execute_command, command=cmd, yield_seconds=0)
                for _ in range(concurrency)
            )
        )
        finished = await asyncio.gather(
            *(
                invoke(
                    api.manage_process,
                    operation="wait",
                    process_id=item["process_id"],
                    cursor=item["next_cursor"],
                    wait_seconds=30,
                )
                for item in started
            )
        )
        assert all(
            item["state"] == "exited" and item["exit_code"] == 0 for item in finished
        )
        total = 0
        retained = 0
        for item in finished:
            record = api._records[item["process_id"]]
            assert record.handle is not None
            total += record.handle.end_offset
            retained += record.handle.end_offset - item["retained_start"]
        return {
            "concurrency": concurrency,
            "total_output_bytes": total,
            "retained_bytes": retained,
        }


async def run_paginated_reads(workspace: Path, total_bytes: int) -> dict[str, Any]:
    chunk = "c" * 4095 + "\n"
    count = total_bytes // len(chunk)
    cmd = [
        sys.executable,
        "-c",
        f"import sys; c = {chunk!r}; w = sys.stdout.write\nfor _ in range({count}): w(c)\n",
    ]
    async with CommandTools(workspace, max_retained_bytes=total_bytes) as api:
        res = await invoke(api.execute_command, command=cmd, yield_seconds=30)
        assert res["state"] == "exited" and res["exit_code"] == 0
        pid = res["process_id"]
        pages = 1
        collected = len(res["output"].encode("utf-8"))
        cursor = res["next_cursor"]
        while res["has_more"]:
            res = await invoke(
                api.manage_process, operation="read", process_id=pid, cursor=cursor
            )
            pages += 1
            collected += len(res["output"].encode("utf-8"))
            cursor = res["next_cursor"]
        assert collected == total_bytes
        return {"pages": pages, "read_bytes": collected}


async def measure(workspace: Path, repeats: int) -> dict[str, Any]:
    workloads = [
        (
            "large_output_16mib",
            lambda: run_large_output(workspace, 16 * 1024 * 1024, 1024 * 1024),
        ),
        (
            "concurrent_8x1mib",
            lambda: run_concurrent_processes(workspace, 8, 1024 * 1024, 256 * 1024),
        ),
        ("paginated_read_1mib", lambda: run_paginated_reads(workspace, 1024 * 1024)),
    ]
    results: dict[str, Any] = {}
    for name, fn in workloads:
        meta = await fn()
        samples: list[float] = []
        for _ in range(repeats):
            t0 = time.perf_counter()
            meta = await fn()
            samples.append(round((time.perf_counter() - t0) * 1000, 3))
        tracemalloc.start()
        try:
            meta = await fn()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        results[name] = {
            "samples_ms": samples,
            "median_ms": statistics.median(samples),
            "python_peak_bytes": peak,
            **meta,
        }
    return {"results": results}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--base-revision", required=True)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive.")

    source = Path(commands.__file__).parent
    environment = {
        "base_revision": args.base_revision,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpus": os.cpu_count(),
        "source_sha256": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(source.glob("*.py"))
        },
        "repeats": args.repeats,
        "warmups": 1,
    }
    with TemporaryDirectory(prefix="agent-command-tools-bench-") as work:
        result = await measure(Path(work), args.repeats)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump({"environment": environment, **result}, output, indent=2)
        output.write("\n")


if __name__ == "__main__":
    asyncio.run(main())
