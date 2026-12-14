"""Public built-in command execution and process management tests."""

import asyncio
import gc
import json
import os
import shutil
import signal
import stat
import sys
import time
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from autoagent.agent.builtins import CommandTools, _process
from autoagent.agent.builtins import commands as commands_mod
from autoagent.agent.builtins.commands import CommandTools as DirectCommandTools
from autoagent.agent.models import LLMToolCall, LLMToolResult, TextContent
from autoagent.agent.tools import FunctionTool, ToolSet

_IS_POSIX = os.name == "posix"
_IS_WINDOWS = os.name == "nt"
_HAS_BASH = _IS_POSIX and shutil.which("bash") is not None


async def invoke(tool: FunctionTool, **args: Any) -> LLMToolResult:
    return await tool.ainvoke(
        LLMToolCall(
            call_id="call-1",
            name=tool.definition.name,
            arguments=json.dumps(args),
        )
    )


def payload(result: LLMToolResult) -> dict[str, Any]:
    assert not result.is_error, result.content[0].text
    assert isinstance(result.content[0], TextContent)
    data = json.loads(result.content[0].text)
    assert isinstance(data, dict)
    return data


def error_text(result: LLMToolResult) -> str:
    assert result.is_error
    assert isinstance(result.content[0], TextContent)
    return result.content[0].text


def py_cmd(code: str) -> list[str]:
    return [sys.executable, "-X", "utf8", "-u", "-c", code]


def test_command_tools_exports_schema_and_validation(tmp_path: Path) -> None:
    assert CommandTools is DirectCommandTools
    api = CommandTools(tmp_path)
    expected = {
        "execute_command": {
            "command",
            "cwd",
            "timeout",
            "yield_seconds",
            "stdin",
            "keep_stdin_open",
        },
        "manage_process": {
            "operation",
            "process_id",
            "cursor",
            "wait_seconds",
            "text",
            "close_stdin",
        },
    }
    assert api.workspace == tmp_path.resolve()
    assert [d.name for d in ToolSet(api).definitions] == list(expected)
    for tool in api:
        assert tool is getattr(api, tool.definition.name)
        assert (
            set(tool.definition.parameters["properties"])
            == expected[tool.definition.name]
        )
        assert tool.definition.parameters["additionalProperties"] is False
    assert [d.name for d in ToolSet([api.execute_command]).definitions] == [
        "execute_command"
    ]
    assert "manage_process" in (api.execute_command.definition.description or "")

    with pytest.raises(FileNotFoundError):
        CommandTools(tmp_path / "missing")
    file_path = tmp_path / "file.txt"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        CommandTools(file_path)
    with pytest.raises(ValueError, match="Unsupported shell"):
        CommandTools(tmp_path, shell="zsh")
    with pytest.raises(ValueError, match="max_output_bytes"):
        CommandTools(tmp_path, max_output_bytes=3)
    with pytest.raises(ValueError, match="max_retained_bytes"):
        CommandTools(tmp_path, max_retained_bytes=2)
    with pytest.raises(ValueError, match="default_timeout"):
        CommandTools(tmp_path, default_timeout=-1)
    with pytest.raises(ValueError, match="default_timeout"):
        CommandTools(tmp_path, default_timeout=float("nan"))
    with pytest.raises(ValueError, match="env"):
        CommandTools(tmp_path, env={"BAD=KEY": "1"})


async def test_argv_literal_arguments_shell_and_missing_shell(tmp_path: Path) -> None:
    orig_cwd = os.getcwd()
    orig_env = dict(os.environ)

    async with CommandTools(tmp_path, env={"AA_CUSTOM": "from_override"}) as api:
        # List mode passes empty args, spaces, Unicode, and shell metacharacters literally.
        res = payload(
            await invoke(
                api.execute_command,
                command=[
                    sys.executable,
                    "-X",
                    "utf8",
                    "-c",
                    "import json, sys; print(json.dumps(sys.argv[1:], ensure_ascii=False))",
                    "",
                    "two words",
                    "你好🚀",
                    "$AA_CUSTOM|*.py",
                ],
            )
        )
        assert res["state"] == "exited" and res["exit_code"] == 0
        assert json.loads(res["output"]) == [
            "",
            "two words",
            "你好🚀",
            "$AA_CUSTOM|*.py",
        ]

        if _HAS_BASH:
            # Shell string supports pipes, redirections, env vars, and does not persist cd/export.
            sh = payload(
                await invoke(
                    api.execute_command,
                    command="printf '%s\\n' \"$AA_CUSTOM\" | tr a-z A-Z > out.txt && cat out.txt",
                )
            )
            assert sh["state"] == "exited" and sh["exit_code"] == 0
            assert sh["output"].strip() == "FROM_OVERRIDE"
            sub = tmp_path / "sub"
            sub.mkdir()
            await invoke(
                api.execute_command,
                command="cd sub && export AA_TEMP=1 && pwd",
            )
            check = payload(
                await invoke(
                    api.execute_command,
                    command='pwd; printf "val=%s" "${AA_TEMP:-}"',
                )
            )
            assert str(tmp_path.resolve()) in check["output"]
            assert "val=" in check["output"] and "val=1" not in check["output"]

        # Invalid commands return is_error=True via FunctionTool.
        assert (
            "empty"
            in error_text(await invoke(api.execute_command, command="   ")).lower()
        )
        assert (
            "empty" in error_text(await invoke(api.execute_command, command=[])).lower()
        )
        assert (
            "empty"
            in error_text(await invoke(api.execute_command, command=[""])).lower()
        )
        assert (
            "nul"
            in error_text(
                await invoke(api.execute_command, command=["echo", "a\x00b"])
            ).lower()
        )
        assert error_text(
            await invoke(api.execute_command, command=["definitely_missing_binary_xyz"])
        )

    # Missing configured shell fails string commands cleanly while list[str] still runs.
    missing_bash = str(tmp_path / "no-such-dir" / "bash")
    async with CommandTools(tmp_path, shell=missing_bash) as no_shell:
        assert (
            "unavailable"
            in (no_shell.execute_command.definition.description or "").lower()
        )
        assert error_text(await invoke(no_shell.execute_command, command="echo hi"))
        ok = payload(
            await invoke(no_shell.execute_command, command=py_cmd("print('direct')"))
        )
        assert ok["state"] == "exited" and ok["output"].strip() == "direct"

    assert os.getcwd() == orig_cwd
    assert dict(os.environ) == orig_env


