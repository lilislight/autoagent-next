"""Local asynchronous subprocess pipes, bounded UTF-8 output buffer, and cleanup."""

import asyncio
import codecs
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Literal

ProcessState = Literal["running", "exited", "timed_out", "terminated"]

_READ_CHUNK_BYTES = 8192
_STOP_GRACE_SECONDS = 0.2
_CLEANUP_TIMEOUT_SECONDS = 2.0
_TASKKILL_TIMEOUT_SECONDS = 5.0
_STREAM_LIMIT_BYTES = 64 * 1024


async def settle[T](task: asyncio.Task[T]) -> T:
    """Finish an owned cleanup task even if the caller receives cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not task.cancelled():
            task.exception()
        raise asyncio.CancelledError
    return task.result()


class _ProcessProtocol(asyncio.subprocess.SubprocessStreamProtocol):
    """Stream protocol that signals direct-child exit without waiting on inherited pipes."""

    def __init__(self, *, limit: int, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(limit=limit, loop=loop)
        self.exited = asyncio.Event()

    def process_exited(self) -> None:
        super().process_exited()
        self.exited.set()


def _windows_process_options(argv: tuple[str, ...]) -> dict[str, Any]:
    if Path(argv[0]).name.lower() == "powershell.exe":
        # .NET Framework Console encodings require a console code page even when
        # standard streams are pipes. Give legacy PowerShell a hidden console.
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        return {
            "creationflags": subprocess.CREATE_NEW_CONSOLE,
            "startupinfo": startup,
        }
    return {"creationflags": subprocess.CREATE_NO_WINDOW}


class LocalProcess:
    """Managed local subprocess with merged pipe draining, bounded retention, and cleanup."""

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        transport: asyncio.SubprocessTransport,
        protocol: _ProcessProtocol,
        *,
        timeout: float | None,
        max_retained_bytes: int,
        stdin_data: bytes | None,
        keep_stdin_open: bool,
    ) -> None:
        self.process = process
        self._transport = transport
        self._protocol = protocol
        self._timeout = timeout
        self._max_retained_bytes = max_retained_bytes
        self._keep_stdin_open = keep_stdin_open

        self.started = time.monotonic()
        self.finished: float | None = None
        self.state: ProcessState = "running"
        self.reason: str | None = None
        self.error: str | None = None

        self._buffer = bytearray()
        self._start = 0
        self._end = 0
        self._changed = asyncio.Condition()
        self._input_lock = asyncio.Lock()
        self._stdin_closed = process.stdin is None
        self._stop_task: asyncio.Task[None] | None = None
        self._io_failed = asyncio.Event()

        assert process.stdout is not None
        self._reader = asyncio.create_task(self._collect(process.stdout))
        self._feed: asyncio.Task[None] | None = (
            asyncio.create_task(self._initial_input(stdin_data))
            if process.stdin is not None
            and (stdin_data is not None or not keep_stdin_open)
            else None
        )
        self._done = asyncio.create_task(self._monitor())

    @property
    def exit_code(self) -> int | None:
        """Native exit code once terminal, or None while still running."""
        if self.state == "running":
            return None
        return self.process.returncode

    @property
    def end_offset(self) -> int:
        """Current end byte offset in the normalized UTF-8 output stream."""
        return self._end

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    async def _collect(self, stream: asyncio.StreamReader) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while raw := await stream.read(_READ_CHUNK_BYTES):
                text = decoder.decode(raw)
                if text:
                    self._append(text.encode("utf-8"))
                    await self._notify()
            tail = decoder.decode(b"", final=True)
            if tail:
                self._append(tail.encode("utf-8"))
                await self._notify()
        except asyncio.CancelledError:
            tail = decoder.decode(b"", final=True)
            if tail:
                self._append(tail.encode("utf-8"))
            raise
        except Exception as exc:
            tail = decoder.decode(b"", final=True)
            if tail:
                self._append(tail.encode("utf-8"))
            self.error = self.error or str(exc) or type(exc).__name__
            if self.reason is None and not self._protocol.exited.is_set():
                self.reason = "io_error"
            self._io_failed.set()
            raise

    def _append(self, data: bytes) -> None:
        if not data:
            return
        self._buffer.extend(data)
        self._end += len(data)
        excess = len(self._buffer) - self._max_retained_bytes
        if excess > 0:
            discarded = excess
            buf_len = len(self._buffer)
            while discarded < buf_len and (self._buffer[discarded] & 0xC0) == 0x80:
                discarded += 1
            del self._buffer[:discarded]
            self._start += discarded

    def _boundary(self, position: int, *, forward: bool) -> int:
        index = position - self._start
        buf_len = len(self._buffer)
        while 0 <= index < buf_len and (self._buffer[index] & 0xC0) == 0x80:
            index += 1 if forward else -1
        return self._start + index

    async def _initial_input(self, data: bytes | None) -> None:
        try:
            payload = b"" if data is None else data
            data = None
            await self._write_locked(
                payload,
                close_stdin=not self._keep_stdin_open,
            )
            payload = b""
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._feed = None

    async def _write_locked(self, data: bytes, *, close_stdin: bool) -> None:
        async with self._input_lock:
            stream = self.process.stdin
            if (
                stream is None
                or self._stdin_closed
                or stream.is_closing()
                or self._protocol.exited.is_set()
                or self.state != "running"
            ):
                raise BrokenPipeError("Process stdin is closed.")
            if data:
                stream.write(data)
                await stream.drain()
            if close_stdin:
                self._stdin_closed = True
                stream.close()
                try:
                    await stream.wait_closed()
                except (BrokenPipeError, ConnectionResetError):
                    pass

    async def write(self, data: bytes, *, close_stdin: bool = False) -> None:
        """Write UTF-8 bytes to open stdin and/or close it, serialized with initial input."""
        feed = self._feed
        if feed is not None and asyncio.current_task() is not feed and not feed.done():
            await asyncio.shield(feed)
        await self._write_locked(data, close_stdin=close_stdin)

    def _close_stdin_nowait(self) -> None:
        stream = self.process.stdin
        self._stdin_closed = True
        if stream is not None and not stream.is_closing():
            stream.close()

    async def _stop(self) -> None:
        if os.name == "posix":
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
            except PermissionError:
                if self.process.returncode is None:
                    self.process.terminate()
                return

            deadline = time.monotonic() + _STOP_GRACE_SECONDS
            while True:
                if self._protocol.exited.is_set():
                    try:
                        os.killpg(self.process.pid, 0)
                    except (ProcessLookupError, PermissionError):
                        return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                step = min(remaining, 0.02)
                if not self._protocol.exited.is_set():
                    try:
                        await asyncio.wait_for(self._protocol.exited.wait(), step)
                    except TimeoutError:
                        pass
                else:
                    await asyncio.sleep(step)
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                if self.process.returncode is None:
                    self.process.kill()
        elif self.process.returncode is None:
            # Windows process-tree cleanup is best effort via built-in taskkill.
            killer: asyncio.subprocess.Process | None = None
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(self.process.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                code = await asyncio.wait_for(killer.wait(), _TASKKILL_TIMEOUT_SECONDS)
                if code and self.process.returncode is None:
                    self.process.kill()
            except (OSError, TimeoutError):
                if killer is not None and killer.returncode is None:
                    killer.kill()
                    await killer.wait()
                if self.process.returncode is None:
                    self.process.kill()

    async def _stop_once(self) -> None:
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop())
        await asyncio.shield(self._stop_task)

    async def _monitor(self) -> None:
        exited_waiter: asyncio.Task[bool] | None = None
        io_waiter: asyncio.Task[bool] | None = None
        try:
            async with asyncio.timeout(self._timeout):
                exited_waiter = asyncio.create_task(self._protocol.exited.wait())
                io_waiter = asyncio.create_task(self._io_failed.wait())
                await asyncio.wait(
                    (exited_waiter, io_waiter), return_when=asyncio.FIRST_COMPLETED
                )
        except TimeoutError:
            if self.reason is None and not self._protocol.exited.is_set():
                self.reason = "timeout"
        except Exception as exc:  # noqa: BLE001
            if self.reason is None:
                self.reason = "io_error"
            self.error = self.error or str(exc) or type(exc).__name__
        finally:
            waiters = tuple(w for w in (exited_waiter, io_waiter) if w is not None)
            for waiter in waiters:
                if not waiter.done():
                    waiter.cancel()
            if waiters:
                await asyncio.gather(*waiters, return_exceptions=True)
            bg_tasks = tuple(t for t in (self._reader, self._feed) if t is not None)
            try:
                await self._stop_once()
                async with asyncio.timeout(_CLEANUP_TIMEOUT_SECONDS):
                    await self._protocol.exited.wait()
                    await asyncio.gather(*bg_tasks)
            except TimeoutError:
                self.error = (
                    self.error
                    or "Process output or inherited pipe did not close during cleanup."
                )
            except Exception as exc:  # noqa: BLE001
                self.error = self.error or str(exc) or type(exc).__name__
            finally:
                for task in bg_tasks:
                    if not task.done():
                        task.cancel()
                results = await asyncio.gather(*bg_tasks, return_exceptions=True)
                for item in results:
                    if isinstance(item, Exception) and not isinstance(
                        item, (BrokenPipeError, ConnectionResetError)
                    ):
                        self.error = self.error or str(item) or type(item).__name__
                self._close_stdin_nowait()
                self._transport.close()
                if self.reason == "timeout":
                    self.state = "timed_out"
                elif self.reason == "terminated":
                    self.state = "terminated"
                else:
                    self.state = "exited"
                self.finished = time.monotonic()
                await self._notify()

    async def wait(self) -> None:
        """Wait for the process to reach a terminal state without cancelling its monitor."""
        await asyncio.shield(self._done)

    async def terminate(self) -> None:
        """Stop a running process cleanly; leave an already-finished process state unchanged."""
        if self._done.done():
            return
        if self.reason is None and not self._protocol.exited.is_set():
            self.reason = "terminated"
        # Schedule stop before awaiting so cancellation of the caller still completes cleanup.
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop())
        await asyncio.shield(self._stop_task)
        await self.wait()

    def validate_cursor(self, cursor: int | None) -> None:
        """Reject negative or future cursor positions before waiting or reading."""
        if cursor is None:
            return
        if cursor < 0:
            raise ValueError("Cursor must be a non-negative byte offset.")
        if cursor > self._end:
            raise ValueError(
                f"Cursor {cursor} is past current output position {self._end}. "
                "Pass the previous next_cursor; cursors are UTF-8 byte offsets."
            )

    async def read(
        self,
        cursor: int | None,
        *,
        max_bytes: int,
        wait_seconds: float,
    ) -> dict[str, Any]:
        """Non-consuming read from a UTF-8 byte cursor or latest tail preview."""
        self.validate_cursor(cursor)

        if wait_seconds > 0 and self.state == "running":
            deadline = time.monotonic() + wait_seconds
            async with self._changed:
                while self.state == "running":
                    has_data = (
                        self._end > self._start
                        if cursor is None
                        else cursor < self._end
                    )
                    if has_data:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(self._changed.wait(), remaining)
                    except TimeoutError:
                        break

        dropped = 0
        skipped_alignment = 0
        preview_omitted = 0

        if cursor is None:
            raw_start = max(self._start, self._end - max_bytes)
            aligned = self._boundary(raw_start, forward=True)
            end = self._end
            dropped = self._start
            preview_omitted = aligned - self._start
            truncated = aligned > 0
        else:
            dropped = max(0, self._start - cursor)
            clamped = max(cursor, self._start)
            aligned = self._boundary(clamped, forward=True)
            skipped_alignment = aligned - clamped
            end = self._boundary(min(self._end, aligned + max_bytes), forward=False)
            truncated = dropped > 0 or skipped_alignment > 0

        output = self._buffer[aligned - self._start : end - self._start].decode("utf-8")
        result: dict[str, Any] = {
            "state": self.state,
            "exit_code": self.exit_code,
            "output": output,
            "next_cursor": end,
            "retained_start": self._start,
            "has_more": end < self._end,
            "truncated": truncated,
            "wall_time_seconds": round(
                max(0.0, (self.finished or time.monotonic()) - self.started), 3
            ),
        }
        if dropped:
            result["dropped_prefix_bytes"] = dropped
        if skipped_alignment:
            result["skipped_alignment_bytes"] = skipped_alignment
        if preview_omitted:
            result["preview_omitted_bytes"] = preview_omitted
        if self.reason is not None:
            result["reason"] = self.reason
        if self.error is not None:
            result["error"] = self.error
        return result


async def spawn_local_process(
    argv: tuple[str, ...],
    *,
    cwd: str,
    env: dict[str, str],
    timeout: float | None,
    max_retained_bytes: int,
    stdin_data: bytes | None,
    keep_stdin_open: bool,
) -> LocalProcess:
    """Spawn a local subprocess with merged stdout/stderr and platform process-group options."""
    loop = asyncio.get_running_loop()
    stdin_opt = (
        asyncio.subprocess.PIPE
        if keep_stdin_open or stdin_data is not None
        else asyncio.subprocess.DEVNULL
    )
    extra = _windows_process_options(argv) if os.name == "nt" else {}
    transport, protocol = await loop.subprocess_exec(
        lambda: _ProcessProtocol(limit=_STREAM_LIMIT_BYTES, loop=loop),
        *argv,
        stdin=stdin_opt,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=cwd,
        env=env,
        start_new_session=os.name == "posix",
        **extra,
    )
    assert isinstance(protocol, _ProcessProtocol)
    process = asyncio.subprocess.Process(transport, protocol, loop)
    return LocalProcess(
        process,
        transport,
        protocol,
        timeout=timeout,
        max_retained_bytes=max_retained_bytes,
        stdin_data=stdin_data,
        keep_stdin_open=keep_stdin_open,
    )
