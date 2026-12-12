"""Unit tests for list_directory, glob, grep, and manage_files."""

import json
import os
from pathlib import Path
from typing import Any

from autoagent.agent.builtins import FileTools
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


async def test_list_directory_glob_gitignore_symlinks_and_budgets(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".hidden").write_text("secret\n", encoding="utf-8")
    (ws / "root.py").write_text("print(1)\n", encoding="utf-8")
    (ws / "Root.PY").write_text("print(2)\n", encoding="utf-8")
    (ws / "a.log").write_text("log\n", encoding="utf-8")
    (ws / "keep.log").write_text("keep\n", encoding="utf-8")
    (ws / ".gitignore").write_text("*.log\n!keep.log\nignored_dir/\n", encoding="utf-8")

    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "src" / "pkg" / "mod.py").write_text("y = 2\n", encoding="utf-8")
    (ws / "src" / ".gitignore").write_text("*.tmp\n!special.log\n", encoding="utf-8")
    (ws / "src" / "scratch.tmp").write_text("tmp\n", encoding="utf-8")
    (ws / "src" / "special.log").write_text("special\n", encoding="utf-8")
    (ws / "src" / "drop.log").write_text("drop\n", encoding="utf-8")

    (ws / "ignored_dir").mkdir()
    (ws / "ignored_dir" / "inside.py").write_text("z = 3\n", encoding="utf-8")
    (ws / "ignored_dir" / "bad.log").write_text("bad\n", encoding="utf-8")

    (ws / ".venv" / "lib").mkdir(parents=True)
    (ws / ".venv" / "lib" / "dep.py").write_text("d = 1\n", encoding="utf-8")

    (ws / "empty_dir").mkdir()
    # Symlink loop must never cause infinite recursion.
    (ws / "src" / "loop").symlink_to(ws)
    (ws / "file_link.py").symlink_to(ws / "root.py")

    ft = FileTools(ws)

    # list_directory shows direct children including hidden, default ignored dirs, symlinks, sizes.
    ls_txt = _text(await _call(ft.list_directory, {"path": "."}))
    assert ".hidden" in ls_txt
    assert "dir  .venv/" in ls_txt
    assert "link file_link.py ->" in ls_txt
    assert "app.py" not in ls_txt  # non-recursive
    assert "empty" in _text(await _call(ft.list_directory, {"path": "empty_dir"}))

    # *.py matches only direct children; **/*.py matches root and deep levels; case-sensitive.
    g_top = _text(await _call(ft.glob, {"pattern": "*.py"}))
    assert "root.py" in g_top and "file_link.py" in g_top
    assert "Root.PY" not in g_top
    assert "src/app.py" not in g_top

    g_deep = _text(await _call(ft.glob, {"pattern": "**/*.py"}))
    assert "root.py" in g_deep and "src/app.py" in g_deep and "src/pkg/mod.py" in g_deep
    assert ".venv" not in g_deep
    assert "ignored_dir" not in g_deep
    # Returned path can be passed directly back to read_file.
    r_back = await _call(ft.read_file, {"path": "src/pkg/mod.py"})
    assert not r_back.is_error and "1: y = 2" in _text(r_back)

    # Zero-level ** segment: src/**/app.py matches src/app.py.
    g_zero = _text(await _call(ft.glob, {"pattern": "src/**/app.py"}))
    assert "src/app.py" in g_zero

    # Character class matching.
    g_cls = _text(await _call(ft.glob, {"pattern": "[a-z]*.log"}))
    assert "keep.log" in g_cls and "a.log" not in g_cls

    # Nested .gitignore negation & workspace inheritance.
    g_src_logs = _text(await _call(ft.glob, {"pattern": "*.log", "path": "src"}))
    assert "src/special.log" in g_src_logs and "src/drop.log" not in g_src_logs

    # Explicit ignored root (.venv or gitignored ignored_dir) is entered, while other rules still apply.
    g_venv = _text(await _call(ft.glob, {"pattern": "**/*.py", "path": ".venv"}))
    assert ".venv/lib/dep.py" in g_venv
    g_ign_dir = _text(await _call(ft.glob, {"pattern": "*", "path": "ignored_dir"}))
    assert (
        "ignored_dir/inside.py" in g_ign_dir and "ignored_dir/bad.log" not in g_ign_dir
    )

    # Empty ignore_directories disables default directory pruning, but .gitignore STILL applies!
    ft_no_ign = FileTools(ws, ignore_directories=())
    g_all_py = _text(await _call(ft_no_ign.glob, {"pattern": "**/*.py"}))
    assert ".venv/lib/dep.py" in g_all_py
    assert "ignored_dir/inside.py" not in g_all_py

    # Invalid glob patterns rejected.
    for bad_pat in ("/etc/*.conf", "../**/*.py", "a/../b", "src\\*.py"):
        assert (await _call(ft.glob, {"pattern": bad_pat})).is_error

    # Entry budget marks incomplete scan honestly.
    ft_tiny = FileTools(ws, max_entries=3)
    g_trunc = _text(await _call(ft_tiny.glob, {"pattern": "**/*.zzz"}))
    assert "incomplete scan" in g_trunc and "max_entries" in g_trunc