async def test_cwd_external_relative_program_and_env_inheritance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    monkeypatch.setenv("AA_INHERITED", "parent_val")

    async with CommandTools(workspace, env={"AA_OVERRIDE": "child_val"}) as api:
        res = payload(
            await invoke(
                api.execute_command,
                command=py_cmd(
                    "import json, os; print(json.dumps({"
                    "'cwd': os.getcwd(), "
                    "'inherited': os.environ.get('AA_INHERITED'), "
                    "'override': os.environ.get('AA_OVERRIDE')"
                    "}))"
                ),
                cwd="../outside",
            )
        )
        info = json.loads(res["output"])
        assert Path(info["cwd"]).resolve() == outside.resolve()
        assert info["inherited"] == "parent_val"
        assert info["override"] == "child_val"
        assert "AA_OVERRIDE" not in os.environ

        # Invalid cwd fails cleanly.
        assert error_text(
            await invoke(api.execute_command, command=py_cmd("print(1)"), cwd="missing")
        )

        if _IS_POSIX:
            script = outside / "hello_prog"
            script.write_text(
                f"#!{sys.executable}\nprint('from_relative_prog')\n", encoding="utf-8"
            )
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
            rel = payload(
                await invoke(
                    api.execute_command,
                    command=["./hello_prog"],
                    cwd=str(outside),
                )
            )
            assert rel["state"] == "exited" and rel["exit_code"] == 0
            assert rel["output"].strip() == "from_relative_prog"


async def test_short_nonzero_yield_read_and_wait_do_not_restart(tmp_path: Path) -> None:
    marker = tmp_path / "runs.txt"
    async with CommandTools(tmp_path) as api:
        # Non-zero exit is a normal process result (is_error=False).
        nz = payload(
            await invoke(
                api.execute_command,
                command=py_cmd(
                    "import sys; print('err', file=sys.stderr); sys.exit(7)"
                ),
            )
        )
        assert nz["state"] == "exited" and nz["exit_code"] == 7
        assert "err" in nz["output"]

        # Long command: yield_seconds=0 returns running immediately; read wakes on output;
        # wait does not end early on output; process runs exactly once.
        gate = tmp_path / "gate"
        code = (
            "import pathlib, time\n"
            f"pathlib.Path({str(marker)!r}).open('a', encoding='utf-8').write('x')\n"
            "print('first', flush=True)\n"
            f"while not pathlib.Path({str(gate)!r}).exists():\n"
            "    time.sleep(0.02)\n"
            "print('second', flush=True)\n"
            "time.sleep(0.2)\n"
            "print('done', flush=True)\n"
        )
        started = payload(
            await invoke(api.execute_command, command=py_cmd(code), yield_seconds=0)
        )
        pid = started["process_id"]
        assert started["state"] == "running" and started["exit_code"] is None

        # read waits until 'first' arrives.
        r1 = payload(
            await invoke(
                api.manage_process,
                operation="read",
                process_id=pid,
                cursor=started["next_cursor"],
                wait_seconds=3,
            )
        )
        assert "first" in (started["output"] + r1["output"])
        assert r1["state"] == "running"

        # Release gate; wait(wait_seconds=0.05) waits full duration rather than ending on 'second'.
        gate.write_text("go", encoding="utf-8")
        t0 = time.monotonic()
        w1 = payload(
            await invoke(
                api.manage_process,
                operation="wait",
                process_id=pid,
                cursor=r1["next_cursor"],
                wait_seconds=0.05,
            )
        )
        assert time.monotonic() - t0 >= 0.04
        assert w1["state"] in {"running", "exited"}

        # Wait to completion.
        w2 = payload(
            await invoke(
                api.manage_process,
                operation="wait",
                process_id=pid,
                cursor=w1["next_cursor"],
                wait_seconds=5,
            )
        )
        assert w2["state"] == "exited" and w2["exit_code"] == 0
        combined = started["output"] + r1["output"] + w1["output"] + w2["output"]
        assert combined.replace("\r\n", "\n") == "first\nsecond\ndone\n"
        assert marker.read_text(encoding="utf-8") == "x"

        # Silent long command yields cleanly with empty output, and cursor=None waits for first output.
        silent_gate = tmp_path / "silent_gate"
        silent = payload(
            await invoke(
                api.execute_command,
                command=py_cmd(
                    "import pathlib, time\n"
                    f"while not pathlib.Path({str(silent_gate)!r}).exists():\n"
                    "    time.sleep(0.02)\n"
                    "print('arrived', flush=True)\n"
                ),
                yield_seconds=0.05,
            )
        )
        assert silent["state"] == "running" and silent["output"] == ""
        assert silent["next_cursor"] == 0

        async def release_later() -> None:
            await asyncio.sleep(0.05)
            silent_gate.write_text("ok", encoding="utf-8")

        releaser = asyncio.create_task(release_later())
        preview_wait = payload(
            await invoke(
                api.manage_process,
                operation="read",
                process_id=silent["process_id"],
                wait_seconds=3,
            )
        )
        await releaser
        assert "arrived" in preview_wait["output"]
        done_silent = payload(
            await invoke(
                api.manage_process,
                operation="wait",
                process_id=silent["process_id"],
                wait_seconds=3,
            )
        )
        assert done_silent["state"] == "exited" and done_silent["exit_code"] == 0


