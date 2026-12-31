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

from .codec import Codec, DefaultCodec
from .errors import (
    AmbiguousWorkflowVersionError,
    HostStateError,
    InvalidCursorError,
    InvocationAlreadyExistsError,
    InvocationNotFoundError,
    WorkflowNotFoundError,
)
from .records import Page, WorkflowRecord, WorkflowSummary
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

                if status == "cancelling":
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

        local_keys = self._registry.keys_snapshot()
        local_items = (
            []
            if runnable is False
            else self._registry.list_infos(workflow_id=wf_filter, after_key=cursor_key)
        )
        l_idx = 0

        storage = self._storage if runnable is not True else None
        s_buf: list[tuple[tuple[str, str], WorkflowSummary]] = []
        s_idx = 0
        next_sc: str | None = resume_sc
        s_exhausted = storage is None
        sc_checkpoints: list[tuple[tuple[str, str], str]] = []

        async def peek_storage() -> tuple[tuple[str, str], WorkflowSummary] | None:
            nonlocal s_buf, s_idx, next_sc, s_exhausted
            assert storage is not None or s_exhausted
            while True:
                while s_idx < len(s_buf):
                    s_key, s_sum = s_buf[s_idx]
                    if (cursor_key is not None and s_key <= cursor_key) or (
                        s_key in local_keys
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
                s_buf = [
                    ((item.workflow_id, item.version), item) for item in page.items
                ]
                s_idx = 0
                next_sc = page.next_cursor
                if page.items and next_sc is not None:
                    end_item = page.items[-1]
                    sc_checkpoints.append(
                        ((end_item.workflow_id, end_item.version), next_sc)
                    )
                if next_sc is None or not page.items:
                    s_exhausted = True

        items: list[WorkflowInfo] = []
        has_more = False
        while True:
            if len(items) == limit:
                if l_idx < len(local_items) or (await peek_storage()) is not None:
                    has_more = True
                break

            s_head = await peek_storage()
            if l_idx < len(local_items) and (
                s_head is None or local_items[l_idx][0] < s_head[0]
            ):
                items.append(local_items[l_idx][1])
                l_idx += 1
            elif s_head is not None:
                items.append(_summary_to_workflow_info(s_head[1]))
                s_idx += 1
            else:
                break

        if not has_more:
            return Page(items=items, next_cursor=None)

        last_key = (items[-1].workflow_id, items[-1].version)
        saved_sc = resume_sc
        for end_key, sc_token in sc_checkpoints:
            if end_key <= last_key:
                saved_sc = sc_token
            else:
                break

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
    ) -> str:
        """Create and register a new Invocation, returning its invocation_id."""
        self._require_running("create_invocation")
        if isinstance(invocation_id, str) and invocation_id in self._invocations:
            raise InvocationAlreadyExistsError(invocation_id)

        ir, resolved_version = self._registry.resolve_ir(workflow_id, version)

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
        entry.updated_at = _now_us()
        try:
            return await entry.invocation.run()
        finally:
            entry.updated_at = _now_us()

    async def resume(
        self,
        invocation_id: str,
        responses: Mapping[SuspensionID, Any],
    ) -> InvocationResult:
        """Delegate atomic invocation.resume(responses) directly to Core."""
        _, entry = self._resolve_entry("resume", invocation_id)
        entry.updated_at = _now_us()
        try:
            return await entry.invocation.resume(responses)
        finally:
            entry.updated_at = _now_us()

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
        entry.updated_at = _now_us()
        try:
            return await entry.invocation.pause()
        finally:
            entry.updated_at = _now_us()

    async def cancel(self, invocation_id: str) -> InvocationResult:
        """Delegate invocation.cancel() directly to Core."""
        _, entry = self._resolve_entry("cancel", invocation_id)
        entry.updated_at = _now_us()
        try:
            return await entry.invocation.cancel()
        finally:
            entry.updated_at = _now_us()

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
