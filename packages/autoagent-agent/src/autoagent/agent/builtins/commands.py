"""Local command execution and process management tools bound to a workspace."""

import asyncio
import json
import math
import os
import shlex
import shutil
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Annotated, Any, Literal, Self
from uuid import uuid4

from pydantic import Field

from autoagent.agent.tools import FunctionTool

from ._process import LocalProcess, settle, spawn_local_process

__all__ = ["CommandTools"]

_SUPPORTED_SHELLS = frozenset({"bash", "pwsh", "powershell"})
_WINDOWS_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.WS;.MSC"
_WRITE_TIMEOUT_SECONDS = 5.0
_COMMAND_PREVIEW_CHARS = 512

ProcessOperation = Literal["read", "wait", "write", "terminate", "list"]


def _is_windows() -> bool:
    return os.name == "nt"


def _validate_positive_int(value: int, name: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}.")
    return value


def _validate_non_negative_finite(value: float, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{name} must be a finite non-negative number.")
    return float(value)


def _validate_utf8_text(value: str, label: str) -> bytes:
    if "\x00" in value:
        raise ValueError(f"{label} cannot contain NUL characters.")
    try:
        return value.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"{label} must contain valid UTF-8 text.") from exc


def _shell_dialect(shell: str) -> str:
    if not shell or "\x00" in shell:
        raise ValueError("shell must be a non-empty interpreter name or path.")
    name = Path(shell).name.lower()
    name = name.removesuffix(".exe")
    if name not in _SUPPORTED_SHELLS:
        raise ValueError(
            f"Unsupported shell {shell!r}; supported shells are bash, pwsh, and powershell."
        )
    return name


def _is_explicit_path(program: str) -> bool:
    return (
        "/" in program
        or (_is_windows() and "\\" in program)
        or Path(program).is_absolute()
        or bool(Path(program).anchor)
    )


def _env_get_ci(env: Mapping[str, str], name: str) -> str | None:
    target = name.upper()
    for key, value in env.items():
        if key.upper() == target:
            return value
    return None


def _windows_pathext(env: Mapping[str, str], *, pathsep: str = os.pathsep) -> list[str]:
    raw = _env_get_ci(env, "PATHEXT") or _WINDOWS_DEFAULT_PATHEXT
    return [ext.rstrip(".") for ext in raw.split(pathsep) if ext]


def _windows_candidate_names(
    name: str,
    exts: list[str],
    *,
    explicit_path: bool,
) -> list[str]:
    upper = name.upper()
    has_listed_ext = any(upper.endswith(ext.upper()) for ext in exts)
    candidates = [name + ext for ext in exts]
    if has_listed_ext:
        candidates.insert(0, name)
    elif (explicit_path and Path(name).suffix) or upper.endswith(".EXE"):
        # Allow explicit file extensions and .exe executables even if PATHEXT was narrowed.
        candidates.append(name)
    return candidates


def _search_path_dirs(
    path_env: str,
    cwd: Path,
    *,
    windows: bool | None = None,
    pathsep: str = os.pathsep,
) -> list[Path]:
    if not path_env:
        return []
    is_win = _is_windows() if windows is None else windows
    dirs: list[Path] = []
    for raw_entry in path_env.split(pathsep):
        entry = raw_entry.strip('"') if is_win else raw_entry
        if not entry:
            dirs.append(cwd)
        else:
            path = Path(entry)
            dirs.append(path if path.is_absolute() else cwd / path)
    return dirs


def _resolve_windows_program(program: str, cwd: Path, env: Mapping[str, str]) -> str:
    exts = _windows_pathext(env)
    if _is_explicit_path(program):
        raw = Path(program).expanduser()
        if raw.anchor and not raw.is_absolute():
            raise ValueError(
                "Ambiguous drive-relative program path; provide a complete path."
            )
        candidate = raw if raw.is_absolute() else cwd / raw
        search_dirs = [candidate.parent]
        names = _windows_candidate_names(candidate.name, exts, explicit_path=True)
    else:
        path_env = _env_get_ci(env, "PATH")
        if path_env is None:
            path_env = os.defpath
        search_dirs = _search_path_dirs(path_env, cwd, windows=True)
        if _env_get_ci(env, "NoDefaultCurrentDirectoryInExePath") is None:
            search_dirs.insert(0, cwd)
        names = _windows_candidate_names(program, exts, explicit_path=False)

    seen: set[str] = set()
    for directory in search_dirs:
        key = os.path.normcase(str(directory))
        if key in seen:
            continue
        seen.add(key)
        for filename in names:
            target = directory / filename
            if target.exists() and not target.is_dir() and os.access(target, os.X_OK):
                return str(target)
    raise FileNotFoundError(f"Executable is not available: {program}")


