"""Crash a real driver after a parallel commit and restart in a fresh process."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from time import perf_counter_ns

from storage import Journal

from autoagent.core import (
    Edge,
    Invocation,
    Node,
    Operator,
    RuntimeAPI,
    Suspension,
    Workflow,
)
from autoagent.core.runtime._recovery import RecoveryRecorder, rebuild, restore, seal

VERSION = "parallel-crash-v1"
CRASHED = 71


async def child(action: str, folder: Path, mode: str, batch: int):
    journal = Journal(folder / "recovery.db", batch=batch)
    effects = folder / "external-effects.txt"
    active, waiting = asyncio.Event(), asyncio.Event()

    def effect(kind: str):
        with effects.open("a", encoding="utf-8") as stream:
            stream.write(kind + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def start(value: int) -> int:
        effect("start")
        return value

    async def independent(value: int) -> int:
        effect("b")
        active.set()
        if action == "write":
            await asyncio.Future()
        return value + 20

    def interactive(value: int) -> Suspension:
        effect("c")
        waiting.set()
        return RuntimeAPI.current().suspend(request=value, output=value)

    async def fast(value: int) -> int:
        if action == "write":
            await active.wait()
            await waiting.wait()
        effect("a")
        return value + 10

    def answer(value: int, reply: int) -> int:
        effect("response")
        return value + reply

    graph = Workflow(
        "crash",
        (
            Node("start", Operator("start", start)),
            Node("a", Operator("fast", fast)),
            Node("b", Operator("independent", independent)),
            Node(
                "c",
                Operator("interactive", interactive, continuations={"answer": answer}),
            ),
        ),
        tuple(Edge(name, "start", name) for name in ("a", "b", "c")),
    )

    if action == "write":

        def append(entry):
            journal.append(entry["commit"], entry["full"], seal(entry))
            if entry["kind"] == "node_settled" and invocation.result.outputs == {
                "a": 11
            }:
                os._exit(CRASHED)

        invocation = Invocation(
            graph,
            invocation_id="recover-original",
            input=1,
            _recovery=RecoveryRecorder(mode, VERSION, append, interval=3),
        )
        await invocation.run()
        raise AssertionError("Writer was meant to terminate inside persistence")

    [acknowledged] = journal.connection.execute(
        "SELECT max(number) FROM commits"
    ).fetchone()
    [total] = journal.connection.execute("SELECT count(*) FROM commits").fetchone()
    history = journal.records(acknowledged)
    started = perf_counter_ns()
    recovered = restore(graph, history, target=acknowledged, version=VERSION)
    restore_ns = perf_counter_ns() - started
    assert recovered.id == "recover-original"
    assert recovered.result.state.status == "paused"
    [suspension] = recovered.result.state.suspensions
    assert recovered.result.state.suspensions[suspension].request == 1
    recovered.respond({suspension: 30})
    result = await recovered.run()
    assert result.outputs == {"a": 11, "b": 21, "c": 31}
    truncated = [*history[:-1], history[-1][:-3]]
    try:
        rebuild(truncated, acknowledged)
    except ValueError:
        rejected_truncation = True
    else:
        raise AssertionError("Truncated record was accepted")
    counts = Counter(effects.read_text(encoding="utf-8").splitlines())
    assert counts == {
        "start": 1,
        "c": 1,
        "b": 2,
        "response": 1,
        "a": 1 if batch == 1 else 2,
    }
    print(
        json.dumps(
            {
                "acknowledged": acknowledged,
                "sqlite_rows": total,
                "restore_ns": restore_ns,
                "record_rows_read": len(history),
                "side_effect_counts": counts,
                "outputs": dict(result.outputs),
                "rejected_truncation": rejected_truncation,
            }
        )
    )
    journal.close()


def run(args):
    results = []
    for mode in ("full", "delta", "hybrid"):
        for batch in (1, 4):
            with tempfile.TemporaryDirectory(prefix="core-recovery-crash-") as folder:
                argv = [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--folder",
                    folder,
                    "--mode",
                    mode,
                    "--batch",
                    str(batch),
                ]
                writer = subprocess.run(
                    [*argv, "--action", "write"], check=False, timeout=10
                )
                assert writer.returncode == CRASHED
                reader = subprocess.run(
                    [*argv, "--action", "restore"],
                    check=True,
                    capture_output=True,
                    timeout=10,
                )
                results.append(
                    {"mode": mode, "batch": batch, **json.loads(reader.stdout)}
                )
    args.output.write_text(
        json.dumps({"source_tree": args.source_tree, "results": results}, indent=2)
        + "\n",
        encoding="utf-8",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=("write", "restore"))
    parser.add_argument("--folder", type=Path)
    parser.add_argument("--mode")
    parser.add_argument("--batch", type=int)
    parser.add_argument("--source-tree")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.action:
        asyncio.run(child(args.action, args.folder, args.mode, args.batch))
    else:
        run(args)


if __name__ == "__main__":
    main()
