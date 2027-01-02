"""In-process Host runtime for hosting Workflows and concurrent Invocations."""

from __future__ import annotations

import asyncio
import bisect
import inspect
import logging
import weakref
from collections.abc import AsyncIterator, Awaitable, Iterable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from time import time_ns
from types import TracebackType
from typing import Any, Literal, Self
from uuid import uuid4

from autoagent.core import (
    ContractError,
    ErrorInfo,
    Invocation,
    InvocationControlError,
    InvocationResult,
    InvocationStatus,
    SuspensionID,
    SuspensionInfo,
    Workflow,
    WorkflowIR,
)

from .codec import Codec, DefaultCodec
from .errors import (
    AmbiguousWorkflowVersionError,
    CheckpointConflictError,
    CheckpointNotFoundError,
    CodecError,
    HostStateError,
    InvalidCursorError,
    InvocationAlreadyExistsError,
    InvocationNotFoundError,
    StorageConflictError,
    StorageNotConfiguredError,
    WorkflowNotFoundError,
)
from .records import (
    NOT_SAVED,
    UNSET,
    CheckpointRecord,
    CheckpointSummary,
    InvocationRecord,
    InvocationSummary,
    InvocationUpdate,
    Page,
    StorageOptions,
    WorkflowRecord,
    WorkflowSummary,
    encode_suspensions,
)
from .registry import (
    WorkflowInfo,
    _key_str,
    _summary_to_workflow_info,
    _WorkflowRegistry,
)
from .storage import (
    Storage,
    _clone_data,
    _decode_cursor,
    _encode_cursor,
    _require_int,
    _require_non_empty_str,
)

_UNSET = object()
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
_logger = logging.getLogger(__name__)

type FieldValueState = Literal["not_saved", "unset", "null", "value"]
type SaveOperation = Literal["boundary", "respond"]
type SaveStage = Literal["encode", "storage"]


def _format_save_error_summary(
    operation: SaveOperation,
    stage: SaveStage,
    error_type: str,
) -> str:
    """Build a controlled diagnostic summary without echoing raw exception payloads."""
    if stage == "encode":
        return f"Failed to encode {operation} update ({error_type})."
    return f"Failed to persist {operation} update to storage ({error_type})."


def _project_saved_field(raw: Any, codec: Codec) -> tuple[Any, FieldValueState]:
    if raw is NOT_SAVED:
        return None, "not_saved"
    if raw is UNSET:
        return None, "unset"
    if raw is None:
        return None, "null"
    return _clone_data(codec.json_view(raw)), "value"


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
class InvocationSaveError:
    """Resident-only summary of the most recent post-execution persistence failure."""

    operation: SaveOperation
    timestamp: int
    error_type: str
    message: str


@dataclass(frozen=True, slots=True)
class InvocationDataView:
    """Detached JSON-compatible projection of a persisted InvocationRecord."""

    status: InvocationStatus
    updated_at: int
    entry: str | None
    storage_options: StorageOptions
    input: Any
    input_state: FieldValueState
    outputs: Any
    outputs_state: FieldValueState
    context: Any
    context_state: FieldValueState
    suspensions: tuple[SuspensionInfo, ...]
    errors: tuple[ErrorInfo, ...]


@dataclass(frozen=True, slots=True)
class InvocationInfo:
    """Lightweight metadata summary for a hosted or historical invocation."""

    invocation_id: str
    workflow_id: str
    workflow_version: str
    status: InvocationStatus
    has_active_drive: bool
    suspension_count: int
    error_count: int
    created_at: int
    updated_at: int
    resident: bool


@dataclass(frozen=True, slots=True)
class InvocationDetail(InvocationInfo):
    """Unified invocation detail combining current summary, save error, and saved data."""

    last_save_error: InvocationSaveError | None = None
    data: InvocationDataView | None = None


def _summary_to_invocation_info(summary: InvocationSummary) -> InvocationInfo:
    return InvocationInfo(
        invocation_id=summary.invocation_id,
        workflow_id=summary.workflow_id,
        workflow_version=summary.workflow_version,
        status=summary.status,
        has_active_drive=False,
        suspension_count=summary.suspension_count,
        error_count=summary.error_count,
        created_at=summary.created_at,
        updated_at=summary.updated_at,
        resident=False,
    )


@dataclass(slots=True)
class _DriveSession:
    """Associates one active Core drive with its single boundary save signal."""

    done: asyncio.Future[None]
    captured: bool = False


@dataclass(slots=True)
class _DriveOutcome:
    """Pairs one background drive's boundary result or error with its save signal."""

    save_done: asyncio.Future[None] | None = None
    result: InvocationResult | None = None
    error: BaseException | None = None
    traceback: TracebackType | None = None
    boundary_captured: bool = False