async def test_output_merging_utf8_eviction_cursors_and_pagination(
    tmp_path: Path,
) -> None:
    async with CommandTools(
        tmp_path, max_output_bytes=16, max_retained_bytes=64
    ) as api:
        # Merged stdout/stderr, no trailing newline, split UTF-8, invalid byte.
        code = (
            "import sys; "
            "sys.stdout.buffer.write(b'A' + '你好'.encode('utf-8')[:2]); sys.stdout.buffer.flush(); "
            "sys.stdout.buffer.write('你好'.encode('utf-8')[2:] + b'\\xff'); sys.stdout.buffer.flush(); "
            "sys.stderr.write('ERR'); sys.stderr.flush()"
        )
        res = payload(await invoke(api.execute_command, command=py_cmd(code)))
        assert res["state"] == "exited" and res["exit_code"] == 0
        # Read full merged output via pagination without losing bytes.
        pid = res["process_id"]
        parts = [res["output"]]
        cur = res["next_cursor"]
        assert len(res["output"].encode("utf-8")) <= 16
        while res["has_more"]:
            assert not res["truncated"]
            res = payload(
                await invoke(
                    api.manage_process, operation="read", process_id=pid, cursor=cur
                )
            )
            assert len(res["output"].encode("utf-8")) <= 16
            parts.append(res["output"])
            cur = res["next_cursor"]
        full = "".join(parts)
        assert full == "A你好\ufffdERR"

        # Non-consuming: two independent reads from cursor=0 see identical output.
        a = payload(
            await invoke(api.manage_process, operation="read", process_id=pid, cursor=0)
        )
        b = payload(
            await invoke(api.manage_process, operation="read", process_id=pid, cursor=0)
        )
        assert a["output"] == b["output"] and a["next_cursor"] == b["next_cursor"]

        # Mid-character cursor aligns forward past partial UTF-8 bytes and reports skip.
        # 'A' is byte 0; '你' is bytes 1..4; cursor=2 lands inside '你'.
        aligned = payload(
            await invoke(api.manage_process, operation="read", process_id=pid, cursor=2)
        )
        assert aligned["truncated"] is True
        assert aligned["skipped_alignment_bytes"] == 2
        assert aligned["output"].startswith("好")

        # cursor=None returns latest preview without consuming.
        preview = payload(
            await invoke(api.manage_process, operation="read", process_id=pid)
        )
        assert preview["output"].endswith("ERR")
        assert preview["has_more"] is False
        assert preview["next_cursor"] == cur

        # Future cursor fails cleanly without waiting.
        assert "past current output position" in error_text(
            await invoke(
                api.manage_process,
                operation="read",
                process_id=pid,
                cursor=cur + 1,
                wait_seconds=5,
            )
        )

        # Large continuous output exceeds pipe and max_retained_bytes: does not deadlock,
        # evicts oldest bytes cleanly, and execute_command initial read (cursor=0) marks truncation.
        flood = payload(
            await invoke(
                api.execute_command,
                command=py_cmd(
                    "import sys; "
                    "[sys.stdout.write(f'{i:04d}你\\n') for i in range(4000)]"
                ),
            )
        )
        assert flood["state"] == "exited" and flood["exit_code"] == 0
        assert flood["retained_start"] > 0
        assert flood["truncated"] is True
        assert flood["dropped_prefix_bytes"] == flood["retained_start"]
        assert flood["has_more"] is True
        # Drain remaining retained pages and confirm valid UTF-8 to the very end.
        tail_parts = [flood["output"]]
        next_cur = flood["next_cursor"]
        while True:
            page = payload(
                await invoke(
                    api.manage_process,
                    operation="read",
                    process_id=flood["process_id"],
                    cursor=next_cur,
                )
            )
            tail_parts.append(page["output"])
            next_cur = page["next_cursor"]
            if not page["has_more"]:
                break
        assert "3999你\n" in "".join(tail_parts).replace("\r\n", "\n")


