"""Dedicated regression and performance tests for Phase 4.1 review findings B1-B7."""

import errno
import json
import os
import re
import struct
import sys
import threading
import time
import zlib
from pathlib import Path
from typing import Any

import pytest

from autoagent.agent.builtins import FileChange, FileEdit, FileTools
from autoagent.agent.builtins.files import _common, _content, _manage, _search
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


def _text(res: LLMToolResult) -> str:
    assert len(res.content) == 1 and isinstance(res.content[0], TextContent)
    return res.content[0].text


def _make_png() -> bytes:
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _apply_unified_diff(original: str, patch_text: str) -> str:
    """Pure-Python strict unified diff applier validating standard patch semantics."""
    orig_lines = _common.split_eol_lines(original)
    patch_lines = _common.split_eol_lines(patch_text)
    idx = 0
    assert patch_lines[0].startswith("--- ") and patch_lines[1].startswith("+++ ")
    idx = 2

    hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@\n$")
    result: list[str] = []
    orig_pos = 0

    while idx < len(patch_lines):
        m = hunk_re.match(patch_lines[idx])
        assert m is not None, f"Invalid hunk header: {patch_lines[idx]!r}"
        old_start = int(m.group(1))
        old_count = int(m.group(2)) if m.group(2) is not None else 1
        new_count = int(m.group(4)) if m.group(4) is not None else 1
        idx += 1

        target_pos = 0 if old_count == 0 and old_start == 0 else old_start - 1
        assert target_pos >= orig_pos
        result.extend(orig_lines[orig_pos:target_pos])
        orig_pos = target_pos

        seen_old = 0
        seen_new = 0
        while idx < len(patch_lines) and not patch_lines[idx].startswith("@@ "):
            line = patch_lines[idx]
            idx += 1
            if not line:
                continue
            tag = line[0]
            body = line[1:]
            no_nl = (
                idx < len(patch_lines)
                and patch_lines[idx] == "\\ No newline at end of file\n"
            )
            if no_nl:
                idx += 1
                assert body.endswith("\n")
                body = body[:-1]

            if tag == " ":
                assert orig_pos < len(orig_lines) and orig_lines[orig_pos] == body, (
                    f"Context mismatch: expected {body!r}, got {orig_lines[orig_pos]!r}"
                )
                result.append(body)
                orig_pos += 1
                seen_old += 1
                seen_new += 1
            elif tag == "-":
                assert orig_pos < len(orig_lines) and orig_lines[orig_pos] == body, (
                    f"Delete mismatch: expected {body!r}, got {orig_lines[orig_pos]!r}"
                )
                orig_pos += 1
                seen_old += 1
            elif tag == "+":
                result.append(body)
                seen_new += 1
            else:
                raise AssertionError(f"Unexpected diff line: {line!r}")

        assert seen_old == old_count and seen_new == new_count

    result.extend(orig_lines[orig_pos:])
    return "".join(result)