async def test_grep_regex_literal_context_include_timeout_and_diagnostics(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "src").mkdir()
    (ws / "src" / "main.py").write_text(
        "line1\nfoo bar foo\nline3\nfoo baz\nline5\nline6\n",
        encoding="utf-8",
    )
    (ws / "src" / "notes.md").write_text(
        "Hello A+B[0](x)\nHELLO unicode ß\n",
        encoding="utf-8",
    )
    (ws / "root.py").write_text("FOO in root\n", encoding="utf-8")
    (ws / "bin.dat").write_bytes(b"foo\x00binary")
    (ws / "link.py").symlink_to(ws / "root.py")
    (ws / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (ws / "ignored.py").write_text("foo ignored\n", encoding="utf-8")

    ft = FileTools(ws, regex_timeout_seconds=0.15)

    # Regex default + each line counted once + merged context without duplicate lines.
    g_ctx = _text(
        await _call(
            ft.grep,
            {"pattern": r"foo\s+\w+", "path": "src/main.py", "context": 1},
        )
    )
    assert "Matched 2 line(s)" in g_ctx
    assert (
        g_ctx.count("src/main.py:3-") == 1
    )  # shared context between line 2 and line 4
    assert "src/main.py:1- line1" in g_ctx
    assert "src/main.py:2: foo bar foo" in g_ctx
    assert "src/main.py:4: foo baz" in g_ctx
    assert "src/main.py:5- line5" in g_ctx

    # Literal search (regex=False) handles metacharacters literally + Unicode ignore_case.
    g_lit = _text(
        await _call(
            ft.grep,
            {"pattern": "a+b[0](x)", "regex": False, "ignore_case": True},
        )
    )
    assert "src/notes.md:1:" in g_lit
    g_uni = _text(
        await _call(
            ft.grep,
            {
                "pattern": "SS",
                "path": "src/notes.md",
                "regex": False,
                "ignore_case": True,
            },
        )
    )
    assert "src/notes.md:2:" in g_uni

    # Regex ignore_case + include modes (filename vs relative path).
    g_inc_name = _text(
        await _call(ft.grep, {"pattern": "foo", "include": "*.py", "ignore_case": True})
    )
    assert "src/main.py" in g_inc_name and "root.py" in g_inc_name
    assert "link.py" not in g_inc_name  # recursive symlink skipped
    assert "ignored.py" not in g_inc_name  # gitignored
    assert "notes.md" not in g_inc_name

    g_inc_path = _text(
        await _call(
            ft.grep,
            {"pattern": "foo", "include": "src/**/*.py", "ignore_case": True},
        )
    )
    assert "src/main.py" in g_inc_path and "root.py" not in g_inc_path

    # Explicit symlink as single-file grep target IS allowed.
    g_sym = await _call(ft.grep, {"pattern": "FOO", "path": "link.py"})
    assert not g_sym.is_error and "FOO in root" in _text(g_sym)

    # Skipped binary file reported in diagnostics; explicit binary single file fails.
    g_dir_all = _text(await _call(ft.grep, {"pattern": "no_such_token_xyz"}))
    assert "incomplete scan" in g_dir_all and "bin.dat" in g_dir_all
    assert (await _call(ft.grep, {"pattern": "foo", "path": "bin.dat"})).is_error

    # Invalid regex rejected cleanly.
    r_bad_rx = await _call(ft.grep, {"pattern": "[unclosed"})
    assert r_bad_rx.is_error and "Invalid regular expression" in _text(r_bad_rx)

    # Catastrophic backtracking stops via regex timeout instead of hanging!
    (ws / "evil.txt").write_text("a" * 45 + "!\n", encoding="utf-8")
    r_redos = await _call(ft.grep, {"pattern": r"(a|aa)+$", "path": "evil.txt"})
    assert r_redos.is_error and "timed out" in _text(r_redos).lower()

    # Overlong line exceeding grep line cap is diagnosed as incomplete (never claims full clean scan).
    (ws / "minified.js").write_text("z" * 70_000 + "needle\n", encoding="utf-8")
    r_overlong = _text(
        await _call(ft.grep, {"pattern": "needle", "path": "minified.js"})
    )
    assert "incomplete scan" in r_overlong


async def test_manage_files_all_operations_links_conflicts_and_workspace_protection(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ft = FileTools(
        ws, max_file_bytes=128
    )  # small edit cap; manage_files handles large files!

    # Invalid parameter combinations rejected.
    assert (await _call(ft.manage_files, {"operation": "copy", "path": "a"})).is_error
    assert (
        await _call(
            ft.manage_files, {"operation": "stat", "path": ".", "overwrite": True}
        )
    ).is_error
    assert (
        await _call(
            ft.manage_files,
            {"operation": "delete", "path": "a", "destination": "b"},
        )
    ).is_error
    assert (
        await _call(
            ft.manage_files,
            {"operation": "copy", "path": "a", "destination": "b", "recursive": True},
        )
    ).is_error

    # mkdir: creates parents, idempotent on existing dir, fails on existing file.
    r_mk = await _call(ft.manage_files, {"operation": "mkdir", "path": "dir1/sub"})
    assert not r_mk.is_error and (ws / "dir1" / "sub").is_dir()
    r_mk2 = await _call(ft.manage_files, {"operation": "mkdir", "path": "dir1/sub"})
    assert not r_mk2.is_error and "no changes" in _text(r_mk2)

    # stat on regular file, directory, symlink, and dangling symlink.
    src_file = ws / "dir1" / "large.bin"
    payload = os.urandom(256 * 1024)  # 256 KiB >> max_file_bytes=128
    src_file.write_bytes(payload)
    assert (
        await _call(ft.manage_files, {"operation": "mkdir", "path": "dir1/large.bin"})
    ).is_error

    st_txt = _text(
        await _call(ft.manage_files, {"operation": "stat", "path": "dir1/large.bin"})
    )
    assert "Type: file" in st_txt and f"Size: {len(payload)} bytes" in st_txt

    sym = ws / "sym_large"
    sym.symlink_to(src_file)
    st_sym = _text(
        await _call(ft.manage_files, {"operation": "stat", "path": "sym_large"})
    )
    assert "Type: symlink" in st_sym and "Link target:" in st_sym

    # copy: large binary file streamed without hitting max_file_bytes; full destination semantics.
    r_cp = await _call(
        ft.manage_files,
        {
            "operation": "copy",
            "path": "dir1/large.bin",
            "destination": "copied/large.bin",
        },
    )
    assert not r_cp.is_error and (ws / "copied" / "large.bin").read_bytes() == payload

    # copy conflict without overwrite; existing directory destination rejected; overwrite=True replaces file.
    assert (
        await _call(
            ft.manage_files,
            {
                "operation": "copy",
                "path": "dir1/large.bin",
                "destination": "copied/large.bin",
            },
        )
    ).is_error
    assert (
        await _call(
            ft.manage_files,
            {
                "operation": "copy",
                "path": "dir1/large.bin",
                "destination": "copied",
                "overwrite": True,
            },
        )
    ).is_error
    r_cp_ow = await _call(
        ft.manage_files,
        {
            "operation": "copy",
            "path": "dir1/large.bin",
            "destination": "copied/large.bin",
            "overwrite": True,
        },
    )
    assert not r_cp_ow.is_error

    # copy directory preserves internal symlinks and rejects copy into self or existing dir.
    (ws / "tree" / "inner").mkdir(parents=True)
    (ws / "tree" / "inner" / "a.txt").write_text("hi\n", encoding="utf-8")
    (ws / "tree" / "inner_link").symlink_to("inner/a.txt")
    r_cp_dir = await _call(
        ft.manage_files,
        {"operation": "copy", "path": "tree", "destination": "tree_copy"},
    )
    assert not r_cp_dir.is_error
    assert (ws / "tree_copy" / "inner" / "a.txt").read_text(encoding="utf-8") == "hi\n"
    assert (ws / "tree_copy" / "inner_link").is_symlink()
    assert (
        await _call(
            ft.manage_files,
            {"operation": "copy", "path": "tree", "destination": "tree/inside"},
        )
    ).is_error

    # move: file, directory, symlink; rejects move into self or existing dir.
    r_mv = await _call(
        ft.manage_files,
        {
            "operation": "move",
            "path": "copied/large.bin",
            "destination": "copied/moved.bin",
        },
    )
    assert not r_mv.is_error
    assert not (ws / "copied" / "large.bin").exists()
    assert (ws / "copied" / "moved.bin").read_bytes() == payload

    # delete symlink removes ONLY the link, never its target!
    r_del_sym = await _call(
        ft.manage_files, {"operation": "delete", "path": "sym_large"}
    )
    assert not r_del_sym.is_error
    assert not sym.is_symlink() and src_file.exists()

    # delete non-empty dir requires recursive=True; recursive delete does not follow internal symlinks!
    outside_target = tmp_path / "keep_me.txt"
    outside_target.write_text("safe\n", encoding="utf-8")
    (ws / "tree_copy" / "ext_link").symlink_to(outside_target)
    r_del_fail = await _call(
        ft.manage_files, {"operation": "delete", "path": "tree_copy"}
    )
    assert r_del_fail.is_error and "recursive=True" in _text(r_del_fail)
    r_del_rec = await _call(
        ft.manage_files,
        {"operation": "delete", "path": "tree_copy", "recursive": True},
    )
    assert not r_del_rec.is_error and not (ws / "tree_copy").exists()
    assert outside_target.read_text(encoding="utf-8") == "safe\n"

    # Workspace root and ancestor protected against move and delete.
    assert (
        await _call(
            ft.manage_files, {"operation": "delete", "path": ".", "recursive": True}
        )
    ).is_error
    assert (
        await _call(
            ft.manage_files, {"operation": "delete", "path": "..", "recursive": True}
        )
    ).is_error
    assert (
        await _call(
            ft.manage_files,
            {
                "operation": "move",
                "path": ".",
                "destination": str(tmp_path / "renamed_ws"),
            },
        )
    ).is_error