async def test_stdin_initial_interactive_writes_close_and_backpressure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with CommandTools(tmp_path) as api:
        # Initial stdin closes by default (EOF).
        echo = payload(
            await invoke(
                api.execute_command,
                command=py_cmd("import sys; print('GOT:' + sys.stdin.read())"),
                stdin="hello 世界",
            )
        )
        assert echo["state"] == "exited" and echo["output"].strip() == "GOT:hello 世界"

        # Empty initial stdin is legal and delivers EOF.
        empty = payload(
            await invoke(
                api.execute_command,
                command=py_cmd("import sys; print(len(sys.stdin.read()))"),
                stdin="",
            )
        )
        assert empty["state"] == "exited" and empty["output"].strip() == "0"

        # keep_stdin_open=True allows serialized writes and explicit close_stdin.
        reader = payload(
            await invoke(
                api.execute_command,
                command=py_cmd(
                    "import sys\n"
                    "for line in sys.stdin:\n"
                    "    print('ECHO:' + line.strip(), flush=True)\n"
                    "print('EOF', flush=True)\n"
                ),
                stdin="first\n",
                keep_stdin_open=True,
                yield_seconds=0,
            )
        )
        pid = reader["process_id"]
        w1 = payload(
            await invoke(
                api.manage_process,
                operation="write",
                process_id=pid,
                text="second\n",
                cursor=reader["next_cursor"],
            )
        )
        w2 = payload(
            await invoke(
                api.manage_process,
                operation="write",
                process_id=pid,
                text=None,
                close_stdin=True,
                cursor=w1["next_cursor"],
            )
        )
        done = payload(
            await invoke(
                api.manage_process,
                operation="wait",
                process_id=pid,
                cursor=w2["next_cursor"],
                wait_seconds=5,
            )
        )
        assert done["state"] == "exited" and done["exit_code"] == 0
        all_out = reader["output"] + w1["output"] + w2["output"] + done["output"]
        assert all_out.replace("\r\n", "\n") == "ECHO:first\nECHO:second\nEOF\n"

        # Writing to closed stdin returns clear error.
        assert (
            "closed"
            in error_text(
                await invoke(
                    api.manage_process, operation="write", process_id=pid, text="late\n"
                )
            ).lower()
        )

        # Backpressure timeout when child never reads stdin.
        monkeypatch.setattr(commands_mod, "_WRITE_TIMEOUT_SECONDS", 0.15)
        blocked = payload(
            await invoke(
                api.execute_command,
                command=py_cmd("import time; time.sleep(10)"),
                keep_stdin_open=True,
                yield_seconds=0,
            )
        )
        bp_err = error_text(
            await invoke(
                api.manage_process,
                operation="write",
                process_id=blocked["process_id"],
                text="x" * (2 * 1024 * 1024),
            )
        )
        assert "timed out" in bp_err.lower() or "stdin" in bp_err.lower()

        # Cancellation of a blocked write propagates CancelledError without breaking cleanup.
        monkeypatch.setattr(commands_mod, "_WRITE_TIMEOUT_SECONDS", 5.0)
        blocked_write = asyncio.create_task(
            invoke(
                api.manage_process,
                operation="write",
                process_id=blocked["process_id"],
                text="y" * (2 * 1024 * 1024),
            )
        )
        await asyncio.sleep(0.05)
        blocked_write.cancel()
        with pytest.raises(asyncio.CancelledError):
            await blocked_write

        # Process is still alive and can be terminated cleanly.
        stopped = payload(
            await invoke(
                api.manage_process,
                operation="terminate",
                process_id=blocked["process_id"],
            )
        )
        assert stopped["state"] == "terminated"


async def test_hard_timeout_zero_override_and_terminate_preserves_exited(
    tmp_path: Path,
) -> None:
    async with CommandTools(tmp_path, default_timeout=0.3) as api:
        # Hard timeout cannot be extended by yield/wait polling.
        started = payload(
            await invoke(
                api.execute_command,
                command=py_cmd(
                    "import time; print('tick', flush=True); time.sleep(10)"
                ),
                yield_seconds=0.05,
            )
        )
        assert started["state"] == "running"
        pid = started["process_id"]
        finished = payload(
            await invoke(
                api.manage_process,
                operation="wait",
                process_id=pid,
                cursor=started["next_cursor"],
                wait_seconds=5,
            )
        )
        assert finished["state"] == "timed_out"

        # timeout=0 overrides default_timeout=0.3 (runs >0.4s without timing out).
        no_deadline = payload(
            await invoke(
                api.execute_command,
                command=py_cmd("import time; time.sleep(0.45); print('survived')"),
                timeout=0,
                yield_seconds=5,
            )
        )
        assert no_deadline["state"] == "exited" and no_deadline["exit_code"] == 0
        assert "survived" in no_deadline["output"]

        # terminate on an already-exited process keeps state='exited' and exit_code=0.
        queried = payload(
            await invoke(
                api.manage_process,
                operation="terminate",
                process_id=no_deadline["process_id"],
                cursor=0,
            )
        )
        assert queried["state"] == "exited" and queried["exit_code"] == 0
        assert "survived" in queried["output"]


