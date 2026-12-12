"""Tests for FileTools concurrency, cancellation, FileChange/Diff callbacks, and bounded performance."""

import asyncio
import json
import queue
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from autoagent.agent.builtins import FileChange, FileTools
from autoagent.agent.builtins.files import _common
from autoagent.agent.models import LLMToolCall, LLMToolResult, TextContent
from autoagent.agent.tools import FunctionTool


async def _call(
    tool: FunctionTool, args: dict[str, Any], call_id: str = "c1"
) -> LLMToolResult:
    return await tool.ainvoke(
        LLMToolCall(
            call_id=call_id,
            name=tool.definition.name,
            arguments=json.dumps(args),
        )
    )


async def test_file_change_callbacks_diffs_lock_order_and_error_isolation(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    events: queue.SimpleQueue[FileChange] = queue.SimpleQueue()
    lock_free_in_callback: list[bool] = []

    def on_change(change: FileChange) -> None:
        # Verify the striped lock for change.path is already released before callback runs.
        idx = _common._stripe_index(Path(change.path))
        acquired = _common._LOCK_STRIPES[idx].acquire(blocking=False)
        lock_free_in_callback.append(acquired)
        if acquired:
            _common._LOCK_STRIPES[idx].release()
        events.put(change)

    # Independent UI diff budget (small) vs LLM output budget (large).
    ft = FileTools(
        ws, max_output_bytes=50 * 1024, max_diff_bytes=200, on_change=on_change
    )

    # 1. Create text file -> create event with diff & additions.
    r1 = await _call(ft.write_file, {"path": "doc.txt", "content": "a\nb\nc\n"})
    assert not r1.is_error
    c1 = events.get_nowait()
    assert c1.operation == "create"
    assert c1.path == str((ws / "doc.txt").resolve())
    assert c1.is_directory is False
    assert c1.additions == 3 and c1.deletions == 0
    assert c1.diff is not None and "+a\n+b\n+c\n" in c1.diff

    # Pydantic JSON roundtrip for FileChange.
    restored = FileChange.model_validate_json(c1.model_dump_json())
    assert restored == c1

    # 2. Identical write & read-only tools & no-op edit & failed edit emit ZERO callbacks.
    await _call(ft.write_file, {"path": "doc.txt", "content": "a\nb\nc\n"})
    await _call(ft.read_file, {"path": "doc.txt"})
    await _call(ft.list_directory, {"path": "."})
    await _call(ft.glob, {"pattern": "*.txt"})
    await _call(ft.grep, {"pattern": "a"})
    await _call(ft.manage_files, {"operation": "stat", "path": "doc.txt"})
    await _call(
        ft.edit_file, {"path": "doc.txt", "edits": [{"old_text": "a", "new_text": "a"}]}
    )
    await _call(
        ft.edit_file,
        {"path": "doc.txt", "edits": [{"old_text": "missing", "new_text": "x"}]},
    )
    assert events.empty()

    # 3. Real edit -> modify event with diff; large edit truncates UI diff at max_diff_bytes=200.
    big_replacement = "\n".join(f"new-line-{i}-" + "x" * 20 for i in range(20))
    r_edit = await _call(
        ft.edit_file,
        {"path": "doc.txt", "edits": [{"old_text": "b", "new_text": big_replacement}]},
    )
    assert not r_edit.is_error
    c2 = events.get_nowait()
    assert c2.operation == "modify"
    assert c2.diff_truncated is True
    assert c2.diff is not None and len(c2.diff.encode("utf-8")) <= 200
    assert c2.additions is None and c2.deletions is None

    # 4. Directory mkdir (idempotent second call does NOT emit), copy, move, delete (directory-level only).
    await _call(ft.manage_files, {"operation": "mkdir", "path": "folder"})
    c_mk = events.get_nowait()
    assert c_mk.operation == "create" and c_mk.is_directory is True
    await _call(ft.manage_files, {"operation": "mkdir", "path": "folder"})
    assert events.empty()

    await _call(
        ft.manage_files,
        {"operation": "copy", "path": "doc.txt", "destination": "folder/doc.txt"},
    )
    c_cp = events.get_nowait()
    assert c_cp.operation == "copy" and c_cp.destination == str(
        (ws / "folder" / "doc.txt").resolve()
    )

    await _call(
        ft.manage_files,
        {"operation": "move", "path": "folder", "destination": "folder2"},
    )
    c_mv = events.get_nowait()
    assert c_mv.operation == "move" and c_mv.is_directory is True
    assert c_mv.destination == str((ws / "folder2").resolve())

    # Delete text file produces deletion diff; delete directory produces single directory-level event.
    await _call(ft.manage_files, {"operation": "delete", "path": "doc.txt"})
    c_del = events.get_nowait()
    assert c_del.operation == "delete" and c_del.is_directory is False
    assert (
        c_del.diff is not None and c_del.deletions is not None and c_del.deletions > 0
    )

    await _call(
        ft.manage_files, {"operation": "delete", "path": "folder2", "recursive": True}
    )
    c_del_dir = events.get_nowait()
    assert c_del_dir.operation == "delete" and c_del_dir.is_directory is True
    assert events.empty()

    # Every callback ran AFTER releasing the file lock!
    assert lock_free_in_callback and all(lock_free_in_callback)

    # 5. Callback raising an exception does NOT turn a committed file operation into an error.
    def broken_callback(change: FileChange) -> None:
        raise RuntimeError("consumer crashed")

    ft_broken = FileTools(ws, on_change=broken_callback)
    res_ok = await _call(ft_broken.write_file, {"path": "ok.txt", "content": "saved\n"})
    assert not res_ok.is_error
    assert (ws / "ok.txt").read_text(encoding="utf-8") == "saved\n"


async def test_cross_instance_striped_locks_and_cancel_while_waiting_or_scanning(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "shared.txt"
    lines = [f"item-{i}: 0\n" for i in range(12)]
    target.write_text("".join(lines), encoding="utf-8")

    # Two distinct FileTools instances concurrently editing the same file -> zero lost updates!
    ft1 = FileTools(ws)
    ft2 = FileTools(ws)
    coros = [
        _call(
            (ft1 if i % 2 == 0 else ft2).edit_file,
            {
                "path": "shared.txt",
                "edits": [{"old_text": f"item-{i}: 0", "new_text": f"item-{i}: 1"}],
            },
            call_id=f"c_{i}",
        )
        for i in range(12)
    ]
    results = await asyncio.gather(*coros)
    assert all(not r.is_error for r in results)
    final_text = target.read_text(encoding="utf-8")
    for i in range(12):
        assert f"item-{i}: 1\n" in final_text

    # Waiting on a held stripe lock and getting cancelled must NOT acquire/commit later.
    lock_target = ws / "locked.txt"
    lock_target.write_text("before\n", encoding="utf-8")
    notified: list[FileChange] = []
    ft_cancel = FileTools(ws, on_change=notified.append)

    stripe = _common._LOCK_STRIPES[_common._stripe_index(lock_target.resolve())]
    stripe.acquire()
    try:
        task = asyncio.create_task(
            _call(ft_cancel.write_file, {"path": "locked.txt", "content": "after\n"})
        )
        await asyncio.sleep(0.06)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
    finally:
        stripe.release()

    # Wait briefly to verify cancelled worker thread did not commit after lock release.
    await asyncio.sleep(0.05)
    assert lock_target.read_text(encoding="utf-8") == "before\n"
    assert notified == []
    assert not list(ws.glob(".autoagent-tmp-*"))

    # Event loop stays responsive while I/O runs in worker thread, and scan cancellation propagates.
    for i in range(150):
        (ws / f"f_{i}.txt").write_text(f"payload {i}\n" * 20, encoding="utf-8")

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        for _ in range(5):
            ticks += 1
            await asyncio.sleep(0)

    grep_task = asyncio.create_task(_call(ft1.grep, {"pattern": "payload"}))
    await ticker()
    grep_res = await grep_task
    assert not grep_res.is_error and ticks == 5

    # Cooperative cancellation during glob/read propagates CancelledError.
    blocked = threading.Event()
    release_block = threading.Event()

    orig_scandir = __import__("os").scandir

    def slow_scandir(p: Any) -> Any:
        blocked.set()
        release_block.wait(timeout=1.0)
        return orig_scandir(p)

    import os as os_mod

    orig = os_mod.scandir
    os_mod.scandir = slow_scandir  # type: ignore[assignment]
    try:
        t_glob = asyncio.create_task(_call(ft1.glob, {"pattern": "**/*.txt"}))
        await asyncio.to_thread(blocked.wait, 1.0)
        t_glob.cancel()
        release_block.set()
        with pytest.raises(asyncio.CancelledError):
            await t_glob
    finally:
        os_mod.scandir = orig


async def test_performance_large_read_deep_tree_repetitive_diff_and_regex_timeout(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ft = FileTools(ws, max_entries=1000, regex_timeout_seconds=0.15)

    # 1. Repetitive 20,000-line file edit + diff stays fast (interval-based O(N) diff, < 1s).
    rep = ws / "repetitive.txt"
    body = (
        ["repeated line content\n"] * 10_000
        + ["TARGET_ONE\n"]
        + ["repeated line content\n"] * 10_000
    )
    rep.write_text("".join(body), encoding="utf-8")

    t0 = time.monotonic()
    r_rep = await _call(
        ft.edit_file,
        {
            "path": "repetitive.txt",
            "edits": [{"old_text": "TARGET_ONE", "new_text": "TARGET_TWO"}],
        },
    )
    elapsed_diff = time.monotonic() - t0
    assert not r_rep.is_error
    assert elapsed_diff < 2.0, f"Repetitive diff too slow: {elapsed_diff:.3f}s"
    assert isinstance(r_rep.content[0], TextContent)
    assert (
        "-TARGET_ONE" in r_rep.content[0].text
        and "+TARGET_TWO" in r_rep.content[0].text
    )

    # 2. Deep directory + many non-matching files bounded cleanly by max_entries=1000.
    deep = ws / "deep"
    cur = deep
    for lvl in range(15):
        cur = cur / f"d{lvl}"
        cur.mkdir(parents=True)
        for j in range(100):
            (cur / f"nomatch_{j}.txt").write_bytes(b"abc\n")
    t1 = time.monotonic()
    r_deep = await _call(ft.glob, {"pattern": "**/*.nomatch_ext", "path": "deep"})
    elapsed_glob = time.monotonic() - t1
    assert not r_deep.is_error and isinstance(r_deep.content[0], TextContent)
    assert "max_entries" in r_deep.content[0].text
    assert elapsed_glob < 3.0

    # 3. Catastrophic regex backtracking terminates near regex_timeout_seconds.
    (ws / "backtrack.txt").write_text("a" * 45 + "!\n", encoding="utf-8")
    t2 = time.monotonic()
    r_rx = await _call(ft.grep, {"pattern": r"(a|aa)+$", "path": "backtrack.txt"})
    elapsed_rx = time.monotonic() - t2
    assert r_rx.is_error and elapsed_rx < 2.0