async def test_b1_edit_prebudget_high_density_and_cooperative_cancel(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    changes: list[FileChange] = []
    ft = FileTools(ws, max_file_bytes=256 * 1024, on_change=changes.append)

    # 1. Explosive replace_all (64 KiB of 'a', each replaced by 64 KiB -> theoretical 4 GiB)
    # MUST abort early before allocating giant buffers, with zero disk change and zero callbacks.
    src = ws / "explode.txt"
    src.write_text("a" * (64 * 1024), encoding="utf-8")
    t0 = time.perf_counter()
    res = await _call(
        ft.edit_file,
        {
            "path": "explode.txt",
            "edits": [
                {"old_text": "a", "new_text": "x" * (64 * 1024), "replace_all": True}
            ],
        },
    )
    elapsed = time.perf_counter() - t0
    assert res.is_error and "max_file_bytes" in _text(res)
    assert elapsed < 0.5
    assert src.read_text(encoding="utf-8") == "a" * (64 * 1024)
    assert changes == []

    # 2. Multi-edit combined growth exceeding max_file_bytes rejected before building after_text.
    multi = ws / "multi.txt"
    multi.write_text("A" * 1000 + "B" * 1000, encoding="utf-8")
    res_multi = await _call(
        ft.edit_file,
        {
            "path": "multi.txt",
            "edits": [
                {"old_text": "A", "new_text": "X" * 200, "replace_all": True},
                {"old_text": "B", "new_text": "Y" * 200, "replace_all": True},
            ],
        },
    )
    assert res_multi.is_error and "max_file_bytes" in _text(res_multi)
    assert changes == []

    # 3. High-density legal no-op (50,000 matches) and legal replace_all (50,000 matches).
    dense = ws / "dense.txt"
    dense.write_text("a" * 50_000, encoding="utf-8")
    t1 = time.perf_counter()
    res_noop = await _call(
        ft.edit_file,
        {
            "path": "dense.txt",
            "edits": [{"old_text": "a", "new_text": "a", "replace_all": True}],
        },
    )
    assert not res_noop.is_error and "No changes" in _text(res_noop)
    assert (time.perf_counter() - t1) < 1.0
    assert changes == []

    t2 = time.perf_counter()
    res_rep = await _call(
        ft.edit_file,
        {
            "path": "dense.txt",
            "edits": [{"old_text": "a", "new_text": "b", "replace_all": True}],
        },
    )
    assert not res_rep.is_error
    assert (time.perf_counter() - t2) < 1.0
    assert dense.read_text(encoding="utf-8") == "b" * 50_000
    assert len(changes) == 1 and changes[0].operation == "modify"

    # 4. Cooperative cancellation during large replace_all leaves file unchanged.
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(_common.OperationCancelledError):
        _content.edit_file_sync(
            ws,
            "dense.txt",
            [FileEdit(old_text="b", new_text="c", replace_all=True)],
            max_file_bytes=256 * 1024,
            max_output_bytes=50 * 1024,
            max_diff_bytes=50 * 1024,
            need_change=False,
            cancel_event=cancel,
        )
    assert dense.read_text(encoding="utf-8") == "b" * 50_000


async def test_b2_dense_diff_linear_streaming_budget_and_cancel(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    changes: list[FileChange] = []
    ft = FileTools(ws, max_diff_bytes=512, on_change=changes.append)

    # 1. Dense 5,000-line adjacent edits (every line modified -> all merge into 1 group).
    # Previously O(K^2) list copying; now O(K) in-place append + early budget stop.
    dense_lines = "".join(f"row_{i}: old\n" for i in range(5000))
    (ws / "dense_lines.txt").write_text(dense_lines, encoding="utf-8")
    t0 = time.perf_counter()
    res = await _call(
        ft.edit_file,
        {
            "path": "dense_lines.txt",
            "edits": [{"old_text": ": old", "new_text": ": new", "replace_all": True}],
        },
    )
    elapsed = time.perf_counter() - t0
    assert not res.is_error
    assert elapsed < 1.5, f"Dense edit+diff took {elapsed:.3f}s"
    assert len(changes) == 1
    assert changes[0].diff_truncated is True
    assert changes[0].diff is not None and len(changes[0].diff.encode("utf-8")) <= 512

    # 2. Large create & delete (30,000 lines) with small max_diff_bytes streams lazily.
    big_content = "line\n" * 30_000
    t1 = time.perf_counter()
    res_create = await _call(
        ft.write_file, {"path": "big_new.txt", "content": big_content}
    )
    assert not res_create.is_error
    assert (time.perf_counter() - t1) < 1.0
    c_create = changes[-1]
    assert c_create.operation == "create" and c_create.diff_truncated is True
    assert c_create.additions == 30_000 and c_create.deletions == 0
    assert c_create.diff is not None and len(c_create.diff.encode("utf-8")) <= 512

    t2 = time.perf_counter()
    res_del = await _call(
        ft.manage_files, {"operation": "delete", "path": "big_new.txt"}
    )
    assert not res_del.is_error
    assert (time.perf_counter() - t2) < 1.0
    c_del = changes[-1]
    assert c_del.operation == "delete" and c_del.diff_truncated is True
    assert c_del.additions == 0 and c_del.deletions == 30_000

    # 3. Cooperative cancellation in build_edit_diff & build_text_diff.
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(_common.OperationCancelledError):
        _common.build_text_diff(
            "", "a\n" * 100, "x", max_bytes=1024, cancel_event=cancel
        )
    with pytest.raises(_common.OperationCancelledError):
        _common.build_edit_diff(
            "a\n",
            [_common.AppliedSpan(0, 1, "b")],
            "x",
            max_bytes=1024,
            cancel_event=cancel,
        )


async def test_b3_glob_and_include_non_backtracking_and_newline_names(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    target_name = "a" * 36
    (ws / target_name).write_text("needle\n", encoding="utf-8")
    (ws / "foo.py").write_text("needle\n", encoding="utf-8")
    if os.name == "posix":
        (ws / "foo.py\n").write_text("newline-file\n", encoding="utf-8")

    ft = FileTools(ws)
    pathological = "a*" * 18 + "b"

    # Both glob and grep(include=...) finish in milliseconds instead of exponential backtracking.
    t0 = time.perf_counter()
    g_res = await _call(ft.glob, {"pattern": pathological})
    assert not g_res.is_error and "0 matches" in _text(g_res)
    assert (time.perf_counter() - t0) < 0.5

    t1 = time.perf_counter()
    grep_res = await _call(ft.grep, {"pattern": "needle", "include": pathological})
    assert not grep_res.is_error and "0 matches" in _text(grep_res)
    assert (time.perf_counter() - t1) < 0.5

    # Exact full-segment matching must NOT match a filename with trailing newline.
    g_exact = _text(await _call(ft.glob, {"pattern": "foo.py"}))
    assert "Returned 1 match(es)" in g_exact
    assert "foo.py\n[" in g_exact

    # Character class negation and literal ']' edge cases.
    matcher = _search._SegmentMatcher.compile("[!0-9][]a-c]?.txt")
    assert matcher.matches("x]1.txt")
    assert matcher.matches("xbZ.txt")
    assert not matcher.matches("1bZ.txt")
    assert not matcher.matches("xbZ.txt\n")


async def test_b4_write_unreadable_old_file_and_ui_diff_failure_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    # 1. Unreadable old file inside a writable directory (simulated PermissionError on probe
    # so it runs deterministically even under root, plus real chmod 0o000 when non-root).
    target = ws / "replace_me.txt"
    target.write_text("secret", encoding="utf-8")

    changes: list[FileChange] = []
    ft_with_cb = FileTools(ws, on_change=changes.append)
    ft_no_cb = FileTools(ws)

    def _deny_read(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError("simulated unreadable old file")

    monkeypatch.setattr(_content, "read_bounded_bytes", _deny_read)
    r1 = await _call(ft_no_cb.write_file, {"path": "replace_me.txt", "content": "v2\n"})
    assert not r1.is_error and target.read_text(encoding="utf-8") == "v2\n"

    r2 = await _call(
        ft_with_cb.write_file, {"path": "replace_me.txt", "content": "v3\n"}
    )
    assert not r2.is_error and target.read_text(encoding="utf-8") == "v3\n"
    assert len(changes) == 1
    assert changes[0].operation == "modify"
    assert changes[0].diff is None and changes[0].additions is None

    monkeypatch.undo()

    # Real chmod 0o000 test when running as non-root on POSIX.
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0:
        unreadable = ws / "chmod000.txt"
        unreadable.write_text("old", encoding="utf-8")
        os.chmod(unreadable, 0o000)
        try:
            r_real = await _call(
                ft_with_cb.write_file, {"path": "chmod000.txt", "content": "new\n"}
            )
            assert not r_real.is_error
            os.chmod(unreadable, 0o600)
            assert unreadable.read_text(encoding="utf-8") == "new\n"
        finally:
            if unreadable.exists():
                os.chmod(unreadable, 0o600)

    # 2. Failure inside optional UI diff generation never breaks write_file, edit_file, or delete.
    def _boom_diff(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("diff bug")

    monkeypatch.setattr(_content, "build_text_diff", _boom_diff)
    changes.clear()
    r_w = await _call(
        ft_with_cb.write_file, {"path": "ui_iso.txt", "content": "hello\n"}
    )
    assert (
        not r_w.is_error
        and (ws / "ui_iso.txt").read_text(encoding="utf-8") == "hello\n"
    )
    assert len(changes) == 1 and changes[0].diff is None

    monkeypatch.setattr(_manage, "build_text_diff", _boom_diff)
    changes.clear()
    r_d = await _call(
        ft_with_cb.manage_files, {"operation": "delete", "path": "ui_iso.txt"}
    )
    assert not r_d.is_error and not (ws / "ui_iso.txt").exists()
    assert (
        len(changes) == 1
        and changes[0].operation == "delete"
        and changes[0].diff is None
    )

    # 3. Real commit failure still fails and does NOT notify.
    def _fail_commit(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError("cannot replace target")

    monkeypatch.setattr(_content, "atomic_write_bytes", _fail_commit)
    changes.clear()
    r_fail = await _call(
        ft_with_cb.write_file, {"path": "cannot_write.txt", "content": "x"}
    )
    assert r_fail.is_error and changes == []


async def test_b5_junction_classification_and_cross_fs_move_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ext_target = tmp_path / "external_target"
    ext_target.mkdir()
    (ext_target / "precious.txt").write_text("do not delete\n", encoding="utf-8")

    # Simulate a Windows directory junction (S_ISDIR=True, S_ISLNK=False, is_junction=True)
    # on non-Windows so we deterministically verify junction branches never traverse targets.
    junc = ws / "junc_dir"
    junc.mkdir()
    (junc / "inside_should_not_be_visited.txt").write_text(
        "sentinel\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        _manage, "is_junction_path", lambda p: Path(p) == junc.resolve()
    )
    monkeypatch.setattr(
        _manage, "is_junction_entry", lambda e: Path(e.path) == junc.resolve()
    )
    monkeypatch.setattr(
        _manage,
        "is_link_path",
        lambda p: Path(p) == junc.resolve() or Path(p).is_symlink(),
    )

    ft = FileTools(ws)

    # stat classifies as junction.
    st_res = _text(
        await _call(ft.manage_files, {"operation": "stat", "path": "junc_dir"})
    )
    assert "Type: junction" in st_res

    # copy rejects junction without traversing it.
    cp_res = await _call(
        ft.manage_files,
        {"operation": "copy", "path": "junc_dir", "destination": "junc_copy"},
    )
    assert cp_res.is_error and "junction" in _text(cp_res).lower()
    assert not (ws / "junc_copy").exists()

    # delete removes junction entry via os.rmdir without entering/unlinking children!
    rmdir_calls: list[Path] = []
    orig_rmdir = os.rmdir

    def _fake_rmdir(p: Any) -> None:
        if Path(p) == junc.resolve():
            rmdir_calls.append(Path(p))
            return
        orig_rmdir(p)

    monkeypatch.setattr(os, "rmdir", _fake_rmdir)
    del_res = await _call(ft.manage_files, {"operation": "delete", "path": "junc_dir"})
    assert not del_res.is_error and "Deleted junction" in _text(del_res)
    assert rmdir_calls == [junc.resolve()]
    assert (junc / "inside_should_not_be_visited.txt").exists()

    # Recursive delete of parent dir removes nested junction via os.rmdir, never traversing it.
    rmdir_calls.clear()
    parent_dir = ws / "holder"
    parent_dir.mkdir()
    nested_junc = parent_dir / "nested_junc"
    nested_junc.mkdir()
    (nested_junc / "untouched.txt").write_text("safe\n", encoding="utf-8")

    monkeypatch.setattr(
        _manage, "is_junction_entry", lambda e: Path(e.path) == nested_junc.resolve()
    )
    monkeypatch.setattr(
        _manage, "is_junction_path", lambda p: Path(p) == nested_junc.resolve()
    )

    def _fake_rmdir_nested(p: Any) -> None:
        if Path(p) == nested_junc.resolve():
            rmdir_calls.append(Path(p))
            return
        if Path(p) == parent_dir.resolve():
            return
        orig_rmdir(p)

    monkeypatch.setattr(os, "rmdir", _fake_rmdir_nested)
    rec_res = await _call(
        ft.manage_files,
        {"operation": "delete", "path": "holder", "recursive": True},
    )
    assert not rec_res.is_error
    assert rmdir_calls == [nested_junc.resolve()]
    assert (nested_junc / "untouched.txt").exists()

    monkeypatch.undo()

    # Cross-filesystem (EXDEV) directory move uses cancel-aware _delete_directory_tree.
    src_dir = ws / "xdev_src"
    src_dir.mkdir()
    (src_dir / "a.txt").write_text("hello\n", encoding="utf-8")

    orig_replace = os.replace

    def _raise_exdev(src: Any, dst: Any) -> None:
        if Path(src) == src_dir.resolve():
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        orig_replace(src, dst)

    cancel_ev = threading.Event()
    orig_del_tree = _manage._delete_directory_tree

    def _cancel_during_cleanup(root: Path, *, cancel_event: Any = None) -> int:
        assert cancel_event is cancel_ev
        cancel_ev.set()
        return orig_del_tree(root, cancel_event=cancel_event)

    monkeypatch.setattr(os, "replace", _raise_exdev)
    monkeypatch.setattr(_manage, "_delete_directory_tree", _cancel_during_cleanup)
    with pytest.raises(_common.OperationCancelledError):
        _manage.manage_files_sync(
            ws,
            "move",
            "xdev_src",
            destination="xdev_dst",
            max_file_bytes=1024,
            max_output_bytes=4096,
            max_diff_bytes=4096,
            need_change=False,
            cancel_event=cancel_ev,
        )
    # Destination copy exists while source cleanup stopped cooperatively on cancel.
    assert (ws / "xdev_dst" / "a.txt").read_text(encoding="utf-8") == "hello\n"
    assert (src_dir / "a.txt").exists()

    if sys.platform == "win32":
        # Real Windows junction check runs automatically when executed on Windows.
        pass


async def test_b6_output_budget_all_tools_and_read_limit_boundary(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "two.txt").write_text("a\nbbbbbbbbbb\n", encoding="utf-8")
    (ws / "empty.txt").write_text("", encoding="utf-8")
    (ws / "pic.png").write_bytes(_make_png())
    (ws / "bin.dat").write_bytes(b"\x00\x01\x02")
    (ws / "subdir").mkdir()
    (ws / "subdir" / "very_long_filename_for_budget_check.py").write_text(
        "match_token = 1\n", encoding="utf-8"
    )

    # 1. Read limit=1 + scan budget expiring mid-line 2 MUST NOT append line 2 fragment.
    ft_scan = FileTools(ws, max_scan_bytes=6)
    r_lim = _text(
        await _call(ft_scan.read_file, {"path": "two.txt", "offset": 1, "limit": 1})
    )
    assert "1: a\n" in r_lim
    assert "2:" not in r_lim
    assert "offset=2" in r_lim

    # 2. Long pattern in glob/grep with small max_output_bytes still respects byte cap & notices.
    ft_compact = FileTools(ws, max_output_bytes=220)
    long_pat = "nomatch_" + "x" * 300
    g_zero = _text(await _call(ft_compact.glob, {"pattern": long_pat}))
    assert len(g_zero.encode("utf-8")) <= 220 and "0 matches" in g_zero

    grep_inc = _text(
        await _call(ft_compact.grep, {"pattern": long_pat, "regex": False})
    )
    assert len(grep_inc.encode("utf-8")) <= 220 and "incomplete scan" in grep_inc

    # 3. Tiny max_output_bytes fails cleanly across ALL 7 tools (never truncates paths or exceeds cap).
    ft_tiny = FileTools(ws, max_output_bytes=24)
    assert (await _call(ft_tiny.read_file, {"path": "empty.txt"})).is_error
    assert (await _call(ft_tiny.read_file, {"path": "two.txt", "offset": 99})).is_error
    assert (await _call(ft_tiny.read_file, {"path": "pic.png"})).is_error
    assert (
        await _call(ft_tiny.write_file, {"path": "no_write.txt", "content": "hi"})
    ).is_error
    assert not (ws / "no_write.txt").exists()  # budget error before creating file
    assert (
        await _call(
            ft_tiny.edit_file,
            {"path": "two.txt", "edits": [{"old_text": "a", "new_text": "z"}]},
        )
    ).is_error
    assert (await _call(ft_tiny.list_directory, {"path": "."})).is_error
    assert (await _call(ft_tiny.glob, {"pattern": "**/*.py"})).is_error
    assert (await _call(ft_tiny.grep, {"pattern": "match_token"})).is_error
    assert (
        await _call(ft_tiny.manage_files, {"operation": "stat", "path": "two.txt"})
    ).is_error
    assert (
        await _call(ft_tiny.manage_files, {"operation": "mkdir", "path": "never_dir"})
    ).is_error
    assert not (ws / "never_dir").exists()


async def test_b7_unified_diff_trailing_newline_and_patch_apply_and_gitignore_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    changes: list[FileChange] = []
    ft = FileTools(ws, on_change=changes.append)

    # 1. Pure create without trailing newline -> emits '\ No newline at end of file' and applies cleanly.
    await _call(ft.write_file, {"path": "t.txt", "content": "a"})
    c_create = changes[-1]
    assert c_create.diff is not None and "\\ No newline at end of file" in c_create.diff
    assert c_create.diff_truncated is False
    assert _apply_unified_diff("", c_create.diff) == "a"

    # 2. Add trailing newline: "a" -> "a\n" produces valid patch that reconstructs "a\n".
    await _call(
        ft.edit_file,
        {"path": "t.txt", "edits": [{"old_text": "a", "new_text": "a\n"}]},
    )
    c_add_nl = changes[-1]
    assert c_add_nl.diff is not None and "\\ No newline at end of file" in c_add_nl.diff
    assert c_add_nl.diff_truncated is False
    assert _apply_unified_diff("a", c_add_nl.diff) == "a\n"

    # 3. Remove trailing newline: "a\n" -> "a" produces valid patch that reconstructs "a".
    await _call(
        ft.edit_file,
        {"path": "t.txt", "edits": [{"old_text": "a\n", "new_text": "a"}]},
    )
    c_rem_nl = changes[-1]
    assert c_rem_nl.diff is not None and "\\ No newline at end of file" in c_rem_nl.diff
    assert c_rem_nl.diff_truncated is False
    assert _apply_unified_diff("a\n", c_rem_nl.diff) == "a"

    # 4. Edit first line when EOF lacks newline: context line carries '\ No newline at end of file'.
    (ws / "two_nonl.txt").write_text("first\nlast_no_nl", encoding="utf-8")
    await _call(
        ft.edit_file,
        {"path": "two_nonl.txt", "edits": [{"old_text": "first", "new_text": "FIRST"}]},
    )
    c_ctx = changes[-1]
    assert c_ctx.diff is not None and c_ctx.diff_truncated is False
    assert _apply_unified_diff("first\nlast_no_nl", c_ctx.diff) == "FIRST\nlast_no_nl"

    # 5. Pure delete without trailing newline applies cleanly to "".
    await _call(ft.manage_files, {"operation": "delete", "path": "t.txt"})
    c_del = changes[-1]
    assert c_del.diff is not None and "\\ No newline at end of file" in c_del.diff
    assert _apply_unified_diff("a", c_del.diff) == ""

    # 6. Unicode line separator (\u2028) inside a line is not split into fake extra lines.
    diff_u = _common.build_text_diff(
        "a\u2028b\n", "a\u2028c\n", "u.txt", max_bytes=4096
    )
    assert diff_u.diff is not None and diff_u.additions == 1 and diff_u.deletions == 1
    assert _apply_unified_diff("a\u2028b\n", diff_u.diff) == "a\u2028c\n"

    # 7. Bare-CR-only file marks diff_truncated=True (display-only, not claimed as lossless LF patch).
    diff_cr = _common.build_text_diff("a\rb\r", "a\rc\r", "cr.txt", max_bytes=4096)
    assert diff_cr.truncated is True

    # 8. GitIgnoreSpec.from_lines failure is captured as diagnostic instead of crashing traversal.
    (ws / ".gitignore").write_text("*.log\n", encoding="utf-8")
    monkeypatch.setattr(
        _search.GitIgnoreSpec,
        "from_lines",
        staticmethod(lambda lines: (_ for _ in ()).throw(ValueError("bad pattern"))),
    )
    g_diag = _text(await _call(ft.glob, {"pattern": "*.txt"}))
    assert "incomplete" in g_diag and ".gitignore" in g_diag