async def test_cancellation_ownership_during_startup_yield_read_and_terminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with CommandTools(tmp_path, default_timeout=None) as api:
        # 1. Cancel during startup (before handle is delivered): spawned process is stopped.
        real_spawn = commands_mod.spawn_local_process
        spawn_started = asyncio.Event()
        allow_spawn = asyncio.Event()
        spawned_handles: list[_process.LocalProcess] = []

        async def gated_spawn(*args: Any, **kwargs: Any) -> _process.LocalProcess:
            spawn_started.set()
            await allow_spawn.wait()
            handle = await real_spawn(*args, **kwargs)
            spawned_handles.append(handle)
            return handle

        monkeypatch.setattr(commands_mod, "spawn_local_process", gated_spawn)
        task = asyncio.create_task(
            invoke(api.execute_command, command=py_cmd("import time; time.sleep(30)"))
        )
        await spawn_started.wait()
        task.cancel()
        allow_spawn.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(spawned_handles) == 1
        assert spawned_handles[0].state == "terminated"
        assert (
            payload(await invoke(api.manage_process, operation="list"))["processes"]
            == []
        )
        monkeypatch.setattr(commands_mod, "spawn_local_process", real_spawn)

        # 2. Cancel during yield_seconds (before handle is delivered): process is stopped.
        yield_task = asyncio.create_task(
            invoke(
                api.execute_command,
                command=py_cmd("import time; time.sleep(30)"),
                yield_seconds=10,
            )
        )
        while not api._records:
            await asyncio.sleep(0.01)
        record = next(iter(api._records.values()))
        while record.handle is None:
            await asyncio.sleep(0.01)
        handle = record.handle
        yield_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await yield_task
        assert handle.state == "terminated"
        assert (
            payload(await invoke(api.manage_process, operation="list"))["processes"]
            == []
        )

        # 3. Cancel read/wait AFTER handle is delivered: background process keeps running!
        delivered = payload(
            await invoke(
                api.execute_command,
                command=py_cmd("import time; time.sleep(30)"),
                yield_seconds=0,
            )
        )
        pid = delivered["process_id"]
        wait_task = asyncio.create_task(
            invoke(
                api.manage_process,
                operation="wait",
                process_id=pid,
                wait_seconds=10,
            )
        )
        await asyncio.sleep(0.05)
        wait_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wait_task
        still_running = payload(
            await invoke(api.manage_process, operation="read", process_id=pid)
        )
        assert still_running["state"] == "running"

        # 4. Cancel terminate: initiated cleanup still finishes stopping the process.
        term_task = asyncio.create_task(
            invoke(api.manage_process, operation="terminate", process_id=pid)
        )
        await asyncio.sleep(0)
        term_task.cancel()
        try:
            await term_task
        except asyncio.CancelledError:
            pass
        rec = api._records[pid]
        assert rec.handle is not None
        await asyncio.wait_for(rec.handle.wait(), 3)
        assert rec.handle.state == "terminated"


