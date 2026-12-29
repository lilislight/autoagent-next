"""In-process Host runtime for hosting Workflows and concurrent Invocations."""

from __future__ import annotations

import asyncio
import inspect
import weakref
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from enum import Enum
from functools import partial
from time import time_ns
from types import TracebackType
from typing import Any, Self
from uuid import uuid4

from autoagent.core import (
    ContractError,
    Invocation,
    InvocationControlError,
    InvocationResult,
    InvocationStatus,
    SuspensionID,
    Workflow,
    WorkflowIR,
)

from .errors import (
    HostStateError,
    InvocationAlreadyExistsError,
    InvocationNotFoundError,
)
from .registry import WorkflowRegistry

_UNSET = object()


def _now_us() -> int:
    """Return current wall-clock timestamp in Unix epoch microseconds."""
    return time_ns() // 1_000


def _copy_bindings(bindings: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate top-level string keys and shallow-copy the bindings container."""
    if bindings is None:
        return {}
    if not isinstance(bindings, Mapping):
        raise ContractError("Invocation bindings must be a mapping.")
    copied: dict[str, Any] = {}
    for key, value in bindings.items():
        if type(key) is not str:
            raise ContractError("Workflow mapping keys must be strings.")
        copied[key] = value
    return copied


async def _wait_until_terminal(invocation: Invocation) -> None:
    """Wait for an already-cancelling foreground invocation to settle."""
    async with aclosing(invocation.watch()) as watcher:
        async for _ in watcher:
            pass


class _HostLifecycle(Enum):
    CREATED = "not started"
    RUNNING = "running"
    CLOSING = "closing"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class InvocationInfo:
    """Lightweight metadata summary for a hosted invocation."""

    invocation_id: str
    workflow_id: str
    workflow_version: str
    status: InvocationStatus
    has_active_drive: bool
    suspension_count: int
    created_at: int
    updated_at: int


@dataclass(slots=True)
class _InvocationEntry:
    invocation: Invocation
    workflow_id: str
    workflow_version: str
    created_at: int
    updated_at: int
    drive_task: asyncio.Task[InvocationResult] | None = None
    last_drive_error: BaseException | None = None
    last_drive_traceback: TracebackType | None = None

    def to_info(self) -> InvocationInfo:
        state = self.invocation.result.state
        return InvocationInfo(
            invocation_id=self.invocation.id,
            workflow_id=self.workflow_id,
            workflow_version=self.workflow_version,
            status=state.status,
            has_active_drive=self.drive_task is not None and not self.drive_task.done(),
            suspension_count=len(state.suspensions),
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class _HostWatch(AsyncIterator[InvocationResult]):
    """Host-managed wrapper around Core Invocation.watch()."""

    __slots__ = (
        "__weakref__",
        "_close_done",
        "_closed",
        "_core_iter",
        "_entry",
        "_host",
        "_next_task",
    )

    def __init__(self, host: Host, entry: _InvocationEntry) -> None:
        self._host = host
        self._entry: _InvocationEntry | None = entry
        self._core_iter: Any = None
        self._next_task: asyncio.Task[InvocationResult] | None = None
        self._close_done: asyncio.Future[None] | None = None
        self._closed = False

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> InvocationResult:
        loop = self._host._require_owning_loop("watch")
        if self._closed or self._host._is_closing_or_closed():
            await self.aclose()
            raise StopAsyncIteration

        if self._core_iter is None:
            assert self._entry is not None
            self._core_iter = self._entry.invocation.watch()

        next_task = asyncio.Task(
            self._core_iter.__anext__(),
            loop=loop,
            eager_start=True,
        )
        self._next_task = next_task
        try:
            result = await next_task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if self._closed and (current is None or current.cancelling() == 0):
                raise StopAsyncIteration from None
            await self.aclose()
            raise
        except BaseException:
            if self._next_task is next_task:
                self._next_task = None
            await self.aclose()
            raise
        finally:
            if self._next_task is next_task:
                self._next_task = None

        if self._closed:
            raise StopAsyncIteration
        return result

    async def aclose(self) -> None:
        """Close this watch subscription and release its Core observer."""
        if self._closed:
            if self._close_done is not None:
                await asyncio.shield(self._close_done)
            return
        self._closed = True
        self._host._watches.discard(self)
        self._entry = None
        next_task, self._next_task = self._next_task, None
        core_iter, self._core_iter = self._core_iter, None
        if next_task is None and core_iter is None:
            return

        loop = asyncio.get_running_loop()
        done = loop.create_future()
        self._close_done = done
        close_task = asyncio.Task(
            self._close_core(next_task, core_iter),
            loop=loop,
            eager_start=True,
        )
        external_cancel: asyncio.CancelledError | None = None
        try:
            while not close_task.done():
                try:
                    await asyncio.shield(close_task)
                except asyncio.CancelledError as exc:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling() > 0:
                        if external_cancel is None:
                            external_cancel = exc
                    else:
                        raise
            close_task.result()
        finally:
            self._close_done = None
            if not done.done():
                done.set_result(None)
        if external_cancel is not None:
            raise external_cancel

    @staticmethod
    async def _close_core(
        next_task: asyncio.Task[InvocationResult] | None,
        core_iter: Any,
    ) -> None:
        try:
            if next_task is not None:
                if not next_task.done():
                    next_task.cancel()
                try:
                    await next_task
                except (
                    asyncio.CancelledError,
                    StopAsyncIteration,
                    InvocationControlError,
                ):
                    pass
        finally:
            if core_iter is not None:
                await core_iter.aclose()


class Host:
    """In-process runtime container hosting Workflows and concurrent Invocations."""

    def __init__(
        self,
        workflows: Iterable[Workflow | WorkflowIR] = (),
        *,
        registry: WorkflowRegistry | None = None,
        bindings: Mapping[str, Any] | None = None,
    ) -> None:
        self._initial_workflows: tuple[Workflow | WorkflowIR, ...] = tuple(workflows)
        self._registry = WorkflowRegistry() if registry is None else registry
        self._default_bindings: dict[str, Any] = _copy_bindings(bindings)
        self._invocations: dict[str, _InvocationEntry] = {}
        self._watches: weakref.WeakSet[_HostWatch] = weakref.WeakSet()
        self._state = _HostLifecycle.CREATED
        self._started = False
        self._loop_ref: weakref.ReferenceType[asyncio.AbstractEventLoop] | None = None
        self._close_task: asyncio.Task[None] | None = None

    @property
    def registry(self) -> WorkflowRegistry:
        """The WorkflowRegistry backing this Host (direct synchronous access)."""
        return self._registry

    @property
    def started(self) -> bool:
        """True once start() has completed successfully."""
        return self._started

    @property
    def running(self) -> bool:
        """True while this Host is started and not closing or closed."""
        return self._state is _HostLifecycle.RUNNING

    @property
    def closed(self) -> bool:
        """True once close() has completed."""
        return self._state is _HostLifecycle.CLOSED

    async def start(self) -> None:
        """Bind to the current event loop and atomically register initial workflows."""
        if self._state is _HostLifecycle.RUNNING:
            raise HostStateError("Host has already been started.")
        if self._state is not _HostLifecycle.CREATED:
            raise HostStateError("Cannot start a closing or closed Host.")

        loop = asyncio.get_running_loop()
        if self._initial_workflows:
            self._registry._register_batch(self._initial_workflows)
        self._loop_ref = weakref.ref(loop)
        self._state = _HostLifecycle.RUNNING
        self._started = True
        self._initial_workflows = ()

    async def close(self) -> None:
        """Gracefully close the Host, cancelling active drives and ending watches."""
        loop = asyncio.get_running_loop()
        if self._loop_ref is not None and self._loop_ref() is not loop:
            raise HostStateError(
                "Cannot close: Host belongs to a different event loop."
            )

        if self._state is _HostLifecycle.CLOSED:
            return
        if self._state is _HostLifecycle.CREATED:
            self._release_resources()
            return
        if self._state is _HostLifecycle.CLOSING:
            if self._close_task is not None:
                await asyncio.shield(self._close_task)
            return

        self._state = _HostLifecycle.CLOSING
        close_task = asyncio.Task(
            self._perform_close(loop),
            loop=loop,
            name="autoagent-host:close",
            eager_start=True,
        )
        if close_task.done():
            close_task.result()
            return
        self._close_task = close_task
        await asyncio.shield(close_task)

    async def _perform_close(self, loop: asyncio.AbstractEventLoop) -> None:
        try:
            entries = tuple(self._invocations.values())
            pending: list[asyncio.Task[Any]] = []

            # Cancel queued background submits synchronously before any await so
            # they cannot begin executing after close() has started.
            for entry in entries:
                self._settle_done_drive(entry)
                drive_task = entry.drive_task
                if (
                    drive_task is not None
                    and inspect.getcoroutinestate(drive_task.get_coro())
                    == inspect.CORO_CREATED
                ):
                    drive_task.cancel()
                    pending.append(drive_task)

            for watch in tuple(self._watches):
                await watch.aclose()

            for entry in entries:
                self._settle_done_drive(entry)
                drive_task = entry.drive_task
                if drive_task is not None and drive_task not in pending:
                    pending.append(drive_task)

                status = entry.invocation.result.state.status
                if status in ("running", "pausing"):
                    cancel_task = asyncio.Task(
                        entry.invocation.cancel(),
                        loop=loop,
                        name=f"autoagent-host:close-cancel:{entry.invocation.id}",
                        eager_start=True,
                    )
                    if not cancel_task.done():
                        pending.append(cancel_task)
                        continue
                    exc = None if cancel_task.cancelled() else cancel_task.exception()
                    if exc is not None and not isinstance(exc, InvocationControlError):
                        raise exc
                    status = entry.invocation.result.state.status

                if status == "cancelling" and drive_task is None:
                    pending.append(
                        loop.create_task(
                            _wait_until_terminal(entry.invocation),
                            name=f"autoagent-host:close-wait:{entry.invocation.id}",
                        )
                    )

            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            self._release_resources()

    def _release_resources(self) -> None:
        for entry in self._invocations.values():
            entry.drive_task = None
            entry.last_drive_error = entry.last_drive_traceback = None
        self._invocations.clear()
        self._watches.clear()
        self._default_bindings.clear()
        self._initial_workflows = ()
        self._close_task = None
        self._state = _HostLifecycle.CLOSED

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def register(self, workflow: Workflow | WorkflowIR) -> WorkflowIR:
        """Register a Workflow or WorkflowIR into this Host's registry."""
        self._require_running("register")
        return self._registry.register(workflow)

    async def create_invocation(
        self,
        workflow_id: str,
        *,
        version: str | None = None,
        invocation_id: str | None = None,
        input: Any = _UNSET,
        context: Mapping[str, Any] | None = None,
        entry: str | None = None,
        bindings: Mapping[str, Any] | None = None,
    ) -> str:
        """Create and register a new Invocation, returning its invocation_id."""
        self._require_running("create_invocation")
        if isinstance(invocation_id, str) and invocation_id in self._invocations:
            raise InvocationAlreadyExistsError(invocation_id)

        ir, resolved_version = self._registry._resolve_ir(workflow_id, version)

        if self._default_bindings:
            merged_bindings: Mapping[str, Any] | None = (
                self._default_bindings
                if bindings is None
                else {**self._default_bindings, **_copy_bindings(bindings)}
            )
        else:
            merged_bindings = bindings

        resolved_id = invocation_id
        if resolved_id is None:
            resolved_id = uuid4().hex
            while resolved_id in self._invocations:
                resolved_id = uuid4().hex

        options: dict[str, Any] = {
            "invocation_id": resolved_id,
            "context": context,
            "entry": entry,
            "bindings": merged_bindings,
        }
        if input is not _UNSET:
            options["input"] = input

        invocation = Invocation(ir, **options)
        now = _now_us()
        self._invocations[invocation.id] = _InvocationEntry(
            invocation=invocation,
            workflow_id=ir.workflow_id,
            workflow_version=resolved_version,
            created_at=now,
            updated_at=now,
        )
        return invocation.id

    async def submit(self, invocation_id: str) -> None:
        """Schedule invocation.run() in the background, reusing an unfinished Task."""
        loop, entry = self._resolve_entry("submit", invocation_id, settle=True)
        if entry.drive_task is not None:
            return

        coro = entry.invocation.run()
        try:
            task = loop.create_task(
                coro,
                name=f"autoagent-host:drive:{entry.invocation.id}",
            )
        except BaseException:
            coro.close()
            raise

        entry.last_drive_error = entry.last_drive_traceback = None
        entry.drive_task = task
        entry.updated_at = _now_us()
        if task.done():
            self._on_drive_done(entry, task)
        else:
            task.add_done_callback(partial(self._on_drive_done, entry))

    async def wait(self, invocation_id: str) -> InvocationResult:
        """Wait for the current background Task, or propagate its error / read result."""
        _, entry = self._resolve_entry("wait", invocation_id, settle=True)
        task = entry.drive_task
        if task is None:
            if entry.last_drive_error is not None:
                raise entry.last_drive_error.with_traceback(entry.last_drive_traceback)
            return entry.invocation.result

        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
            self._settle_done_drive(entry)
            if isinstance(entry.last_drive_error, asyncio.CancelledError):
                raise entry.last_drive_error.with_traceback(
                    entry.last_drive_traceback
                ) from None
            raise
        except BaseException as exc:
            self._settle_done_drive(entry)
            if entry.last_drive_error is exc:
                raise exc.with_traceback(entry.last_drive_traceback)
            raise
        self._settle_done_drive(entry)
        return result

    async def run(self, invocation_id: str) -> InvocationResult:
        """Delegate invocation.run() directly to Core."""
        _, entry = self._resolve_entry("run", invocation_id)
        try:
            result = await entry.invocation.run()
        except asyncio.CancelledError:
            entry.updated_at = _now_us()
            raise
        entry.updated_at = _now_us()
        return result

    async def resume(
        self,
        invocation_id: str,
        responses: Mapping[SuspensionID, Any],
    ) -> InvocationResult:
        """Delegate atomic invocation.resume(responses) directly to Core."""
        _, entry = self._resolve_entry("resume", invocation_id)
        try:
            result = await entry.invocation.resume(responses)
        except asyncio.CancelledError:
            entry.updated_at = _now_us()
            raise
        entry.updated_at = _now_us()
        return result

    async def respond(
        self,
        invocation_id: str,
        responses: Mapping[SuspensionID, Any],
    ) -> None:
        """Delegate synchronous invocation.respond(responses) directly to Core."""
        _, entry = self._resolve_entry("respond", invocation_id)
        entry.invocation.respond(responses)
        entry.updated_at = _now_us()

    async def pause(self, invocation_id: str) -> InvocationResult:
        """Delegate invocation.pause() directly to Core."""
        _, entry = self._resolve_entry("pause", invocation_id)
        result = await entry.invocation.pause()
        entry.updated_at = _now_us()
        return result

    async def cancel(self, invocation_id: str) -> InvocationResult:
        """Delegate invocation.cancel() directly to Core."""
        _, entry = self._resolve_entry("cancel", invocation_id)
        result = await entry.invocation.cancel()
        entry.updated_at = _now_us()
        return result

    async def get_invocation(self, invocation_id: str) -> InvocationInfo:
        """Return lightweight metadata for one hosted invocation."""
        _, entry = self._resolve_entry("get_invocation", invocation_id, settle=True)
        return entry.to_info()

    async def list_invocations(
        self,
        *,
        workflow_id: str | None = None,
        status: InvocationStatus | None = None,
    ) -> list[InvocationInfo]:
        """Return lightweight summaries in creation order, optionally filtered."""
        self._require_running("list_invocations")
        items: list[InvocationInfo] = []
        for entry in self._invocations.values():
            if workflow_id is not None and entry.workflow_id != workflow_id:
                continue
            self._settle_done_drive(entry)
            info = entry.to_info()
            if status is not None and info.status != status:
                continue
            items.append(info)
        return items

    async def get_result(self, invocation_id: str) -> InvocationResult:
        """Return Core's native InvocationResult for one hosted invocation."""
        _, entry = self._resolve_entry("get_result", invocation_id)
        return entry.invocation.result

    def watch(self, invocation_id: str) -> AsyncIterator[InvocationResult]:
        """Return a Host-managed async iterator observing invocation updates."""
        _, entry = self._resolve_entry("watch", invocation_id)
        watcher = _HostWatch(self, entry)
        self._watches.add(watcher)
        return watcher

    def _settle_done_drive(self, entry: _InvocationEntry) -> None:
        task = entry.drive_task
        if task is not None and task.done():
            self._on_drive_done(entry, task)

    def _on_drive_done(
        self,
        entry: _InvocationEntry,
        task: asyncio.Task[InvocationResult],
    ) -> None:
        if task.cancelled():
            try:
                task.result()
            except asyncio.CancelledError as err:
                exc: BaseException | None = err
        else:
            exc = task.exception()
        if entry.drive_task is not task:
            return
        entry.drive_task = None
        if exc is not None:
            entry.last_drive_error = exc
            entry.last_drive_traceback = exc.__traceback__
        entry.updated_at = _now_us()

    def _is_closing_or_closed(self) -> bool:
        return self._state in (_HostLifecycle.CLOSING, _HostLifecycle.CLOSED)

    def _require_owning_loop(self, operation: str) -> asyncio.AbstractEventLoop:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise HostStateError(f"Cannot {operation}: no running event loop.") from exc
        if self._loop_ref is None or self._loop_ref() is not loop:
            raise HostStateError(
                f"Cannot {operation}: Host belongs to a different event loop."
            )
        return loop

    def _require_running(self, operation: str) -> asyncio.AbstractEventLoop:
        if self._state is not _HostLifecycle.RUNNING:
            raise HostStateError(f"Cannot {operation}: Host is {self._state.value}.")
        return self._require_owning_loop(operation)

    def _resolve_entry(
        self,
        operation: str,
        invocation_id: str,
        *,
        settle: bool = False,
    ) -> tuple[asyncio.AbstractEventLoop, _InvocationEntry]:
        loop = self._require_running(operation)
        entry = self._invocations.get(invocation_id)
        if entry is None:
            raise InvocationNotFoundError(invocation_id)
        if settle:
            self._settle_done_drive(entry)
        return loop, entry
