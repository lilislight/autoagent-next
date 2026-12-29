"""In-process Host runtime for hosting Workflows and concurrent Invocations."""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
from functools import partial
from time import time_ns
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


class _HostLifecycle(Enum):
    CREATED = "created"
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
        "_closed_by_host",
        "_core_iter",
        "_done",
        "_entry",
        "_host",
        "_next_task",
    )

    def __init__(self, host: Host, entry: _InvocationEntry) -> None:
        self._host = host
        self._entry: _InvocationEntry | None = entry
        self._core_iter: AsyncIterator[InvocationResult] | None = None
        self._next_task: asyncio.Task[InvocationResult] | None = None
        self._done = False
        self._closed_by_host = False

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> InvocationResult:
        loop = self._host._require_owning_loop("watch")
        if self._done or self._closed_by_host or self._host._is_closing_or_closed():
            await self.aclose()
            raise StopAsyncIteration

        entry = self._entry
        if entry is None:
            raise StopAsyncIteration
        if self._core_iter is None:
            self._core_iter = entry.invocation.watch()

        next_task = asyncio.Task(
            self._core_iter.__anext__(),
            loop=loop,
            eager_start=True,
        )
        if next_task.done():
            return await self._finish_step(next_task)

        self._next_task = next_task
        try:
            result = await next_task
        except StopAsyncIteration:
            await self.aclose()
            raise
        except asyncio.CancelledError:
            if self._closed_by_host:
                await self.aclose()
                raise StopAsyncIteration from None
            if not next_task.done():
                next_task.cancel()
                with suppress(BaseException):
                    await next_task
            await self.aclose()
            raise
        except BaseException:
            await self.aclose()
            raise
        finally:
            if self._next_task is next_task:
                self._next_task = None

        if self._closed_by_host:
            await self.aclose()
            raise StopAsyncIteration
        return result

    async def _finish_step(
        self, task: asyncio.Task[InvocationResult]
    ) -> InvocationResult:
        if task.cancelled():
            await self.aclose()
            if self._closed_by_host:
                raise StopAsyncIteration
            raise asyncio.CancelledError
        exc = task.exception()
        if exc is not None:
            await self.aclose()
            raise exc
        if self._closed_by_host:
            await self.aclose()
            raise StopAsyncIteration
        return task.result()

    async def aclose(self) -> None:
        """Close this watch subscription and release its Core observer."""
        self._done = True
        self._host._watches.discard(self)
        next_task, self._next_task = self._next_task, None
        if next_task is not None and not next_task.done():
            next_task.cancel()
            with suppress(BaseException):
                await next_task
        core_iter, self._core_iter = self._core_iter, None
        self._entry = None
        if core_iter is not None:
            close_method = getattr(core_iter, "aclose", None)
            if close_method is not None:
                with suppress(BaseException):
                    await close_method()

    async def _close_from_host(self) -> None:
        self._closed_by_host = True
        await self.aclose()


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
        self._watches: set[_HostWatch] = set()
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
        if self._state in (_HostLifecycle.CLOSING, _HostLifecycle.CLOSED):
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
            self._state = _HostLifecycle.CLOSED
            self._initial_workflows = ()
            self._default_bindings.clear()
            return
        if self._state is _HostLifecycle.CLOSING:
            close_task = self._close_task
            if close_task is not None:
                await asyncio.shield(close_task)
            return

        self._state = _HostLifecycle.CLOSING
        close_task = asyncio.Task(
            self._perform_close(loop),
            loop=loop,
            name="autoagent-host:close",
            eager_start=True,
        )
        self._close_task = close_task
        if close_task.done():
            close_task.result()
            return
        await asyncio.shield(close_task)

    async def _perform_close(self, loop: asyncio.AbstractEventLoop) -> None:
        try:
            watches = tuple(self._watches)
            self._watches.clear()
            for watch in watches:
                await watch._close_from_host()

            active_tasks: list[asyncio.Task[InvocationResult]] = []
            cancel_tasks: list[asyncio.Task[InvocationResult]] = []
            for entry in tuple(self._invocations.values()):
                self._settle_done_drive(entry)
                drive_task = entry.drive_task
                if drive_task is None or drive_task.done():
                    continue
                active_tasks.append(drive_task)
                status = entry.invocation.result.state.status
                if status in ("running", "pausing"):
                    cancel_task = asyncio.Task(
                        entry.invocation.cancel(),
                        loop=loop,
                        name=f"autoagent-host:close-cancel:{entry.invocation.id}",
                        eager_start=True,
                    )
                    if cancel_task.done():
                        if not cancel_task.cancelled():
                            exc = cancel_task.exception()
                            if exc is not None and not isinstance(
                                exc, InvocationControlError
                            ):
                                raise exc
                    else:
                        cancel_tasks.append(cancel_task)

            pending: list[asyncio.Task[InvocationResult]] = [
                *active_tasks,
                *cancel_tasks,
            ]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            for entry in self._invocations.values():
                entry.drive_task = None
                entry.last_drive_error = None
            self._invocations.clear()
            self._watches.clear()
            self._default_bindings.clear()
            self._initial_workflows = ()
            self._state = _HostLifecycle.CLOSED
            self._close_task = None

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

        merged_bindings: Mapping[str, Any] | None
        if self._default_bindings:
            if bindings is None:
                merged_bindings = self._default_bindings
            else:
                merged_bindings = {**self._default_bindings, **_copy_bindings(bindings)}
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

    async def run(self, invocation_id: str) -> InvocationResult:
        """Drive an invocation to its next stable boundary."""
        loop = self._require_running("run")
        entry = self._require_entry(invocation_id)
        self._settle_done_drive(entry)
        task, immediate = self._start_drive(loop, entry, responses=None)
        if immediate is not None:
            return immediate
        assert task is not None
        return await self._await_drive(entry, task)

    async def launch(
        self,
        invocation_id: str,
        *,
        responses: Mapping[SuspensionID, Any] | None = None,
    ) -> None:
        """Start or resume an invocation in the background once Core admits it."""
        loop = self._require_running("launch")
        entry = self._require_entry(invocation_id)
        self._settle_done_drive(entry)

        if responses is not None and entry.drive_task is not None:
            self._submit_running_resume(entry, responses)
            return

        self._start_drive(loop, entry, responses=responses, raise_admitted_error=False)

    async def resume(
        self,
        invocation_id: str,
        responses: Mapping[SuspensionID, Any],
    ) -> InvocationResult:
        """Atomically submit suspension responses and wait for the drive boundary."""
        loop = self._require_running("resume")
        entry = self._require_entry(invocation_id)
        self._settle_done_drive(entry)

        active = entry.drive_task
        if active is not None:
            self._submit_running_resume(entry, responses)
            return await self._await_drive(entry, active)

        task, immediate = self._start_drive(loop, entry, responses=responses)
        if immediate is not None:
            return immediate
        assert task is not None
        return await self._await_drive(entry, task)

    async def respond(
        self,
        invocation_id: str,
        responses: Mapping[SuspensionID, Any],
    ) -> None:
        """Submit suspension responses without starting a new drive."""
        self._require_running("respond")
        entry = self._require_entry(invocation_id)
        entry.invocation.respond(responses)
        entry.updated_at = _now_us()

    async def pause(self, invocation_id: str) -> InvocationResult:
        """Delegate pause to Core and wait for the settled boundary."""
        self._require_running("pause")
        entry = self._require_entry(invocation_id)
        result = await entry.invocation.pause()
        self._settle_done_drive(entry)
        entry.updated_at = _now_us()
        return result

    async def cancel(self, invocation_id: str) -> InvocationResult:
        """Delegate cancel to Core and wait for the settled terminal boundary."""
        self._require_running("cancel")
        entry = self._require_entry(invocation_id)
        result = await entry.invocation.cancel()
        self._settle_done_drive(entry)
        entry.updated_at = _now_us()
        return result

    async def wait(self, invocation_id: str) -> InvocationResult:
        """Wait for the current active drive boundary, or read the current result."""
        self._require_running("wait")
        entry = self._require_entry(invocation_id)
        self._settle_done_drive(entry)
        active = entry.drive_task
        if active is not None:
            return await self._await_drive(entry, active)
        if entry.last_drive_error is not None:
            raise entry.last_drive_error
        return entry.invocation.result

    async def get_invocation(self, invocation_id: str) -> InvocationInfo:
        """Return lightweight metadata for one hosted invocation."""
        self._require_running("get_invocation")
        entry = self._require_entry(invocation_id)
        self._settle_done_drive(entry)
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
        self._require_running("get_result")
        entry = self._require_entry(invocation_id)
        return entry.invocation.result

    def watch(self, invocation_id: str) -> AsyncIterator[InvocationResult]:
        """Return a Host-managed async iterator observing invocation updates."""
        self._require_running("watch")
        entry = self._require_entry(invocation_id)
        watcher = _HostWatch(self, entry)
        self._watches.add(watcher)
        return watcher

    def _start_drive(
        self,
        loop: asyncio.AbstractEventLoop,
        entry: _InvocationEntry,
        *,
        responses: Mapping[SuspensionID, Any] | None,
        raise_admitted_error: bool = True,
    ) -> tuple[asyncio.Task[InvocationResult] | None, InvocationResult | None]:
        prev_status = entry.invocation.result.state.status
        coro = (
            entry.invocation.run()
            if responses is None
            else entry.invocation.resume(responses)
        )
        task = asyncio.Task(
            coro,
            loop=loop,
            name=f"autoagent-host:drive:{entry.invocation.id}",
            eager_start=True,
        )
        if task.done():
            exc = None if task.cancelled() else task.exception()
            if exc is not None:
                if entry.invocation.result.state.status != prev_status:
                    # Core admitted the drive and failed synchronously before yielding.
                    entry.last_drive_error = exc
                    entry.updated_at = _now_us()
                    if not raise_admitted_error:
                        return None, None
                raise exc
            if task.cancelled():
                raise asyncio.CancelledError
            entry.last_drive_error = None
            entry.updated_at = _now_us()
            return None, task.result()

        entry.last_drive_error = None
        entry.drive_task = task
        entry.updated_at = _now_us()
        task.add_done_callback(partial(self._on_drive_done, entry))
        return task, None

    def _submit_running_resume(
        self,
        entry: _InvocationEntry,
        responses: Mapping[SuspensionID, Any],
    ) -> None:
        coro = entry.invocation.resume(responses)
        try:
            yielded = coro.send(None)
        except StopIteration:
            entry.updated_at = _now_us()
            return
        if isinstance(yielded, asyncio.Future):
            yielded.cancel()
        coro.close()
        entry.updated_at = _now_us()

    async def _await_drive(
        self,
        entry: _InvocationEntry,
        task: asyncio.Task[InvocationResult],
    ) -> InvocationResult:
        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                self._on_drive_done(entry, task)

    def _settle_done_drive(self, entry: _InvocationEntry) -> None:
        task = entry.drive_task
        if task is not None and task.done():
            self._on_drive_done(entry, task)

    def _on_drive_done(
        self,
        entry: _InvocationEntry,
        task: asyncio.Task[InvocationResult],
    ) -> None:
        exc: BaseException | None = None
        if not task.cancelled():
            exc = task.exception()
        if entry.drive_task is not task:
            return
        entry.drive_task = None
        entry.updated_at = _now_us()
        if exc is not None:
            entry.last_drive_error = exc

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
        if self._state is _HostLifecycle.CREATED:
            raise HostStateError(f"Cannot {operation}: Host is not started.")
        if self._state is _HostLifecycle.CLOSING:
            raise HostStateError(f"Cannot {operation}: Host is closing.")
        if self._state is _HostLifecycle.CLOSED:
            raise HostStateError(f"Cannot {operation}: Host is closed.")
        return self._require_owning_loop(operation)

    def _require_entry(self, invocation_id: str) -> _InvocationEntry:
        entry = self._invocations.get(invocation_id)
        if entry is None:
            raise InvocationNotFoundError(invocation_id)
        return entry