@pytest.mark.skipif(not _IS_POSIX, reason="POSIX process groups and signals")
async def test_posix_process_group_and_escaped_inherited_pipe_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Same-session grandchild holding stdout is cleaned up when direct child exits.
    pid_file = tmp_path / "grandchild.pid"
    code_same_pg = (
        "import pathlib, subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "stdout=sys.stdout, stderr=sys.stderr); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
        "print('parent_done', flush=True)"
    )
    async with CommandTools(tmp_path) as api:
        t0 = time.monotonic()
        res = payload(await invoke(api.execute_command, command=py_cmd(code_same_pg)))
        elapsed = time.monotonic() - t0
        assert res["state"] == "exited" and res["exit_code"] == 0
        assert "parent_done" in res["output"]
        assert elapsed < 3.0
        grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
        with pytest.raises(ProcessLookupError):
            os.kill(grandchild_pid, 0)

    # 2. Escaped-session grandchild holding inherited pipe does not hang cleanup.
    monkeypatch.setattr(_process, "_CLEANUP_TIMEOUT_SECONDS", 0.2)
    escaped_file = tmp_path / "escaped.pid"
    code_escaped = (
        "import pathlib, subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'], "
        "stdout=sys.stdout, stderr=sys.stderr, start_new_session=True); "
        f"pathlib.Path({str(escaped_file)!r}).write_text(str(p.pid)); "
        "print('escaped_parent_done', flush=True)"
    )
    escaped_pid: int | None = None
    try:
        async with CommandTools(tmp_path, default_timeout=None) as api:
            t0 = time.monotonic()
            res = payload(
                await invoke(api.execute_command, command=py_cmd(code_escaped))
            )
            elapsed = time.monotonic() - t0
            assert res["state"] == "exited" and res["exit_code"] == 0
            assert "escaped_parent_done" in res["output"]
            assert "error" in res
            assert elapsed < 2.0
            escaped_pid = int(escaped_file.read_text(encoding="utf-8"))
    finally:
        if escaped_pid is not None:
            try:
                os.kill(escaped_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


async def test_isolation_capacity_eviction_list_close_and_loop_affinity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Separate instances cannot access each other's handles.
    async with CommandTools(tmp_path) as first, CommandTools(tmp_path) as second:
        r1 = payload(
            await invoke(first.execute_command, command=py_cmd("print('one')"))
        )
        assert "Unknown process_id" in error_text(
            await invoke(
                second.manage_process,
                operation="read",
                process_id=r1["process_id"],
            )
        )

    # Capacity enforcement, concurrent starts, and evicting only finished records.
    async with CommandTools(
        tmp_path, max_running_processes=2, max_records=2, max_output_bytes=220
    ) as api:
        p1, p2, p3 = await asyncio.gather(
            invoke(
                api.execute_command,
                command=py_cmd("import time; time.sleep(10)"),
                yield_seconds=0,
            ),
            invoke(
                api.execute_command,
                command=py_cmd("import time; time.sleep(10)"),
                yield_seconds=0,
            ),
            invoke(
                api.execute_command,
                command=py_cmd("import time; time.sleep(10)"),
                yield_seconds=0,
            ),
        )
        succeeded = [r for r in (p1, p2, p3) if not r.is_error]
        failed = [r for r in (p1, p2, p3) if r.is_error]
        assert len(succeeded) == 2 and len(failed) == 1
        assert "limit reached" in error_text(failed[0]).lower()

        # list truncates cleanly when max_output_bytes is tight.
        listed = payload(await invoke(api.manage_process, operation="list"))
        assert len(listed["processes"]) >= 1
        assert listed["truncated"] is True

        # Terminate one running process -> now a new process evicts the finished record,
        # while the still-running process stays untouched.
        first_id = payload(succeeded[0])["process_id"]
        second_id = payload(succeeded[1])["process_id"]
        await invoke(api.manage_process, operation="terminate", process_id=first_id)
        third = payload(
            await invoke(api.execute_command, command=py_cmd("print('third')"))
        )
        assert third["state"] == "exited"
        assert "Unknown process_id" in error_text(
            await invoke(api.manage_process, operation="read", process_id=first_id)
        )
        still = payload(
            await invoke(api.manage_process, operation="read", process_id=second_id)
        )
        assert still["state"] == "running"

    # Closed instance rejects new commands and management; aclose is idempotent.
    assert (
        "closed"
        in error_text(
            await invoke(api.execute_command, command=py_cmd("print(1)"))
        ).lower()
    )
    assert (
        "closed"
        in error_text(await invoke(api.manage_process, operation="list")).lower()
    )
    await api.aclose()

    # Race between aclose() and in-flight startup cleans up spawned process.
    real_spawn = commands_mod.spawn_local_process
    entered = asyncio.Event()
    proceed = asyncio.Event()
    created: list[_process.LocalProcess] = []

    async def slow_spawn(*args: Any, **kwargs: Any) -> _process.LocalProcess:
        entered.set()
        await proceed.wait()
        handle = await real_spawn(*args, **kwargs)
        created.append(handle)
        return handle

    monkeypatch.setattr(commands_mod, "spawn_local_process", slow_spawn)
    racer = CommandTools(tmp_path)
    start_task = asyncio.create_task(
        invoke(racer.execute_command, command=py_cmd("import time; time.sleep(30)"))
    )
    await entered.wait()
    close_task = asyncio.create_task(racer.aclose())
    await asyncio.sleep(0)
    proceed.set()
    start_result, _ = await asyncio.gather(start_task, close_task)
    assert start_result.is_error and "closed" in error_text(start_result).lower()
    assert len(created) == 1 and created[0].state == "terminated"
    monkeypatch.setattr(commands_mod, "spawn_local_process", real_spawn)


def test_unclosed_instance_rejects_different_event_loop(tmp_path: Path) -> None:
    api = CommandTools(tmp_path)
    asyncio.run(invoke(api.execute_command, command=py_cmd("print('loop1')")))
    # Running on a second event loop without closing fails with RuntimeError (wrapped by FunctionTool).
    res = asyncio.run(invoke(api.manage_process, operation="list"))
    assert res.is_error and "event loop" in error_text(res).lower()
    with pytest.raises(RuntimeError, match="event loop"):
        asyncio.run(api.aclose())


async def test_symlink_parent_traversal_in_explicit_path_and_path_env(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    sub = outside / "sub"
    workspace.mkdir()
    sub.mkdir(parents=True)
    link_dir = workspace / "link"
    try:
        link_dir.symlink_to(sub, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symbolic links unavailable: {exc}")

    if _IS_WINDOWS:
        # Win32 GetFullPathNameW collapses '..' lexically before symlink resolution,
        # unlike POSIX. Verify directory-symlink traversal and non-collapsed explicit/PATH lookup.
        (workspace / "run.cmd").write_text("@echo FROM_WORKSPACE\r\n", encoding="utf-8")
        (sub / "target.cmd").write_text("@echo FROM_TARGET\r\n", encoding="utf-8")
        async with CommandTools(workspace) as api:
            via_link = payload(
                await invoke(api.execute_command, command=[".\\link\\target"])
            )
            assert via_link["state"] == "exited" and via_link["exit_code"] == 0
            assert via_link["output"].strip() == "FROM_TARGET"
            win_dotdot = payload(
                await invoke(api.execute_command, command=[".\\link\\..\\run"])
            )
            assert win_dotdot["state"] == "exited" and win_dotdot["exit_code"] == 0
            assert win_dotdot["output"].strip() == "FROM_WORKSPACE"
        env_path = f"link{os.pathsep}{os.environ.get('PATH', '')}"
        async with CommandTools(workspace, env={"PATH": env_path}) as api:
            via_path = payload(await invoke(api.execute_command, command=["target"]))
            assert via_path["state"] == "exited" and via_path["exit_code"] == 0
            assert via_path["output"].strip() == "FROM_TARGET"
        return

    for directory, label in ((workspace, "WRONG"), (outside, "EXPECTED")):
        script = directory / "run"
        script.write_text(f"#!{sys.executable}\nprint({label!r})\n", encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)

    async with CommandTools(workspace) as api:
        direct = payload(await invoke(api.execute_command, command=["./link/../run"]))
        assert direct["state"] == "exited" and direct["exit_code"] == 0
        assert direct["output"].strip() == "EXPECTED"

    # Relative PATH entry containing symlink + '..' must also follow OS resolution.
    env_path = f"link/..{os.pathsep}{os.environ.get('PATH', '')}"
    async with CommandTools(workspace, env={"PATH": env_path}) as api:
        via_path = payload(await invoke(api.execute_command, command=["run"]))
        assert via_path["state"] == "exited" and via_path["exit_code"] == 0
        assert via_path["output"].strip() == "EXPECTED"

    # Preserving the final symlink path keeps venv-style interpreter identity intact.
    alias = workspace / "py_alias"
    alias.symlink_to(Path(sys.executable))
    async with CommandTools(workspace) as api:
        argv0 = payload(
            await invoke(
                api.execute_command,
                command=[
                    str(alias),
                    "-c",
                    "import sys; print(sys.executable)",
                ],
            )
        )
        assert argv0["state"] == "exited" and argv0["exit_code"] == 0
        assert Path(argv0["output"].strip()).name == "py_alias"


def test_windows_program_lookup_helpers(tmp_path: Path) -> None:
    # Unit coverage for Windows PATHEXT candidate ordering and PATH parsing.
    exts = commands_mod._windows_pathext({"pathext": ".CMD;.BAT"}, pathsep=";")
    assert exts == [".CMD", ".BAT"]
    assert commands_mod._windows_candidate_names("tool", exts, explicit_path=False) == [
        "tool.CMD",
        "tool.BAT",
    ]
    assert commands_mod._windows_candidate_names(
        "tool.cmd", exts, explicit_path=False
    ) == ["tool.cmd", "tool.cmd.CMD", "tool.cmd.BAT"]
    assert commands_mod._windows_candidate_names(
        "python.exe", exts, explicit_path=True
    ) == ["python.exe.CMD", "python.exe.BAT", "python.exe"]
    assert commands_mod._windows_candidate_names(
        "pwsh.exe", exts, explicit_path=False
    ) == ["pwsh.exe.CMD", "pwsh.exe.BAT", "pwsh.exe"]

    cwd = tmp_path / "ws"
    dirs = commands_mod._search_path_dirs(
        '"link/..";;bin', cwd, windows=True, pathsep=";"
    )
    assert dirs == [cwd / "link/..", cwd, cwd / "bin"]
    assert commands_mod._search_path_dirs("", cwd, windows=True, pathsep=";") == []


@pytest.mark.skipif(not _IS_WINDOWS, reason="Windows real execution and PowerShell")
async def test_windows_effective_cwd_pathext_env_powershell_and_taskkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_dir = tmp_path / "host cwd"
    child_dir = tmp_path / "child cwd 你好"
    host_dir.mkdir()
    child_dir.mkdir()

    (host_dir / "tool.cmd").write_text("@echo FROM_HOST\r\n", encoding="utf-8")
    (child_dir / "tool.cmd").write_text("@echo FROM_CHILD_CMD\r\n", encoding="utf-8")
    (child_dir / "tool.bat").write_text("@echo FROM_CHILD_BAT\r\n", encoding="utf-8")
    (child_dir / "onlycmd.cmd").write_text("@echo ONLY_CMD\r\n", encoding="utf-8")

    monkeypatch.chdir(host_dir)

    # Effective child cwd + PATHEXT override (.BAT before .CMD) beats host cwd and parent PATHEXT.
    async with CommandTools(
        tmp_path,
        env={"PATHEXT": ".BAT;.CMD", "aa_case_var": "from_override"},
    ) as api:
        res_bat = payload(
            await invoke(api.execute_command, command=["tool"], cwd=str(child_dir))
        )
        assert res_bat["state"] == "exited" and res_bat["exit_code"] == 0
        assert res_bat["output"].strip() == "FROM_CHILD_BAT"

        # Explicit path inside directory with spaces and Unicode works.
        res_explicit = payload(
            await invoke(
                api.execute_command,
                command=[".\\onlycmd"],
                cwd=str(child_dir),
            )
        )
        assert res_explicit["state"] == "exited" and res_explicit["exit_code"] == 0
        assert res_explicit["output"].strip() == "ONLY_CMD"

    # Reversed PATHEXT (.CMD before .BAT) selects tool.cmd in child_dir.
    async with CommandTools(tmp_path, env={"PATHEXT": ".CMD;.BAT"}) as api:
        res_cmd = payload(
            await invoke(api.execute_command, command=["tool"], cwd=str(child_dir))
        )
        assert res_cmd["state"] == "exited" and res_cmd["exit_code"] == 0
        assert res_cmd["output"].strip() == "FROM_CHILD_CMD"

    # Narrow PATHEXT (.BAT only) rejects bare lookup for onlycmd.cmd.
    async with CommandTools(tmp_path, env={"PATHEXT": ".BAT"}) as api:
        err = error_text(
            await invoke(api.execute_command, command=["onlycmd"], cwd=str(child_dir))
        )
        assert "not available" in err.lower()

    # Case-insensitive env override on Windows replaces existing mixed-case key cleanly.
    monkeypatch.setenv("AA_MIXED_CASE", "parent")
    async with CommandTools(tmp_path, env={"aa_mixed_case": "overridden"}) as api:
        env_check = payload(
            await invoke(
                api.execute_command,
                command=py_cmd("import os; print(os.environ['AA_MIXED_CASE'])"),
            )
        )
        assert env_check["output"].strip() == "overridden"

    # Verify available PowerShell interpreters (pwsh and/or Windows PowerShell 5.1).
    tested_shells = 0
    for shell_name in ("pwsh", "powershell"):
        async with CommandTools(tmp_path, shell=shell_name) as sh_api:
            desc = sh_api.execute_command.definition.description or ""
            if "unavailable" in desc.lower():
                continue
            tested_shells += 1
            if shell_name == "powershell":
                assert "&&" in desc
            ps_res = payload(
                await invoke(
                    sh_api.execute_command,
                    command="Write-Output '你好 PowerShell' | ForEach-Object { $_ }",
                )
            )
            assert ps_res["state"] == "exited" and ps_res["exit_code"] == 0
            assert "你好 PowerShell" in ps_res["output"]
    assert tested_shells >= 1

    # Verify Windows terminate/taskkill stops a parent + grandchild cleanly.
    grandchild_pid_file = tmp_path / "win_grandchild.pid"
    tree_code = (
        "import pathlib, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(grandchild_pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    async with CommandTools(tmp_path) as api:
        started = payload(
            await invoke(
                api.execute_command, command=py_cmd(tree_code), yield_seconds=0
            )
        )
        pid = started["process_id"]
        ready = payload(
            await invoke(
                api.manage_process,
                operation="read",
                process_id=pid,
                cursor=started["next_cursor"],
                wait_seconds=5,
            )
        )
        assert "ready" in (started["output"] + ready["output"])
        stopped = payload(
            await invoke(api.manage_process, operation="terminate", process_id=pid)
        )
        assert stopped["state"] == "terminated"
        assert grandchild_pid_file.exists()


async def test_initial_stdin_is_released_after_delivery(tmp_path: Path) -> None:
    size = 4 * 1024 * 1024
    async with CommandTools(tmp_path) as api:
        # 1. Completed record no longer retains the 4 MiB initial stdin payload.
        tracemalloc.start()
        try:
            res = payload(
                await invoke(
                    api.execute_command,
                    command=py_cmd("import sys; print(len(sys.stdin.read()))"),
                    stdin="s" * size,
                )
            )
            assert res["state"] == "exited" and res["output"].strip() == str(size)
            handle = api._records[res["process_id"]].handle
            assert handle is not None
            assert not hasattr(handle, "_stdin_data")
            assert handle._feed is None
            gc.collect()
            current_bytes, _ = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert current_bytes < size // 2
        for obj in gc.get_referents(handle.__dict__):
            if isinstance(obj, (bytes, bytearray, str)):
                assert len(obj) < 1024 * 1024

        # 2. Running process with keep_stdin_open=True also releases initial stdin once written.
        running = payload(
            await invoke(
                api.execute_command,
                command=py_cmd(
                    "import sys\n"
                    f"data = sys.stdin.read({size})\n"
                    "print(f'READ:{len(data)}', flush=True)\n"
                    "rest = sys.stdin.read()\n"
                    "print(f'REST:{rest}', flush=True)\n"
                ),
                stdin="k" * size,
                keep_stdin_open=True,
                yield_seconds=0,
            )
        )
        pid = running["process_id"]
        got = payload(
            await invoke(
                api.manage_process,
                operation="read",
                process_id=pid,
                cursor=running["next_cursor"],
                wait_seconds=5,
            )
        )
        assert f"READ:{size}" in (running["output"] + got["output"])
        run_handle = api._records[pid].handle
        assert run_handle is not None
        assert run_handle._feed is None
        for obj in gc.get_referents(run_handle.__dict__):
            if isinstance(obj, (bytes, bytearray, str)):
                assert len(obj) < 1024 * 1024
        # Subsequent write and close still work in order.
        await invoke(
            api.manage_process,
            operation="write",
            process_id=pid,
            text="tail",
            close_stdin=True,
        )
        done = payload(
            await invoke(
                api.manage_process,
                operation="wait",
                process_id=pid,
                cursor=got["next_cursor"],
                wait_seconds=5,
            )
        )
        assert done["state"] == "exited" and "REST:tail" in done["output"]