@dataclass(slots=True)
class _InvocationEntry:
    invocation: Invocation
    workflow_id: str
    workflow_version: str
    created_at: int
    updated_at: int
    storage_options: StorageOptions = field(default_factory=StorageOptions)
    drive_task: asyncio.Task[InvocationResult] | None = None
    last_drive_error: BaseException | None = None
    last_drive_traceback: TracebackType | None = None
    active_session: _DriveSession | None = None
    pending_outcome: _DriveOutcome | None = None
    drive_outcomes: dict[asyncio.Task[InvocationResult], _DriveOutcome] = field(
        default_factory=dict
    )
    save_tail: asyncio.Task[None] | None = None
    save_seq: int = 0
    error_seq: int = 0
    last_save_error: InvocationSaveError | None = None
    progress_version: int = 0
    boundary_version: int = 0
    persisted_progress_version: int | None = None
    persisted_boundary_version: int | None = None
    managing: bool = False

    def to_info(self) -> InvocationInfo:
        res = self.invocation.result
        state = res.state
        return InvocationInfo(
            invocation_id=self.invocation.id,
            workflow_id=self.workflow_id,
            workflow_version=self.workflow_version,
            status=state.status,
            has_active_drive=self.drive_task is not None and not self.drive_task.done(),
            suspension_count=len(state.suspensions),
            error_count=len(res.errors),
            created_at=self.created_at,
            updated_at=self.updated_at,
            resident=True,
        )

    def to_detail(self, data: InvocationDataView | None = None) -> InvocationDetail:
        res = self.invocation.result
        state = res.state
        return InvocationDetail(
            invocation_id=self.invocation.id,
            workflow_id=self.workflow_id,
            workflow_version=self.workflow_version,
            status=state.status,
            has_active_drive=self.drive_task is not None and not self.drive_task.done(),
            suspension_count=len(state.suspensions),
            error_count=len(res.errors),
            created_at=self.created_at,
            updated_at=self.updated_at,
            resident=True,
            last_save_error=self.last_save_error,
            data=data,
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
        bindings: Mapping[str, Any] | None = None,
        storage: Storage | None = None,
        codec: Codec | None = None,
    ) -> None:
        self._initial_workflows: tuple[Workflow | WorkflowIR, ...] = tuple(workflows)
        self._prepared_initial: tuple[
            tuple[tuple[str, str], WorkflowIR, dict[str, Any]], ...
        ] = ()
        self._registry = _WorkflowRegistry()
        self._default_bindings: dict[str, Any] = _copy_bindings(bindings)
        self._storage: Storage | None = storage
        self._codec: Codec = DefaultCodec() if codec is None else codec
        self._invocations: dict[str, _InvocationEntry] = {}
        self._invocation_order: list[tuple[int, str]] = []
        self._pending_invocations: set[str] = set()
        self._watches: weakref.WeakSet[_HostWatch] = weakref.WeakSet()
        self._state = _HostLifecycle.CREATED
        self._starting = False
        self._started = False
        self._loop_ref: weakref.ReferenceType[asyncio.AbstractEventLoop] | None = None
        self._close_task: asyncio.Task[None] | None = None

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
        """Bind to the current event loop, persist initial workflows if configured, and publish."""
        if self._state is _HostLifecycle.RUNNING or self._starting:
            raise HostStateError("Host has already been started.")
        if self._state is not _HostLifecycle.CREATED:
            raise HostStateError("Cannot start a closing or closed Host.")

        loop = asyncio.get_running_loop()
        self._starting = True
        self._loop_ref = weakref.ref(loop)
        try:
            if self._initial_workflows and not self._prepared_initial:
                staged_keys: set[tuple[str, str]] = set()
                prepared_list: list[
                    tuple[tuple[str, str], WorkflowIR, dict[str, Any]]
                ] = []
                for wf in self._initial_workflows:
                    key, ir, metadata = self._registry.prepare(wf, staged=staged_keys)
                    staged_keys.add(key)
                    prepared_list.append((key, ir, metadata))
                self._prepared_initial = tuple(prepared_list)
                self._initial_workflows = ()

            if self._prepared_initial:
                if self._storage is not None:
                    for (wf_id, ver), _, metadata in self._prepared_initial:
                        if self._state is not _HostLifecycle.CREATED:
                            raise HostStateError(
                                "Cannot start a closing or closed Host."
                            )
                        await self._storage.save_workflow(
                            WorkflowRecord(
                                workflow_id=wf_id,
                                version=ver,
                                metadata=metadata,
                            )
                        )

                if self._state is not _HostLifecycle.CREATED:
                    raise HostStateError("Cannot start a closing or closed Host.")
                self._registry.publish_batch(self._prepared_initial)
                self._prepared_initial = ()

            if self._state is not _HostLifecycle.CREATED:
                raise HostStateError("Cannot start a closing or closed Host.")
            self._state = _HostLifecycle.RUNNING
            self._started = True
        except BaseException:
            if self._state is _HostLifecycle.CREATED:
                self._loop_ref = None
            raise
        finally:
            self._starting = False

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
                        self._close_cancel_entry(loop, entry),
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

                if status == "cancelling":
                    pending.append(
                        loop.create_task(
                            self._close_wait_cancelling(loop, entry),
                            name=f"autoagent-host:close-wait:{entry.invocation.id}",
                        )
                    )

            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

            if self._storage is not None:
                save_pending = [
                    entry.save_tail
                    for entry in entries
                    if entry.save_tail is not None and not entry.save_tail.done()
                ]
                if save_pending:
                    await asyncio.gather(*save_pending, return_exceptions=True)
        finally:
            self._release_resources()

    async def _close_cancel_entry(
        self,
        loop: asyncio.AbstractEventLoop,
        entry: _InvocationEntry,
    ) -> None:
        joined_session = entry.active_session
        try:
            result = await entry.invocation.cancel()
        except InvocationControlError:
            return
        except BaseException:
            res = entry.invocation.result
            if res.state.status in _TERMINAL_STATUSES:
                if joined_session is not None:
                    self._settle_session_boundary(loop, entry, joined_session, res)
                else:
                    self._capture_new_boundary(loop, entry, res)
            raise
        if joined_session is not None:
            self._settle_session_boundary(loop, entry, joined_session, result)
        else:
            self._capture_new_boundary(loop, entry, result)

    async def _close_wait_cancelling(
        self,
        loop: asyncio.AbstractEventLoop,
        entry: _InvocationEntry,
    ) -> None:
        joined_session = entry.active_session
        await _wait_until_terminal(entry.invocation)
        res = entry.invocation.result
        if joined_session is not None and res.state.status in _TERMINAL_STATUSES:
            self._settle_session_boundary(loop, entry, joined_session, res)

    def _release_resources(self) -> None:
        for entry in self._invocations.values():
            entry.drive_task = None
            entry.last_drive_error = entry.last_drive_traceback = None
            entry.active_session = None
            entry.pending_outcome = None
            entry.drive_outcomes.clear()
            entry.save_tail = None
            entry.last_save_error = None
        self._invocations.clear()
        self._invocation_order.clear()
        self._pending_invocations.clear()
        self._watches.clear()
        self._registry.clear()
        self._default_bindings.clear()
        self._initial_workflows = ()
        self._prepared_initial = ()
        self._close_task = None
        self._state = _HostLifecycle.CLOSED

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def register(self, workflow: Workflow | WorkflowIR) -> None:
        """Register a Workflow or WorkflowIR, persisting Metadata if Storage is configured."""
        self._require_running("register")
        key, ir, metadata = self._registry.prepare(workflow)
        if self._storage is None:
            self._registry.publish(key, ir, metadata)
            return

        self._registry.reserve_pending(key)
        try:
            await self._storage.save_workflow(
                WorkflowRecord(
                    workflow_id=key[0],
                    version=key[1],
                    metadata=metadata,
                )
            )
            self._require_running("register")
            self._registry.publish(key, ir, metadata)
        finally:
            self._registry.discard_pending(key)

    async def list_workflows(
        self,
        *,
        workflow_id: str | None = None,
        runnable: bool | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[WorkflowInfo]:
        """List merged local and historical workflow summaries in ascending key order."""
        self._require_running("list_workflows")
        _require_int(limit, "limit", min_value=1)
        wf_filter = (
            None
            if workflow_id is None
            else _require_non_empty_str(
                _key_str(workflow_id) if isinstance(workflow_id, str) else workflow_id,
                "workflow_id",
            )
        )
        if runnable is not None and type(runnable) is not bool:
            raise TypeError("runnable must be a bool or None.")

        cursor_key: tuple[str, str] | None = None
        resume_sc: str | None = None
        if cursor is not None:
            values = _decode_cursor(cursor, "host_wf")
            if (
                len(values) != 5
                or type(values[0]) is not str
                or not values[0].strip()
                or type(values[1]) is not str
                or not values[1].strip()
                or (values[2] is not None and type(values[2]) is not str)
                or (values[3] is not None and type(values[3]) is not bool)
                or (values[4] is not None and type(values[4]) is not str)
            ):
                raise InvalidCursorError("Invalid Host workflow pagination cursor.")
            if values[2] != wf_filter or values[3] != runnable:
                raise InvalidCursorError(
                    "Pagination cursor does not match current list_workflows filters."
                )
            cursor_key = (values[0], values[1])
            resume_sc = values[4]

        last_key: tuple[str, str] | None = cursor_key
        storage = self._storage if runnable is not True else None
        exclude_local = runnable is False
        s_buf: list[tuple[tuple[str, str], WorkflowSummary]] = []
        s_idx = 0
        s_page_req_cursor: str | None = resume_sc
        next_sc: str | None = resume_sc
        s_exhausted = storage is None

        async def peek_storage() -> tuple[tuple[str, str], WorkflowSummary] | None:
            nonlocal s_buf, s_idx, s_page_req_cursor, next_sc, s_exhausted
            assert storage is not None or s_exhausted
            while True:
                while s_idx < len(s_buf):
                    s_key, s_sum = s_buf[s_idx]
                    if (last_key is not None and s_key <= last_key) or (
                        exclude_local and self._registry.has_key(s_key)
                    ):
                        s_idx += 1
                        continue
                    return s_key, s_sum
                if s_exhausted:
                    return None
                req_cursor = next_sc
                assert storage is not None
                page = await storage.list_workflows(
                    workflow_id=wf_filter,
                    limit=limit,
                    cursor=req_cursor,
                )
                self._require_running("list_workflows")
                s_page_req_cursor = req_cursor
                s_buf = [
                    ((item.workflow_id, item.version), item) for item in page.items
                ]
                s_idx = 0
                next_sc = page.next_cursor
                if next_sc is None or not page.items:
                    s_exhausted = True

        items: list[WorkflowInfo] = []
        saved_sc: str | None = resume_sc
        has_more = False
        while True:
            s_head = await peek_storage()
            l_head = (
                None
                if runnable is False
                else self._registry.next_info(
                    workflow_id=wf_filter,
                    after_key=last_key,
                )
            )
            if l_head is not None and (s_head is None or l_head[0] < s_head[0]):
                items.append(l_head[1])
                last_key = l_head[0]
            elif l_head is not None and s_head is not None and l_head[0] == s_head[0]:
                items.append(l_head[1])
                last_key = l_head[0]
                s_idx += 1
            elif s_head is not None:
                local_override = self._registry.get_info(s_head[0])
                items.append(
                    local_override
                    if local_override is not None
                    else _summary_to_workflow_info(s_head[1])
                )
                last_key = s_head[0]
                s_idx += 1
            else:
                break

            if len(items) == limit:
                saved_sc = s_page_req_cursor if s_idx < len(s_buf) else next_sc
                next_local = (
                    None
                    if runnable is False
                    else self._registry.next_info(
                        workflow_id=wf_filter,
                        after_key=last_key,
                    )
                )
                if next_local is not None or (await peek_storage()) is not None:
                    has_more = True
                break

        if not has_more:
            return Page(items=items, next_cursor=None)

        next_cursor = _encode_cursor(
            "host_wf",
            [items[-1].workflow_id, items[-1].version, wf_filter, runnable, saved_sc],
        )
        return Page(items=items, next_cursor=next_cursor)

    async def get_workflow_metadata(
        self, workflow_id: str, version: str | None = None
    ) -> dict[str, Any]:
        """Return detached static Metadata for a Workflow, preferring local over history."""
        self._require_running("get_workflow_metadata")
        if not isinstance(workflow_id, str):
            raise TypeError("workflow_id must be a string.")
        wf_id = _key_str(workflow_id)
        if not wf_id.strip():
            if version is not None and type(version) is not str:
                raise TypeError("version must be a string.")
            raise WorkflowNotFoundError(wf_id, version)

        if version is not None:
            if type(version) is not str:
                raise TypeError("version must be a string.")
            if not version.strip():
                raise WorkflowNotFoundError(wf_id, version)
            local_meta = self._registry.get_metadata_or_none(wf_id, version)
            if local_meta is not None:
                return local_meta
            if self._storage is not None:
                record = await self._storage.get_workflow(wf_id, version)
                self._require_running("get_workflow_metadata")
                if record is not None:
                    return _clone_data(record.metadata)
            raise WorkflowNotFoundError(wf_id, version)

        candidates: set[str] = set(self._registry.versions_for(wf_id))
        if self._storage is not None:
            sc: str | None = None
            while True:
                page = await self._storage.list_workflows(
                    workflow_id=wf_id, limit=50, cursor=sc
                )
                self._require_running("get_workflow_metadata")
                for summary in page.items:
                    candidates.add(summary.version)
                if page.next_cursor is None or not page.items:
                    break
                sc = page.next_cursor

        if not candidates:
            raise WorkflowNotFoundError(wf_id)
        if len(candidates) > 1:
            raise AmbiguousWorkflowVersionError(wf_id, tuple(sorted(candidates)))

        [only_version] = candidates
        local_meta = self._registry.get_metadata_or_none(wf_id, only_version)
        if local_meta is not None:
            return local_meta
        assert self._storage is not None
        record = await self._storage.get_workflow(wf_id, only_version)
        self._require_running("get_workflow_metadata")
        if record is None:
            raise WorkflowNotFoundError(wf_id, only_version)
        return _clone_data(record.metadata)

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
        storage_options: StorageOptions | None = None,
    ) -> str:
        """Create, optionally persist, and register a new Invocation, returning its ID."""
        self._require_running("create_invocation")
        if storage_options is not None and not isinstance(
            storage_options, StorageOptions
        ):
            raise TypeError("storage_options must be a StorageOptions or None.")
        if isinstance(invocation_id, str):
            norm_id = _key_str(invocation_id)
            if norm_id in self._invocations or norm_id in self._pending_invocations:
                raise InvocationAlreadyExistsError(norm_id)

        ir, resolved_version = self._registry.resolve_ir(workflow_id, version)
        merged_bindings = self._merge_bindings(bindings)

        resolved_id = invocation_id
        if resolved_id is None:
            resolved_id = uuid4().hex
            while (
                resolved_id in self._invocations
                or resolved_id in self._pending_invocations
            ):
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
        inv_id = invocation.id
        if inv_id in self._invocations or inv_id in self._pending_invocations:
            raise InvocationAlreadyExistsError(inv_id)

        resolved_storage_opts = (
            StorageOptions() if storage_options is None else storage_options
        )
        now = _now_us()

        if self._storage is not None:
            self._pending_invocations.add(inv_id)
            try:
                record = InvocationRecord.from_result(
                    invocation.result,
                    workflow_id=ir.workflow_id,
                    workflow_version=resolved_version,
                    created_at=now,
                    updated_at=now,
                    entry=entry,
                    input=UNSET if input is _UNSET else input,
                    storage_options=resolved_storage_opts,
                    codec=self._codec,
                    progress_version=0,
                )
                await self._storage.create_invocation(record)
                self._require_running("create_invocation")
                self._publish_invocation(
                    _InvocationEntry(
                        invocation=invocation,
                        workflow_id=ir.workflow_id,
                        workflow_version=resolved_version,
                        created_at=now,
                        updated_at=now,
                        storage_options=resolved_storage_opts,
                        progress_version=0,
                        boundary_version=0,
                        persisted_progress_version=0,
                        persisted_boundary_version=0,
                    )
                )
            finally:
                self._pending_invocations.discard(inv_id)
            return inv_id

        self._publish_invocation(
            _InvocationEntry(
                invocation=invocation,
                workflow_id=ir.workflow_id,
                workflow_version=resolved_version,
                created_at=now,
                updated_at=now,
                storage_options=resolved_storage_opts,
            )
        )
        return inv_id

    def _merge_bindings(
        self, bindings: Mapping[str, Any] | None
    ) -> Mapping[str, Any] | None:
        if self._default_bindings:
            return (
                self._default_bindings
                if bindings is None
                else {**self._default_bindings, **_copy_bindings(bindings)}
            )
        if bindings is not None:
            _copy_bindings(bindings)
        return bindings

    def _publish_invocation(self, entry: _InvocationEntry) -> None:
        inv_id = entry.invocation.id
        self._invocations[inv_id] = entry
        bisect.insort(self._invocation_order, (entry.created_at, inv_id))

    async def checkpoint(self, invocation_id: str) -> dict[str, Any]:
        """Capture and return Core's native checkpoint dict without encoding or saving."""
        _, entry = self._resolve_entry(
            "checkpoint",
            invocation_id,
            settle=True,
            check_managing=True,
        )
        if entry.drive_task is not None or entry.active_session is not None:
            raise InvocationControlError(
                "Cannot checkpoint while an invocation drive is active or queued."
            )
        return entry.invocation.checkpoint()

    async def save_checkpoint(self, invocation_id: str) -> str:
        """Strictly encode and persist a new CheckpointRecord, keeping residency."""
        self._require_running("save_checkpoint")
        storage = self._require_storage("save_checkpoint")
        _, entry = self._resolve_entry(
            "save_checkpoint",
            invocation_id,
            settle=True,
            check_managing=True,
        )
        if entry.drive_task is not None or entry.active_session is not None:
            raise InvocationControlError(
                "Cannot save_checkpoint while an invocation drive is active or queued."
            )
        status = entry.invocation.result.state.status
        if status not in ("created", "paused", "suspended"):
            raise InvocationControlError(
                f"Cannot save_checkpoint when invocation status is {status!r}."
            )

        entry.managing = True
        try:
            save_tail = entry.save_tail
            if save_tail is not None and not save_tail.done():
                await asyncio.shield(save_tail)
                self._require_running("save_checkpoint")
            self._require_consistent_progress(entry)
            snapshot = entry.invocation.checkpoint()
            checkpoint_id = uuid4().hex
            record = CheckpointRecord.from_checkpoint(
                checkpoint_id,
                snapshot,
                codec=self._codec,
                progress_version=entry.progress_version,
            )
            await storage.save_checkpoint(record)
            self._require_running("save_checkpoint")
            return checkpoint_id
        finally:
            entry.managing = False

    async def list_checkpoints(
        self,
        invocation_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[CheckpointSummary]:
        """List lightweight CheckpointSummary pages from Storage without decoding bodies."""
        self._require_running("list_checkpoints")
        storage = self._require_storage("list_checkpoints")
        if not isinstance(invocation_id, str):
            raise TypeError("invocation_id must be a string.")
        page = await storage.list_checkpoints(
            _key_str(invocation_id),
            limit=limit,
            cursor=cursor,
        )
        self._require_running("list_checkpoints")
        return page

    async def get_checkpoint(self, checkpoint_id: str) -> dict[str, Any]:
        """Read and decode one persisted checkpoint dict by ID (including older versions)."""
        self._require_running("get_checkpoint")
        storage = self._require_storage("get_checkpoint")
        if type(checkpoint_id) is not str:
            raise TypeError("checkpoint_id must be a string.")
        if not checkpoint_id.strip():
            raise CheckpointNotFoundError(checkpoint_id)
        record = await storage.get_checkpoint(checkpoint_id)
        self._require_running("get_checkpoint")
        if record is None:
            raise CheckpointNotFoundError(checkpoint_id)
        decoded = self._codec.decode(record.checkpoint)
        if not isinstance(decoded, dict):
            raise CodecError("Decoded checkpoint payload must be a dict.")
        return decoded

    async def unload(
        self,
        invocation_id: str,
        *,
        save_checkpoint: bool = False,
    ) -> str | None:
        """Release a resident invocation from memory, optionally saving a checkpoint first."""
        self._require_running("unload")
        if type(save_checkpoint) is not bool:
            raise TypeError("save_checkpoint must be a bool.")
        storage = self._require_storage("unload") if save_checkpoint else self._storage
        _, entry = self._resolve_entry(
            "unload",
            invocation_id,
            settle=True,
            check_managing=True,
        )
        if entry.drive_task is not None or entry.active_session is not None:
            raise InvocationControlError(
                "Cannot unload while an invocation drive is active or queued."
            )
        status = entry.invocation.result.state.status
        if save_checkpoint:
            if status in _TERMINAL_STATUSES:
                raise InvocationControlError(
                    f"Cannot save checkpoint and unload terminal invocation ({status!r})."
                )
            if status not in ("created", "paused", "suspended"):
                raise InvocationControlError(
                    f"Cannot unload when invocation status is {status!r}."
                )
        elif (
            status not in ("created", "paused", "suspended")
            and status not in _TERMINAL_STATUSES
        ):
            raise InvocationControlError(
                f"Cannot unload when invocation status is {status!r}."
            )

        entry.managing = True
        checkpoint_id: str | None = None
        try:
            save_tail = entry.save_tail
            if save_tail is not None and not save_tail.done():
                await asyncio.shield(save_tail)
                self._require_running("unload")

            if save_checkpoint:
                assert storage is not None
                self._require_consistent_progress(entry)
                snapshot = entry.invocation.checkpoint()
                checkpoint_id = uuid4().hex
                record = CheckpointRecord.from_checkpoint(
                    checkpoint_id,
                    snapshot,
                    codec=self._codec,
                    progress_version=entry.progress_version,
                )
                await storage.save_checkpoint(record)
                self._require_running("unload")

            await self._finalize_unload(entry)
            return checkpoint_id
        finally:
            entry.managing = False

    async def _finalize_unload(self, entry: _InvocationEntry) -> None:
        inv_id = entry.invocation.id
        status = entry.invocation.result.state.status
        if status not in _TERMINAL_STATUSES:
            entry.invocation.unload()

        self._pending_invocations.add(inv_id)
        try:
            self._invocations.pop(inv_id, None)
            order_key = (entry.created_at, inv_id)
            idx = bisect.bisect_left(self._invocation_order, order_key)
            if (
                idx < len(self._invocation_order)
                and self._invocation_order[idx] == order_key
            ):
                self._invocation_order.pop(idx)

            entry.drive_task = None
            entry.last_drive_error = entry.last_drive_traceback = None
            entry.active_session = None
            entry.pending_outcome = None
            entry.drive_outcomes.clear()
            entry.save_tail = None
            entry.last_save_error = None

            entry_watches = [watch for watch in self._watches if watch._entry is entry]
            external_cancel: asyncio.CancelledError | None = None
            for watch in entry_watches:
                try:
                    await watch.aclose()
                except asyncio.CancelledError as exc:
                    if external_cancel is None:
                        external_cancel = exc
            if external_cancel is not None:
                raise external_cancel
        finally:
            self._pending_invocations.discard(inv_id)

    async def load(
        self,
        checkpoint: str | dict[str, Any],
        *,
        bindings: Mapping[str, Any] | None = None,
    ) -> str:
        """Restore a non-resident invocation from native dict (no Storage) or checkpoint_id."""
        self._require_running("load")
        merged_bindings = self._merge_bindings(bindings)

        if self._storage is None:
            if not isinstance(checkpoint, dict):
                raise TypeError(
                    "load() without Storage requires a native checkpoint dict."
                )
            raw_inv_id = checkpoint.get("invocation_id")
            raw_wf_id = checkpoint.get("workflow_id")
            raw_wf_ver = checkpoint.get("workflow_version")
            if type(raw_inv_id) is not str or not raw_inv_id.strip():
                raise CheckpointConflictError(
                    "Checkpoint is missing a valid invocation_id."
                )
            if (
                type(raw_wf_id) is not str
                or not raw_wf_id.strip()
                or type(raw_wf_ver) is not str
                or not raw_wf_ver.strip()
            ):
                raise CheckpointConflictError(
                    "Checkpoint is missing a valid workflow_id or workflow_version."
                )
            if (
                raw_inv_id in self._invocations
                or raw_inv_id in self._pending_invocations
            ):
                raise InvocationAlreadyExistsError(raw_inv_id)

            ir, resolved_version = self._registry.resolve_ir(raw_wf_id, raw_wf_ver)
            invocation = Invocation.from_checkpoint(
                ir,
                checkpoint,
                bindings=merged_bindings,
            )
            inv_id = invocation.id
            if inv_id in self._invocations or inv_id in self._pending_invocations:
                raise InvocationAlreadyExistsError(inv_id)
            now = _now_us()
            self._publish_invocation(
                _InvocationEntry(
                    invocation=invocation,
                    workflow_id=ir.workflow_id,
                    workflow_version=resolved_version,
                    created_at=now,
                    updated_at=now,
                )
            )
            return inv_id

        if type(checkpoint) is not str:
            raise TypeError("load() with Storage requires a checkpoint_id string.")
        if not checkpoint.strip():
            raise CheckpointNotFoundError(checkpoint)

        storage = self._storage
        cp_record = await storage.get_checkpoint(checkpoint)
        self._require_running("load")
        if cp_record is None:
            raise CheckpointNotFoundError(checkpoint)

        inv_id = cp_record.invocation_id
        if type(inv_id) is not str or not inv_id.strip():
            raise CheckpointConflictError(
                f"Checkpoint {checkpoint!r} has an invalid invocation_id."
            )
        if inv_id in self._invocations or inv_id in self._pending_invocations:
            raise InvocationAlreadyExistsError(inv_id)

        self._pending_invocations.add(inv_id)
        try:
            inv_record = await storage.get_invocation(inv_id)
            self._require_running("load")
            if inv_record is None:
                raise InvocationNotFoundError(inv_id)
            if inv_record.status in _TERMINAL_STATUSES:
                raise CheckpointConflictError(
                    f"Cannot load checkpoint {checkpoint!r}: invocation {inv_id!r} "
                    f"is already in terminal status {inv_record.status!r}."
                )
            if inv_record.status not in ("created", "paused", "suspended"):
                raise CheckpointConflictError(
                    f"Cannot load checkpoint {checkpoint!r}: invocation {inv_id!r} "
                    f"record status {inv_record.status!r} is not a restorable boundary."
                )
            if (
                cp_record.invocation_id != inv_record.invocation_id
                or cp_record.workflow_id != inv_record.workflow_id
                or cp_record.workflow_version != inv_record.workflow_version
                or cp_record.status != inv_record.status
            ):
                raise CheckpointConflictError(
                    f"Checkpoint {checkpoint!r} header does not match invocation "
                    f"{inv_id!r} history."
                )
            if (
                type(cp_record.progress_version) is not int
                or cp_record.progress_version < 0
                or type(inv_record.progress_version) is not int
                or inv_record.progress_version < 0
                or cp_record.progress_version != inv_record.progress_version
            ):
                raise CheckpointConflictError(
                    f"Checkpoint {checkpoint!r} progress_version "
                    f"({cp_record.progress_version}) does not match invocation "
                    f"{inv_id!r} progress_version ({inv_record.progress_version})."
                )

            decoded = self._codec.decode(cp_record.checkpoint)
            if not isinstance(decoded, dict):
                raise CodecError("Decoded checkpoint payload must be a dict.")
            if (
                decoded.get("invocation_id") != inv_record.invocation_id
                or decoded.get("workflow_id") != inv_record.workflow_id
                or decoded.get("workflow_version") != inv_record.workflow_version
                or decoded.get("status") != inv_record.status
            ):
                raise CheckpointConflictError(
                    f"Checkpoint {checkpoint!r} body does not match invocation "
                    f"{inv_id!r} history."
                )

            ir, resolved_version = self._registry.resolve_ir(
                inv_record.workflow_id,
                inv_record.workflow_version,
            )
            invocation = Invocation.from_checkpoint(
                ir,
                decoded,
                bindings=merged_bindings,
            )
            self._require_running("load")
            if inv_id in self._invocations:
                raise InvocationAlreadyExistsError(inv_id)

            pv = inv_record.progress_version
            self._publish_invocation(
                _InvocationEntry(
                    invocation=invocation,
                    workflow_id=ir.workflow_id,
                    workflow_version=resolved_version,
                    created_at=inv_record.created_at,
                    updated_at=inv_record.updated_at,
                    storage_options=inv_record.storage_options,
                    progress_version=pv,
                    boundary_version=pv,
                    persisted_progress_version=pv,
                    persisted_boundary_version=pv,
                )
            )
            return invocation.id
        finally:
            self._pending_invocations.discard(inv_id)

    @staticmethod
    def _require_consistent_progress(entry: _InvocationEntry) -> None:
        if (
            entry.persisted_boundary_version != entry.boundary_version
            or entry.persisted_progress_version != entry.progress_version
        ):
            raise StorageConflictError(
                f"Cannot save checkpoint for invocation {entry.invocation.id!r}: "
                "current resident progress has not been persisted to Storage."
            )

    def _require_storage(self, operation: str) -> Storage:
        if self._storage is None:
            raise StorageNotConfiguredError(
                f"Cannot {operation}: Storage is not configured on this Host."
            )
        return self._storage

    async def submit(self, invocation_id: str) -> None:
        """Schedule invocation.run() in the background, reusing an unfinished Task."""
        loop, entry = self._resolve_entry(
            "submit",
            invocation_id,
            settle=True,
            check_managing=True,
        )
        if entry.drive_task is not None:
            return

        if self._storage is None:
            outcome: _DriveOutcome | None = None
            coro = entry.invocation.run()
        else:
            outcome = _DriveOutcome()
            coro = self._drive_with_persistence(entry, outcome)
        try:
            task = loop.create_task(
                coro,
                name=f"autoagent-host:drive:{entry.invocation.id}",
            )
        except BaseException:
            coro.close()
            raise

        entry.last_drive_error = entry.last_drive_traceback = None
        entry.pending_outcome = None
        entry.drive_task = task
        if outcome is not None:
            entry.drive_outcomes[task] = outcome
        entry.updated_at = _now_us()
        if task.done():
            self._on_drive_done(entry, task)
        else:
            task.add_done_callback(partial(self._on_drive_done, entry))

    async def _drive_with_persistence(
        self,
        entry: _InvocationEntry,
        outcome: _DriveOutcome,
    ) -> InvocationResult:
        loop = asyncio.get_running_loop()
        pre_terminal = entry.invocation.result.state.status in _TERMINAL_STATUSES
        own_session: _DriveSession | None = None
        if entry.active_session is None and not pre_terminal:
            own_session = _DriveSession(done=loop.create_future())
            entry.active_session = own_session

        try:
            result = await entry.invocation.run()
        except BaseException as exc:
            outcome.error = exc
            outcome.traceback = exc.__traceback__
            if own_session is not None:
                if entry.active_session is own_session:
                    entry.active_session = None
                res = entry.invocation.result
                if not pre_terminal and res.state.status in _TERMINAL_STATUSES:
                    outcome.boundary_captured = True
                    outcome.save_done = self._settle_session_boundary(
                        loop, entry, own_session, res
                    )
                elif not own_session.done.done():
                    own_session.done.set_result(None)
            self._publish_pending_outcome(entry, outcome)
            raise

        assert own_session is not None
        outcome.result = result
        outcome.boundary_captured = True
        outcome.save_done = self._settle_session_boundary(
            loop, entry, own_session, result
        )
        self._publish_pending_outcome(entry, outcome)
        return result

    @staticmethod
    def _publish_pending_outcome(
        entry: _InvocationEntry,
        outcome: _DriveOutcome,
    ) -> None:
        save_done = outcome.save_done
        if save_done is not None and not save_done.done():
            entry.pending_outcome = outcome
            save_done.add_done_callback(
                lambda _: (
                    setattr(entry, "pending_outcome", None)
                    if entry.pending_outcome is outcome
                    else None
                )
            )

    async def wait(self, invocation_id: str) -> InvocationResult:
        """Wait for the current background Task (and its boundary save), or read result."""
        _, entry = self._resolve_entry("wait", invocation_id, settle=True)
        task = entry.drive_task
        if task is None:
            outcome = entry.pending_outcome
            if (
                outcome is not None
                and outcome.save_done is not None
                and not outcome.save_done.done()
            ):
                await asyncio.shield(outcome.save_done)
                if outcome.error is not None:
                    raise outcome.error.with_traceback(outcome.traceback)
                assert outcome.result is not None
                return outcome.result
            if entry.last_drive_error is not None:
                raise entry.last_drive_error.with_traceback(entry.last_drive_traceback)
            return entry.invocation.result

        outcome = entry.drive_outcomes.get(task)
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
            self._settle_done_drive(entry)
            err = (
                outcome.error
                if outcome is not None and outcome.error is not None
                else entry.last_drive_error
            )
            tb = (
                outcome.traceback
                if outcome is not None and outcome.error is not None
                else entry.last_drive_traceback
            )
            save_done = None if outcome is None else outcome.save_done
            if save_done is not None and not save_done.done():
                await asyncio.shield(save_done)
            if isinstance(err, asyncio.CancelledError):
                raise err.with_traceback(tb) from None
            raise
        except BaseException as exc:
            self._settle_done_drive(entry)
            tb = (
                outcome.traceback
                if outcome is not None and outcome.error is exc
                else (
                    entry.last_drive_traceback
                    if entry.last_drive_error is exc
                    else None
                )
            )
            save_done = None if outcome is None else outcome.save_done
            if save_done is not None and not save_done.done():
                await asyncio.shield(save_done)
            if tb is not None:
                raise exc.with_traceback(tb)
            raise

        self._settle_done_drive(entry)
        save_done = None if outcome is None else outcome.save_done
        if save_done is not None and not save_done.done():
            await asyncio.shield(save_done)
        return result

    async def run(self, invocation_id: str) -> InvocationResult:
        """Delegate invocation.run() directly to Core."""
        loop, entry = self._resolve_entry("run", invocation_id, check_managing=True)
        return await self._execute_boundary_op(
            loop,
            entry,
            entry.invocation.run(),
            starts_drive=True,
            can_join=False,
        )

    async def resume(
        self,
        invocation_id: str,
        responses: Mapping[SuspensionID, Any],
    ) -> InvocationResult:
        """Delegate atomic invocation.resume(responses) directly to Core."""
        loop, entry = self._resolve_entry("resume", invocation_id, check_managing=True)
        return await self._execute_boundary_op(
            loop,
            entry,
            entry.invocation.resume(responses),
            starts_drive=True,
            can_join=True,
        )

    async def respond(
        self,
        invocation_id: str,
        responses: Mapping[SuspensionID, Any],
    ) -> None:
        """Delegate synchronous invocation.respond(responses) directly to Core."""
        loop, entry = self._resolve_entry("respond", invocation_id, check_managing=True)
        entry.invocation.respond(responses)
        ts = _now_us()
        entry.updated_at = ts
        res = entry.invocation.result
        if res.state.status not in ("paused", "suspended"):
            return
        next_pv = entry.progress_version + 1
        entry.progress_version = next_pv
        if self._storage is None:
            return
        required_boundary_version = entry.boundary_version
        if (
            entry.save_tail is None or entry.save_tail.done()
        ) and entry.persisted_boundary_version != required_boundary_version:
            return

        update: InvocationUpdate | None = None
        encode_error: Exception | None = None
        try:
            update = InvocationUpdate(
                updated_at=ts,
                suspensions=encode_suspensions(res.state.suspensions, self._codec),
                progress_version=next_pv,
            )
        except Exception as exc:  # noqa: BLE001 - accepted response must not be masked.
            encode_error = exc

        save_task = self._enqueue_ordered_save(
            loop,
            entry,
            operation="respond",
            update=update,
            encode_error=encode_error,
            target_progress_version=next_pv,
            required_boundary_version=required_boundary_version,
        )
        if save_task is not None and not save_task.done():
            await asyncio.shield(save_task)

    async def pause(self, invocation_id: str) -> InvocationResult:
        """Delegate invocation.pause() directly to Core."""
        loop, entry = self._resolve_entry("pause", invocation_id, check_managing=True)
        return await self._execute_boundary_op(
            loop,
            entry,
            entry.invocation.pause(),
            starts_drive=False,
            can_join=True,
        )

    async def cancel(self, invocation_id: str) -> InvocationResult:
        """Delegate invocation.cancel() directly to Core."""
        loop, entry = self._resolve_entry("cancel", invocation_id, check_managing=True)
        return await self._execute_boundary_op(
            loop,
            entry,
            entry.invocation.cancel(),
            starts_drive=False,
            can_join=True,
        )

    async def _execute_boundary_op(
        self,
        loop: asyncio.AbstractEventLoop,
        entry: _InvocationEntry,
        coro: Awaitable[InvocationResult],
        *,
        starts_drive: bool,
        can_join: bool,
    ) -> InvocationResult:
        entry.updated_at = _now_us()
        pre_terminal = entry.invocation.result.state.status in _TERMINAL_STATUSES
        joined_session = entry.active_session if can_join else None
        own_session: _DriveSession | None = None
        if starts_drive and entry.active_session is None and not pre_terminal:
            own_session = _DriveSession(done=loop.create_future())
            entry.active_session = own_session

        try:
            result = await coro
        except BaseException as exc:
            if own_session is not None and entry.active_session is own_session:
                entry.active_session = None
            target_session = own_session or joined_session
            if self._invocations.get(entry.invocation.id) is not entry:
                if own_session is not None and not own_session.done.done():
                    own_session.done.set_result(None)
                raise
            if target_session is not None and target_session.captured:
                current_task = asyncio.current_task()
                caller_cancelled = (
                    isinstance(exc, asyncio.CancelledError)
                    and current_task is not None
                    and current_task.cancelling() > 0
                )
                if not caller_cancelled and not target_session.done.done():
                    await asyncio.shield(target_session.done)
                raise
            res = entry.invocation.result
            if not pre_terminal and res.state.status in _TERMINAL_STATUSES:
                if target_session is not None:
                    wait_fut = self._settle_session_boundary(
                        loop, entry, target_session, res
                    )
                    if wait_fut is not None:
                        await asyncio.shield(wait_fut)
                else:
                    save_task = self._capture_new_boundary(loop, entry, res)
                    if save_task is not None and not save_task.done():
                        await asyncio.shield(save_task)
            else:
                if own_session is not None and not own_session.done.done():
                    own_session.done.set_result(None)
                entry.updated_at = _now_us()
            raise

        target_session = own_session or joined_session
        if self._invocations.get(entry.invocation.id) is not entry:
            if target_session is not None and not target_session.done.done():
                target_session.done.set_result(None)
            return result
        if target_session is not None:
            wait_fut = self._settle_session_boundary(
                loop, entry, target_session, result
            )
            if wait_fut is not None:
                await asyncio.shield(wait_fut)
            return result

        save_task = self._capture_new_boundary(loop, entry, result)
        if save_task is not None and not save_task.done():
            await asyncio.shield(save_task)
        return result

    def _settle_session_boundary(
        self,
        loop: asyncio.AbstractEventLoop,
        entry: _InvocationEntry,
        session: _DriveSession,
        result: InvocationResult,
    ) -> asyncio.Future[None] | None:
        if entry.active_session is session:
            entry.active_session = None
        if not session.captured:
            session.captured = True
            save_task = self._capture_new_boundary(loop, entry, result)
            self._bind_future_to_task(session.done, save_task)
        return None if session.done.done() else session.done

    @staticmethod
    def _bind_future_to_task(
        done: asyncio.Future[None],
        task: asyncio.Task[None] | None,
    ) -> None:
        if task is None or task.done():
            if not done.done():
                done.set_result(None)
            return
        task.add_done_callback(
            lambda _: done.set_result(None) if not done.done() else None
        )

    def _capture_new_boundary(
        self,
        loop: asyncio.AbstractEventLoop,
        entry: _InvocationEntry,
        result: InvocationResult,
    ) -> asyncio.Task[None] | None:
        ts = _now_us()
        entry.updated_at = ts
        next_pv = entry.progress_version + 1
        entry.progress_version = next_pv
        entry.boundary_version = next_pv
        if self._storage is None:
            return None

        update: InvocationUpdate | None = None
        encode_error: Exception | None = None
        try:
            update = InvocationUpdate.from_result(
                result,
                updated_at=ts,
                storage_options=entry.storage_options,
                codec=self._codec,
                progress_version=next_pv,
            )
        except Exception as exc:  # noqa: BLE001 - business boundary must not be masked.
            encode_error = exc

        return self._enqueue_ordered_save(
            loop,
            entry,
            operation="boundary",
            update=update,
            encode_error=encode_error,
            target_progress_version=next_pv,
        )

    def _enqueue_ordered_save(
        self,
        loop: asyncio.AbstractEventLoop,
        entry: _InvocationEntry,
        *,
        operation: SaveOperation,
        update: InvocationUpdate | None,
        encode_error: Exception | None,
        target_progress_version: int,
        required_boundary_version: int | None = None,
    ) -> asyncio.Task[None] | None:
        seq = entry.save_seq + 1
        entry.save_seq = seq
        prev_tail = entry.save_tail

        async def _run_ordered_save() -> None:
            if prev_tail is not None and not prev_tail.done():
                await prev_tail
            if (
                required_boundary_version is not None
                and entry.persisted_boundary_version != required_boundary_version
            ):
                return
            if encode_error is not None:
                self._record_save_error(
                    entry, operation, "encode", encode_error, seq=seq
                )
                return
            assert update is not None and self._storage is not None
            try:
                await self._storage.update_invocation(entry.invocation.id, update)
            except Exception as exc:  # noqa: BLE001 - save failure reported, not raised.
                self._record_save_error(entry, operation, "storage", exc, seq=seq)
            else:
                entry.persisted_progress_version = target_progress_version
                if operation == "boundary":
                    entry.persisted_boundary_version = target_progress_version
                    if entry.error_seq < seq:
                        entry.last_save_error = None

        coro = _run_ordered_save()
        try:
            task = loop.create_task(
                coro,
                name=f"autoagent-host:save:{entry.invocation.id}",
            )
        except Exception as exc:  # noqa: BLE001 - scheduling failure must not mask result.
            coro.close()
            stage: SaveStage = "encode" if encode_error is not None else "storage"
            reported = encode_error if encode_error is not None else exc
            self._record_save_error(entry, operation, stage, reported, seq=seq)
            return None

        entry.save_tail = task
        task.add_done_callback(
            lambda done: (
                setattr(entry, "save_tail", None) if entry.save_tail is done else None
            )
        )
        return task

    @staticmethod
    def _record_save_error(
        entry: _InvocationEntry,
        operation: SaveOperation,
        stage: SaveStage,
        exc: BaseException,
        *,
        seq: int,
    ) -> None:
        error_type = type(exc).__qualname__
        message = _format_save_error_summary(operation, stage, error_type)
        if seq >= entry.error_seq:
            entry.error_seq = seq
            entry.last_save_error = InvocationSaveError(
                operation=operation,
                timestamp=_now_us(),
                error_type=error_type,
                message=message,
            )
        _logger.warning(
            "Invocation %s persistence failure [operation=%s stage=%s error_type=%s]",
            entry.invocation.id,
            operation,
            stage,
            error_type,
            extra={
                "invocation_id": entry.invocation.id,
                "workflow_id": entry.workflow_id,
                "workflow_version": entry.workflow_version,
                "save_operation": operation,
                "save_stage": stage,
                "error_type": error_type,
            },
        )

    def _project_invocation_data(self, record: InvocationRecord) -> InvocationDataView:
        input_val, input_state = _project_saved_field(record.input, self._codec)
        outputs_val, outputs_state = _project_saved_field(record.outputs, self._codec)
        context_val, context_state = _project_saved_field(record.context, self._codec)
        suspensions = tuple(
            SuspensionInfo(
                id=item.id,
                request=_clone_data(self._codec.json_view(item.request)),
            )
            for item in record.suspensions
        )
        return InvocationDataView(
            status=record.status,
            updated_at=record.updated_at,
            entry=record.entry,
            storage_options=record.storage_options,
            input=input_val,
            input_state=input_state,
            outputs=outputs_val,
            outputs_state=outputs_state,
            context=context_val,
            context_state=context_state,
            suspensions=suspensions,
            errors=tuple(record.errors),
        )

    async def get_invocation(
        self,
        invocation_id: str,
        *,
        include_data: bool = False,
    ) -> InvocationDetail:
        """Return unified current/historical detail for one invocation."""
        self._require_running("get_invocation")
        if type(include_data) is not bool:
            raise TypeError("include_data must be a bool.")

        entry = self._invocations.get(invocation_id)
        if entry is not None:
            self._settle_done_drive(entry)
            if not include_data or self._storage is None:
                return entry.to_detail(data=None)
            inv_id = entry.invocation.id
        else:
            if (
                self._storage is None
                or not isinstance(invocation_id, str)
                or not invocation_id.strip()
            ):
                raise InvocationNotFoundError(invocation_id)
            inv_id = _key_str(invocation_id)

        assert self._storage is not None
        record = await self._storage.get_invocation(inv_id)
        self._require_running("get_invocation")
        data_view = (
            self._project_invocation_data(record)
            if include_data and record is not None
            else None
        )

        current_entry = self._invocations.get(inv_id)
        if current_entry is not None:
            self._settle_done_drive(current_entry)
            return current_entry.to_detail(data=data_view)

        if record is None:
            raise InvocationNotFoundError(inv_id)
        summary = record.to_summary()
        return InvocationDetail(
            invocation_id=summary.invocation_id,
            workflow_id=summary.workflow_id,
            workflow_version=summary.workflow_version,
            status=summary.status,
            has_active_drive=False,
            suspension_count=summary.suspension_count,
            error_count=summary.error_count,
            created_at=summary.created_at,
            updated_at=summary.updated_at,
            resident=False,
            last_save_error=None,
            data=data_view,
        )

    def _next_resident_info(
        self,
        *,
        workflow_id: str | None,
        before_key: tuple[int, str] | None,
    ) -> tuple[tuple[int, str], InvocationInfo] | None:
        end_idx = (
            len(self._invocation_order)
            if before_key is None
            else bisect.bisect_left(self._invocation_order, before_key)
        )
        for idx in range(end_idx - 1, -1, -1):
            key = self._invocation_order[idx]
            entry = self._invocations[key[1]]
            if workflow_id is not None and entry.workflow_id != workflow_id:
                continue
            self._settle_done_drive(entry)
            return key, entry.to_info()
        return None

    async def list_invocations(
        self,
        *,
        workflow_id: str | None = None,
        status: InvocationStatus | None = None,
        resident: bool | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[InvocationInfo]:
        """List merged resident and historical invocation summaries in descending creation order."""
        self._require_running("list_invocations")
        _require_int(limit, "limit", min_value=1)
        wf_filter = (
            None
            if workflow_id is None
            else _require_non_empty_str(
                _key_str(workflow_id) if isinstance(workflow_id, str) else workflow_id,
                "workflow_id",
            )
        )
        if status is not None and type(status) is not str:
            raise ValueError("status must be a string or None.")
        if resident is not None and type(resident) is not bool:
            raise TypeError("resident must be a bool or None.")

        cursor_key: tuple[int, str] | None = None
        resume_sc: str | None = None
        if cursor is not None:
            values = _decode_cursor(cursor, "host_inv")
            if (
                len(values) != 6
                or type(values[0]) is not int
                or type(values[1]) is not str
                or not values[1].strip()
                or (values[2] is not None and type(values[2]) is not str)
                or (values[3] is not None and type(values[3]) is not str)
                or (values[4] is not None and type(values[4]) is not bool)
                or (values[5] is not None and type(values[5]) is not str)
            ):
                raise InvalidCursorError("Invalid Host invocation pagination cursor.")
            if values[2] != wf_filter or values[3] != status or values[4] != resident:
                raise InvalidCursorError(
                    "Pagination cursor does not match current list_invocations filters."
                )
            cursor_key = (values[0], values[1])
            resume_sc = values[5]

        last_key: tuple[int, str] | None = cursor_key
        storage = self._storage if resident is not True else None
        exclude_resident = resident is False
        s_buf: list[tuple[tuple[int, str], InvocationSummary]] = []
        s_idx = 0
        s_page_req_cursor: str | None = resume_sc
        next_sc: str | None = resume_sc
        s_exhausted = storage is None

        async def peek_storage() -> tuple[tuple[int, str], InvocationSummary] | None:
            nonlocal s_buf, s_idx, s_page_req_cursor, next_sc, s_exhausted
            assert storage is not None or s_exhausted
            while True:
                while s_idx < len(s_buf):
                    s_key, s_sum = s_buf[s_idx]
                    if (last_key is not None and s_key >= last_key) or (
                        exclude_resident and s_sum.invocation_id in self._invocations
                    ):
                        s_idx += 1
                        continue
                    return s_key, s_sum
                if s_exhausted:
                    return None
                req_cursor = next_sc
                assert storage is not None
                page = await storage.list_invocations(
                    workflow_id=wf_filter,
                    status=status,
                    limit=limit,
                    cursor=req_cursor,
                )
                self._require_running("list_invocations")
                s_page_req_cursor = req_cursor
                s_buf = [
                    ((item.created_at, item.invocation_id), item) for item in page.items
                ]
                s_idx = 0
                next_sc = page.next_cursor
                if next_sc is None or not page.items:
                    s_exhausted = True

        async def pull_next_matching() -> InvocationInfo | None:
            nonlocal last_key, s_idx
            while True:
                s_head = await peek_storage()
                r_head = (
                    None
                    if resident is False
                    else self._next_resident_info(
                        workflow_id=wf_filter,
                        before_key=last_key,
                    )
                )
                if r_head is not None and (s_head is None or r_head[0] > s_head[0]):
                    candidate = r_head[1]
                    last_key = r_head[0]
                elif (
                    r_head is not None and s_head is not None and r_head[0] == s_head[0]
                ):
                    candidate = r_head[1]
                    last_key = r_head[0]
                    s_idx += 1
                elif s_head is not None:
                    s_idx += 1
                    last_key = s_head[0]
                    if s_head[1].invocation_id in self._invocations:
                        continue
                    candidate = _summary_to_invocation_info(s_head[1])
                else:
                    return None

                if status is None or candidate.status == status:
                    return candidate

        items: list[InvocationInfo] = []
        saved_sc: str | None = resume_sc
        has_more = False
        while len(items) < limit:
            matched = await pull_next_matching()
            if matched is None:
                break
            items.append(matched)
            if len(items) == limit:
                saved_sc = s_page_req_cursor if s_idx < len(s_buf) else next_sc
                next_res = (
                    None
                    if resident is False
                    else self._next_resident_info(
                        workflow_id=wf_filter,
                        before_key=last_key,
                    )
                )
                if (status is None and next_res is not None) or (
                    await pull_next_matching()
                ) is not None:
                    has_more = True
                break

        if not has_more:
            return Page(items=items, next_cursor=None)

        last = items[-1]
        next_cursor = _encode_cursor(
            "host_inv",
            [
                last.created_at,
                last.invocation_id,
                wf_filter,
                status,
                resident,
                saved_sc,
            ],
        )
        return Page(items=items, next_cursor=next_cursor)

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
        outcome = entry.drive_outcomes.get(task)
        if outcome is not None:
            if exc is not None and outcome.error is None:
                outcome.error = exc
                outcome.traceback = exc.__traceback__
            if outcome.save_done is not None and not outcome.save_done.done():
                outcome.save_done.add_done_callback(
                    lambda _: entry.drive_outcomes.pop(task, None)
                )
            else:
                task.get_loop().call_soon(entry.drive_outcomes.pop, task, None)
        if entry.drive_task is not task:
            return
        entry.drive_task = None
        if exc is not None:
            entry.last_drive_error = exc
            entry.last_drive_traceback = exc.__traceback__
        if outcome is None or not outcome.boundary_captured:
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
        check_managing: bool = False,
    ) -> tuple[asyncio.AbstractEventLoop, _InvocationEntry]:
        loop = self._require_running(operation)
        entry = self._invocations.get(invocation_id)
        if entry is None:
            raise InvocationNotFoundError(invocation_id)
        if settle:
            self._settle_done_drive(entry)
        if check_managing and entry.managing:
            raise InvocationControlError(
                f"Cannot {operation} while checkpoint or unload is in progress."
            )
        return loop, entry