@dataclass
class _ProcessRecord:
    id: str
    command_preview: str
    command_truncated: bool
    cwd: str
    spawn: asyncio.Task[LocalProcess]
    handle: LocalProcess | None = None
    started: float = field(default_factory=time.monotonic)

    async def stop(self) -> None:
        if self.handle is None:
            try:
                self.handle = await asyncio.shield(self.spawn)
            except BaseException:  # noqa: BLE001
                return
        await self.handle.terminate()


class CommandTools:
    """Bind local command execution and process management to a workspace directory."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        shell: str | None = None,
        env: Mapping[str, str] | None = None,
        default_timeout: float | None = 120,
        max_output_bytes: int = 50 * 1024,
        max_retained_bytes: int = 1024 * 1024,
        max_running_processes: int = 8,
        max_records: int = 32,
    ) -> None:
        raw_workspace = str(workspace)
        if not raw_workspace or "\x00" in raw_workspace:
            raise ValueError("Give an existing workspace directory.")
        base = Path(workspace).expanduser()
        if base.anchor and not base.is_absolute():
            raise ValueError("Give a complete workspace directory path.")
        self._workspace = base.resolve(strict=True)
        if not self._workspace.is_dir():
            raise NotADirectoryError(f"Workspace is not a directory: {self._workspace}")

        self._shell_spec: str | None = None
        self._shell_dialect: str | None = None
        if shell is not None:
            self._shell_dialect = _shell_dialect(shell)
            self._shell_spec = shell

        self._env_overrides: dict[str, str] | None = None
        if env is not None:
            validated_env: dict[str, str] = {}
            for key, value in env.items():
                if (
                    not isinstance(key, str)
                    or not isinstance(value, str)
                    or not key
                    or "=" in key
                    or "\x00" in key
                    or "\x00" in value
                ):
                    raise ValueError(
                        "env keys and values must be valid strings without NUL or '=' in keys."
                    )
                validated_env[key] = value
            self._env_overrides = validated_env

        if default_timeout is None:
            self._default_timeout: float | None = None
        else:
            parsed_timeout = _validate_non_negative_finite(
                default_timeout, "default_timeout"
            )
            self._default_timeout = None if parsed_timeout == 0 else parsed_timeout

        self._max_output_bytes = _validate_positive_int(
            max_output_bytes, "max_output_bytes", minimum=4
        )
        self._max_retained_bytes = _validate_positive_int(
            max_retained_bytes, "max_retained_bytes", minimum=4
        )
        self._max_running_processes = _validate_positive_int(
            max_running_processes, "max_running_processes", minimum=1
        )
        self._max_records = _validate_positive_int(
            max_records, "max_records", minimum=1
        )

        self._records: dict[str, _ProcessRecord] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

        self.execute_command = FunctionTool(
            self._execute_command,
            name="execute_command",
            description=self._execute_description(),
        )
        self.manage_process = FunctionTool(
            self._manage_process,
            name="manage_process",
            description=(
                "Inspect, read output from, wait on, write stdin to, terminate, or list "
                "processes started by this CommandTools instance. "
                "Cursors are non-consuming UTF-8 byte offsets into the merged stdout/stderr stream: "
                "pass the previous next_cursor for incremental reading, or omit cursor for a latest preview. "
                "has_more indicates buffered unread output after next_cursor, not whether the process has finished. "
                "Never restart a running command to read its output; continue with the same process_id."
            ),
        )

    @property
    def workspace(self) -> Path:
        """The canonical directory used to resolve relative working directories."""
        return self._workspace

    def __iter__(self) -> Iterator[FunctionTool]:
        return iter((self.execute_command, self.manage_process))

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _check_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("CommandTools belongs to a single event loop.")

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if not self._env_overrides:
            return env
        if _is_windows():
            existing = {key.upper(): key for key in env}
            for key, value in self._env_overrides.items():
                prior = existing.pop(key.upper(), None)
                if prior is not None and prior != key:
                    del env[prior]
                env[key] = value
                existing[key.upper()] = key
        else:
            env.update(self._env_overrides)
        return env

    def _resolve_cwd(self, requested: str) -> Path:
        if not requested or "\x00" in requested:
            raise ValueError("cwd must be a non-empty directory path without NUL.")
        raw = Path(requested).expanduser()
        if raw.anchor and not raw.is_absolute():
            raise ValueError(
                "Ambiguous drive-relative or rooted cwd; provide a complete absolute path."
            )
        candidate = raw if raw.is_absolute() else self._workspace / raw
        resolved = candidate.resolve(strict=True)
        if not resolved.is_dir():
            raise NotADirectoryError(
                f"Working directory is not a directory: {resolved}"
            )
        return resolved

    def _resolve_program(self, program: str, cwd: Path, env: Mapping[str, str]) -> str:
        if not program or "\x00" in program:
            raise ValueError("Program must be a non-empty path or executable name.")
        if _is_windows():
            return _resolve_windows_program(program, cwd, env)
        if _is_explicit_path(program):
            raw = Path(program).expanduser()
            candidate = raw if raw.is_absolute() else cwd / raw
            if not candidate.exists():
                raise FileNotFoundError(f"Executable is not available: {program}")
            if not candidate.is_file() or not os.access(candidate, os.X_OK):
                raise PermissionError(f"Program is not executable: {program}")
            return str(candidate)

        path_env = env.get("PATH")
        if path_env is None:
            path_env = os.defpath
        search_dirs = _search_path_dirs(path_env, cwd, windows=False)
        if not search_dirs:
            raise FileNotFoundError(f"Executable is not available: {program}")
        search_path = os.pathsep.join(str(directory) for directory in search_dirs)
        found = shutil.which(program, path=search_path)
        if found is None:
            raise FileNotFoundError(f"Executable is not available: {program}")
        return found

    def _resolve_shell_executable(
        self, dialect: str, spec: str | None, cwd: Path, env: Mapping[str, str]
    ) -> str:
        if spec is not None and _is_explicit_path(spec):
            return self._resolve_program(spec, cwd, env)
        program = (
            f"{dialect}.exe"
            if _is_windows() and dialect in {"pwsh", "powershell"}
            else dialect
        )
        try:
            return self._resolve_program(program, cwd, env)
        except FileNotFoundError:
            if not _is_windows() or dialect != "powershell":
                raise
        # Windows PowerShell may be installed even when absent from PATH.
        for env_key in ("SYSTEMROOT", "WINDIR"):
            root = _env_get_ci(env, env_key)
            if root:
                candidate = (
                    Path(root)
                    / "System32"
                    / "WindowsPowerShell"
                    / "v1.0"
                    / "powershell.exe"
                )
                if candidate.is_absolute():
                    try:
                        return self._resolve_program(str(candidate), cwd, env)
                    except FileNotFoundError:
                        continue
        raise FileNotFoundError(
            "Windows PowerShell (powershell.exe) was not found in PATH or the Windows system directory."
        )

    def _select_shell(self, cwd: Path, env: Mapping[str, str]) -> tuple[str, str]:
        if self._shell_dialect is not None:
            exe = self._resolve_shell_executable(
                self._shell_dialect, self._shell_spec, cwd, env
            )
            return self._shell_dialect, exe
        if not _is_windows():
            return "bash", self._resolve_shell_executable("bash", None, cwd, env)
        for candidate in ("pwsh", "powershell"):
            try:
                return candidate, self._resolve_shell_executable(
                    candidate, None, cwd, env
                )
            except FileNotFoundError:
                continue
        raise FileNotFoundError(
            "No default Windows shell found; install PowerShell 7 (pwsh) or enable Windows PowerShell (powershell)."
        )

    def _shell_description(self) -> str:
        env = self._build_env()
        try:
            dialect, exe = self._select_shell(self._workspace, env)
        except (FileNotFoundError, PermissionError):
            if self._shell_spec is not None:
                return (
                    f"Configured shell {self._shell_spec!r} is currently unavailable; "
                    "string commands will fail until it is installed, while list[str] commands can still run directly."
                )
            if _is_windows():
                return (
                    "No default shell (pwsh or powershell) is currently available; "
                    "list[str] commands can still run installed programs directly."
                )
            return (
                "Default shell bash is currently unavailable; "
                "list[str] commands can still run installed programs directly."
            )
        labels = {
            "bash": "Bash",
            "pwsh": "PowerShell 7+",
            "powershell": "Windows PowerShell 5.1",
        }
        note = (
            " Windows PowerShell 5.1 does not support && or ||."
            if dialect == "powershell"
            else ""
        )
        return f"String commands run via {labels[dialect]} ({dialect}) at {exe} without startup profiles.{note}"

    def _execute_description(self) -> str:
        timeout_desc = (
            f"Default hard timeout is {self._default_timeout:g}s"
            if self._default_timeout is not None
            else "No default hard timeout"
        )
        return (
            "Run a local command in the workspace. Pass a string for shell execution or a list[str] "
            "[program, arg1, ...] for direct argv execution without a shell. "
            f"{self._shell_description()} "
            "Each command runs independently without preserving prior cd/export state. "
            f"{timeout_desc} (pass timeout=0 for no hard deadline). "
            "yield_seconds only bounds initial waiting; if state is 'running', continue with manage_process "
            "using the returned process_id and never restart the command just to read output."
        )

    def _build_argv(
        self, command: str | list[str], cwd: Path, env: Mapping[str, str]
    ) -> tuple[tuple[str, ...], str]:
        if isinstance(command, str):
            if not command.strip():
                raise ValueError("Command string must not be empty.")
            _validate_utf8_text(command, "Command")
            dialect, shell_exe = self._select_shell(cwd, env)
            if dialect == "bash":
                argv = (shell_exe, "--noprofile", "--norc", "-c", command)
            else:
                script = command
                if _is_windows():
                    # Keep UTF-8 pipes consistent on Windows, including legacy PowerShell.
                    # Wrapping in & { ... } keeps a leading param() valid.
                    script = (
                        "$OutputEncoding = [System.Text.UTF8Encoding]::new($false);\n"
                        "[Console]::InputEncoding = $OutputEncoding;\n"
                        "[Console]::OutputEncoding = $OutputEncoding;\n"
                        "& {\n" + command + "\n}"
                    )
                argv = (
                    shell_exe,
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    script,
                )
            return argv, command

        if not command:
            raise ValueError("Command argv list must not be empty.")
        if not command[0]:
            raise ValueError("Program name in command argv list must not be empty.")
        for item in command:
            _validate_utf8_text(item, "Command argument")
        executable = self._resolve_program(command[0], cwd, env)
        argv = (executable, *command[1:])
        return argv, shlex.join(command)

    @staticmethod
    def _is_active(record: _ProcessRecord) -> bool:
        if record.handle is not None:
            return record.handle.state == "running"
        return not record.spawn.done() or (
            not record.spawn.cancelled() and record.spawn.exception() is None
        )

    def _format_result(
        self, record: _ProcessRecord, read_result: dict[str, Any]
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "process_id": record.id,
            "cwd": record.cwd,
            **read_result,
        }
        hints: list[str] = []
        if read_result.get("dropped_prefix_bytes"):
            hints.append(
                f"Earlier output before byte {read_result['retained_start']} left the memory buffer and cannot be recovered."
            )
        if read_result.get("skipped_alignment_bytes"):
            hints.append(
                f"Aligned cursor forward by {read_result['skipped_alignment_bytes']} bytes to a UTF-8 character boundary."
            )
        if read_result.get("preview_omitted_bytes"):
            hints.append(
                f"Showing latest output preview; pass cursor={read_result['retained_start']} to read earlier retained output."
            )
        if hints:
            payload["note"] = " ".join(hints)
        return payload

    async def _execute_command(
        self,
        command: Annotated[
            str | list[str],
            Field(
                description=(
                    "Shell command string (executed via bound shell) or explicit argv list "
                    "[program, arg1, ...] executed directly without a shell."
                )
            ),
        ],
        cwd: Annotated[
            str,
            Field(
                min_length=1,
                description="Working directory relative to the workspace, or an absolute directory path.",
            ),
        ] = ".",
        timeout: Annotated[
            float | None,
            Field(
                ge=0,
                allow_inf_nan=False,
                description=(
                    "Hard runtime deadline in seconds from process start, independent of yield/read/wait. "
                    "Omit for instance default; pass 0 for no hard deadline."
                ),
            ),
        ] = None,
        yield_seconds: Annotated[
            float,
            Field(
                ge=0,
                allow_inf_nan=False,
                description=(
                    "Maximum seconds to wait before returning. 0 returns immediately. "
                    "Yield expiry does not stop the process; continue with manage_process."
                ),
            ),
        ] = 10,
        stdin: Annotated[
            str | None,
            Field(
                description=(
                    "Optional initial UTF-8 input written to stdin. "
                    "Closes stdin after writing unless keep_stdin_open=true."
                )
            ),
        ] = None,
        keep_stdin_open: Annotated[
            bool,
            Field(
                description="Keep stdin open for subsequent manage_process write calls."
            ),
        ] = False,
    ) -> dict[str, Any]:
        self._check_loop()
        if self._closed:
            raise RuntimeError("CommandTools is closed.")

        resolved_cwd = self._resolve_cwd(cwd)
        wait_yield = _validate_non_negative_finite(yield_seconds, "yield_seconds")
        if timeout is None:
            effective_timeout = self._default_timeout
        else:
            parsed_timeout = _validate_non_negative_finite(timeout, "timeout")
            effective_timeout = None if parsed_timeout == 0 else parsed_timeout

        stdin_bytes: bytes | None = None
        if stdin is not None:
            try:
                stdin_bytes = stdin.encode("utf-8")
            except UnicodeError as exc:
                raise ValueError("stdin must contain valid UTF-8 text.") from exc

        env = self._build_env()
        argv, display_cmd = self._build_argv(command, resolved_cwd, env)

        # Reserve capacity synchronously before awaiting subprocess creation.
        active = [r for r in self._records.values() if self._is_active(r)]
        if len(active) >= self._max_running_processes:
            handles = ", ".join(r.id for r in active[:8])
            raise RuntimeError(
                f"Command not started: running process limit reached ({len(active)}/{self._max_running_processes}). "
                f"Wait for or terminate existing processes: {handles}."
            )
        while len(self._records) >= self._max_records:
            finished = next(
                (r for r in self._records.values() if not self._is_active(r)), None
            )
            if finished is None:
                raise RuntimeError(
                    f"Command not started: process record limit reached ({len(self._records)}/{self._max_records}) "
                    "with all records active. Wait for or terminate existing processes."
                )
            del self._records[finished.id]

        process_id = "proc_" + uuid4().hex
        spawn_task = asyncio.create_task(
            spawn_local_process(
                argv,
                cwd=str(resolved_cwd),
                env=env,
                timeout=effective_timeout,
                max_retained_bytes=self._max_retained_bytes,
                stdin_data=stdin_bytes,
                keep_stdin_open=keep_stdin_open,
            )
        )
        record = _ProcessRecord(
            id=process_id,
            command_preview=display_cmd[:_COMMAND_PREVIEW_CHARS],
            command_truncated=len(display_cmd) > _COMMAND_PREVIEW_CHARS,
            cwd=str(resolved_cwd),
            spawn=spawn_task,
        )
        self._records[record.id] = record

        try:
            record.handle = await asyncio.shield(record.spawn)
        except asyncio.CancelledError:
            try:
                await settle(asyncio.create_task(record.stop()))
            finally:
                self._records.pop(record.id, None)
            raise
        except BaseException:
            self._records.pop(record.id, None)
            raise

        if self._closed:
            try:
                await settle(asyncio.create_task(record.stop()))
            finally:
                self._records.pop(record.id, None)
            raise RuntimeError("CommandTools closed during process startup.")

        try:
            if wait_yield > 0:
                try:
                    await asyncio.wait_for(record.handle.wait(), wait_yield)
                except TimeoutError:
                    pass
            if self._closed:
                raise RuntimeError("CommandTools closed while waiting for command.")
            read_result = await record.handle.read(
                0, max_bytes=self._max_output_bytes, wait_seconds=0
            )
            return self._format_result(record, read_result)
        except asyncio.CancelledError:
            try:
                await settle(asyncio.create_task(record.stop()))
            finally:
                self._records.pop(record.id, None)
            raise

    def _list_processes(self) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        used = 0
        truncated = False
        for record in self._records.values():
            handle = record.handle
            row: dict[str, Any] = {
                "process_id": record.id,
                "command": record.command_preview,
                "cwd": record.cwd,
                "state": "starting" if handle is None else handle.state,
                "exit_code": None if handle is None else handle.exit_code,
            }
            if record.command_truncated:
                row["command_truncated"] = True
            row_size = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
            if rows and used + row_size > self._max_output_bytes:
                truncated = True
                break
            rows.append(row)
            used += row_size
        return {"processes": rows, "truncated": truncated}

    async def _manage_process(
        self,
        operation: Annotated[
            ProcessOperation,
            Field(
                description=(
                    "Operation to perform: 'read', 'wait', 'write', 'terminate', or 'list'."
                )
            ),
        ],
        process_id: Annotated[
            str | None,
            Field(
                description="Process ID returned by execute_command. Required for all operations except 'list'."
            ),
        ] = None,
        cursor: Annotated[
            int | None,
            Field(
                ge=0,
                description=(
                    "Non-consuming UTF-8 byte offset into the output stream. "
                    "Pass previous next_cursor to continue reading; omit for a latest output preview."
                ),
            ),
        ] = None,
        wait_seconds: Annotated[
            float,
            Field(
                ge=0,
                allow_inf_nan=False,
                description=(
                    "Maximum seconds to wait for new output ('read') or completion ('wait'). "
                    "0 returns immediately."
                ),
            ),
        ] = 0,
        text: Annotated[
            str | None,
            Field(description="UTF-8 text to write to stdin when operation='write'."),
        ] = None,
        close_stdin: Annotated[
            bool,
            Field(description="Close stdin after writing when operation='write'."),
        ] = False,
    ) -> dict[str, Any]:
        self._check_loop()
        if self._closed:
            raise RuntimeError("CommandTools is closed.")

        if operation == "list":
            return self._list_processes()

        if not process_id:
            raise ValueError(f"process_id is required for operation {operation!r}.")
        record = self._records.get(process_id)
        if record is None:
            raise KeyError(
                f"Unknown process_id {process_id!r} in this CommandTools instance. "
                "Use manage_process with operation='list' to inspect available processes."
            )
        handle = record.handle
        if handle is None:
            raise RuntimeError(f"Process {process_id!r} has not finished starting.")

        if cursor is not None and (
            isinstance(cursor, bool) or not isinstance(cursor, int)
        ):
            raise ValueError("cursor must be a non-negative integer byte offset.")

        if operation == "read":
            wait_limit = _validate_non_negative_finite(wait_seconds, "wait_seconds")
            read_result = await handle.read(
                cursor, max_bytes=self._max_output_bytes, wait_seconds=wait_limit
            )
            return self._format_result(record, read_result)

        if operation == "wait":
            wait_limit = _validate_non_negative_finite(wait_seconds, "wait_seconds")
            handle.validate_cursor(cursor)
            if wait_limit > 0 and handle.state == "running":
                try:
                    await asyncio.wait_for(handle.wait(), wait_limit)
                except TimeoutError:
                    pass
            read_result = await handle.read(
                cursor, max_bytes=self._max_output_bytes, wait_seconds=0
            )
            return self._format_result(record, read_result)

        if operation == "write":
            handle.validate_cursor(cursor)
            try:
                data = b"" if text is None else text.encode("utf-8")
            except UnicodeError as exc:
                raise ValueError("text must contain valid UTF-8 characters.") from exc
            try:
                async with asyncio.timeout(_WRITE_TIMEOUT_SECONDS):
                    await handle.write(data, close_stdin=close_stdin)
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise RuntimeError(str(exc) or "Process stdin is closed.") from exc
            except TimeoutError as exc:
                raise TimeoutError(
                    "Timed out waiting for process to accept stdin input."
                ) from exc
            read_result = await handle.read(
                cursor, max_bytes=self._max_output_bytes, wait_seconds=0
            )
            return self._format_result(record, read_result)

        # operation == "terminate"
        handle.validate_cursor(cursor)
        await record.stop()
        read_result = await handle.read(
            cursor, max_bytes=self._max_output_bytes, wait_seconds=0
        )
        return self._format_result(record, read_result)

    async def _close_all(self) -> None:
        records = tuple(self._records.values())
        results = await asyncio.gather(
            *(record.stop() for record in records), return_exceptions=True
        )
        for record, result in zip(records, results, strict=True):
            if not isinstance(result, BaseException):
                self._records.pop(record.id, None)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def aclose(self) -> None:
        """Stop all processes owned by this instance and release retained records."""
        if self._closed and not self._records:
            return
        self._check_loop()
        self._closed = True
        if not self._records:
            return
        cleanup = asyncio.create_task(self._close_all())
        await settle(cleanup)
