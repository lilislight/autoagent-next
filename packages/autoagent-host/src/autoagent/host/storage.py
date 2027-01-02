"""Independent async Storage protocol and in-memory MemoryStorage implementation."""

from __future__ import annotations

import base64
import bisect
import copy
import json
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Protocol

from autoagent.core import (
    ErrorInfo,
    InvocationStatus,
    RuntimeEventTiming,
    SuspensionInfo,
)

from .errors import InvalidCursorError, StorageConflictError, StorageNotFoundError
from .records import (
    NOT_SAVED,
    UNSET,
    UNSPECIFIED,
    CheckpointRecord,
    CheckpointSummary,
    InvocationRecord,
    InvocationSummary,
    InvocationUpdate,
    Page,
    RuntimeEventRecord,
    UserEventRecord,
    WorkflowRecord,
    WorkflowSummary,
    _clone_timing,
)


class Storage(Protocol):
    """Independent full-async persistence protocol with 14 standard business methods."""

    # Workflow
    async def save_workflow(self, record: WorkflowRecord) -> None: ...

    async def get_workflow(
        self, workflow_id: str, version: str
    ) -> WorkflowRecord | None: ...

    async def list_workflows(
        self,
        *,
        workflow_id: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[WorkflowSummary]: ...

    # Invocation
    async def create_invocation(self, record: InvocationRecord) -> None: ...

    async def update_invocation(
        self, invocation_id: str, update: InvocationUpdate
    ) -> None: ...

    async def get_invocation(self, invocation_id: str) -> InvocationRecord | None: ...

    async def list_invocations(
        self,
        *,
        workflow_id: str | None = None,
        status: InvocationStatus | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[InvocationSummary]: ...

    # Checkpoint
    async def save_checkpoint(self, record: CheckpointRecord) -> None: ...

    async def get_checkpoint(self, checkpoint_id: str) -> CheckpointRecord | None: ...

    async def list_checkpoints(
        self,
        invocation_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[CheckpointSummary]: ...

    # RuntimeEvent
    async def append_runtime_events(
        self, events: Sequence[RuntimeEventRecord]
    ) -> None: ...

    async def list_runtime_events(
        self,
        invocation_id: str,
        *,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        limit: int = 100,
    ) -> list[RuntimeEventRecord]: ...

    # UserEvent
    async def append_user_events(self, events: Sequence[UserEventRecord]) -> None: ...

    async def list_user_events(
        self,
        invocation_id: str,
        *,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        limit: int = 100,
    ) -> list[UserEventRecord]: ...


# ---------------------------------------------------------------------------
# Internal helpers (isolation, validation, cursors)
# ---------------------------------------------------------------------------


def _require_non_empty_str(value: Any, name: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{name} must be a non-empty string.")
    return value


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an int.")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}.")
    return value


def _clone_data(value: Any) -> Any:
    """Detach nested mutable payloads without re-encoding to JSON strings."""
    if value is None or value is NOT_SAVED or value is UNSET or value is UNSPECIFIED:
        return value
    val_type = type(value)
    if val_type in (bool, int, float, str, bytes):
        return value
    if val_type is dict or isinstance(value, MappingProxyType):
        return {_clone_data(k): _clone_data(v) for k, v in value.items()}
    if val_type is list:
        return [_clone_data(item) for item in value]
    if val_type is tuple:
        return tuple(_clone_data(item) for item in value)
    if val_type is set:
        return {_clone_data(item) for item in value}
    if val_type is frozenset:
        return frozenset(_clone_data(item) for item in value)
    if val_type is SuspensionInfo:
        return SuspensionInfo(id=value.id, request=_clone_data(value.request))
    if val_type is ErrorInfo:
        return value
    if val_type is RuntimeEventTiming:
        return _clone_timing(value)
    return copy.deepcopy(value)


def _clone_workflow(record: WorkflowRecord) -> WorkflowRecord:
    return WorkflowRecord(
        workflow_id=record.workflow_id,
        version=record.version,
        metadata=_clone_data(record.metadata),
        created_at=record.created_at,
    )


def _clone_invocation(record: InvocationRecord) -> InvocationRecord:
    return InvocationRecord(
        invocation_id=record.invocation_id,
        workflow_id=record.workflow_id,
        workflow_version=record.workflow_version,
        status=record.status,
        created_at=record.created_at,
        updated_at=record.updated_at,
        entry=record.entry,
        storage_options=record.storage_options,
        input=_clone_data(record.input),
        outputs=_clone_data(record.outputs),
        context=_clone_data(record.context),
        suspensions=tuple(_clone_data(item) for item in record.suspensions),
        errors=tuple(record.errors),
        progress_version=record.progress_version,
    )


def _clone_checkpoint(record: CheckpointRecord) -> CheckpointRecord:
    return CheckpointRecord(
        checkpoint_id=record.checkpoint_id,
        invocation_id=record.invocation_id,
        workflow_id=record.workflow_id,
        workflow_version=record.workflow_version,
        status=record.status,
        checkpoint=_clone_data(record.checkpoint),
        created_at=record.created_at,
        progress_version=record.progress_version,
    )


def _clone_runtime_event(record: RuntimeEventRecord) -> RuntimeEventRecord:
    return RuntimeEventRecord(
        invocation_id=record.invocation_id,
        sequence=record.sequence,
        event_type=record.event_type,
        timestamp=record.timestamp,
        timing=_clone_timing(record.timing),
        payload=_clone_data(record.payload),
        has_data=record.has_data,
        data=_clone_data(record.data) if record.has_data else None,
    )


def _clone_user_event(record: UserEventRecord) -> UserEventRecord:
    return UserEventRecord(
        invocation_id=record.invocation_id,
        sequence=record.sequence,
        timestamp=record.timestamp,
        type=record.type,
        data=_clone_data(record.data),
        persist=record.persist,
    )


def _encode_cursor(kind: str, values: list[Any]) -> str:
    raw = json.dumps({"k": kind, "v": values}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str, expected_kind: str) -> list[Any]:
    if type(cursor) is not str or not cursor:
        raise InvalidCursorError("Cursor must be a non-empty string.")
    try:
        decoded_bytes = base64.urlsafe_b64decode(cursor.encode("ascii"))
        payload = json.loads(decoded_bytes.decode("utf-8"))
    except Exception as exc:
        raise InvalidCursorError("Malformed pagination cursor.") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("k") != expected_kind
        or not isinstance(payload.get("v"), list)
    ):
        raise InvalidCursorError(f"Invalid pagination cursor for {expected_kind!r}.")
    return payload["v"]


# ---------------------------------------------------------------------------
# MemoryStorage
# ---------------------------------------------------------------------------


class MemoryStorage:
    """In-memory implementation of the Storage protocol with full read/write isolation."""

    def __init__(self) -> None:
        self._workflows: dict[tuple[str, str], WorkflowRecord] = {}
        self._workflow_keys: list[tuple[str, str]] = []

        self._invocations: dict[str, InvocationRecord] = {}
        self._invocation_order: list[tuple[int, str]] = []

        self._checkpoints: dict[str, CheckpointRecord] = {}
        self._checkpoints_by_inv: dict[str, list[tuple[int, str]]] = {}

        self._runtime_events: dict[str, tuple[list[int], list[RuntimeEventRecord]]] = {}
        self._user_events: dict[str, tuple[list[int], list[UserEventRecord]]] = {}

    # ------------------------------------------------------------------
    # Workflow
    # ------------------------------------------------------------------

    async def save_workflow(self, record: WorkflowRecord) -> None:
        if not isinstance(record, WorkflowRecord):
            raise TypeError("record must be a WorkflowRecord.")
        wf_id = _require_non_empty_str(record.workflow_id, "workflow_id")
        version = _require_non_empty_str(record.version, "version")
        _require_int(record.created_at, "created_at")
        if not isinstance(record.metadata, Mapping):
            raise TypeError("WorkflowRecord.metadata must be a mapping.")
        if "workflow_id" in record.metadata and record.metadata["workflow_id"] != wf_id:
            raise ValueError("WorkflowRecord.metadata['workflow_id'] does not match.")
        if "version" in record.metadata and record.metadata["version"] != version:
            raise ValueError("WorkflowRecord.metadata['version'] does not match.")

        key = (wf_id, version)
        existing = self._workflows.get(key)
        cloned = _clone_workflow(record)
        if existing is not None:
            if existing.metadata == cloned.metadata:
                return
            raise StorageConflictError(
                f"Workflow ({wf_id!r}, {version!r}) already exists with conflicting metadata."
            )
        self._workflows[key] = cloned
        bisect.insort(self._workflow_keys, key)

    async def get_workflow(
        self, workflow_id: str, version: str
    ) -> WorkflowRecord | None:
        _require_non_empty_str(workflow_id, "workflow_id")
        _require_non_empty_str(version, "version")
        stored = self._workflows.get((workflow_id, version))
        return None if stored is None else _clone_workflow(stored)

    async def list_workflows(
        self,
        *,
        workflow_id: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[WorkflowSummary]:
        _require_int(limit, "limit", min_value=1)
        if workflow_id is not None:
            _require_non_empty_str(workflow_id, "workflow_id")

        start_idx = 0
        if cursor is not None:
            values = _decode_cursor(cursor, "wf")
            if (
                len(values) != 2
                or type(values[0]) is not str
                or type(values[1]) is not str
            ):
                raise InvalidCursorError("Invalid workflow cursor key.")
            cursor_key = (values[0], values[1])
            start_idx = bisect.bisect_right(self._workflow_keys, cursor_key)

        items: list[WorkflowSummary] = []
        has_more = False
        for idx in range(start_idx, len(self._workflow_keys)):
            key = self._workflow_keys[idx]
            if workflow_id is not None and key[0] != workflow_id:
                if key[0] > workflow_id:
                    break
                continue
            if len(items) == limit:
                has_more = True
                break
            items.append(self._workflows[key].to_summary())

        next_cursor = (
            _encode_cursor("wf", [items[-1].workflow_id, items[-1].version])
            if has_more
            else None
        )
        return Page(items=items, next_cursor=next_cursor)

    # ------------------------------------------------------------------
    # Invocation
    # ------------------------------------------------------------------

    async def create_invocation(self, record: InvocationRecord) -> None:
        if not isinstance(record, InvocationRecord):
            raise TypeError("record must be an InvocationRecord.")
        inv_id = _require_non_empty_str(record.invocation_id, "invocation_id")
        _require_non_empty_str(record.workflow_id, "workflow_id")
        _require_non_empty_str(record.workflow_version, "workflow_version")
        _require_int(record.created_at, "created_at")
        _require_int(record.updated_at, "updated_at")
        _require_int(record.progress_version, "progress_version", min_value=0)
        if inv_id in self._invocations:
            raise StorageConflictError(f"Invocation {inv_id!r} already exists.")

        cloned = _clone_invocation(record)
        self._invocations[inv_id] = cloned
        bisect.insort(self._invocation_order, (cloned.created_at, inv_id))

    async def update_invocation(
        self, invocation_id: str, update: InvocationUpdate
    ) -> None:
        inv_id = _require_non_empty_str(invocation_id, "invocation_id")
        if not isinstance(update, InvocationUpdate):
            raise TypeError("update must be an InvocationUpdate.")
        existing = self._invocations.get(inv_id)
        if existing is None:
            raise StorageNotFoundError(f"Invocation {inv_id!r} was not found.")

        status = existing.status if update.status is UNSPECIFIED else update.status
        if update.updated_at is UNSPECIFIED:
            updated_at = existing.updated_at
        else:
            updated_at = _require_int(update.updated_at, "updated_at")

        new_input = (
            existing.input if update.input is UNSPECIFIED else _clone_data(update.input)
        )
        new_outputs = (
            existing.outputs
            if update.outputs is UNSPECIFIED
            else _clone_data(update.outputs)
        )
        new_context = (
            existing.context
            if update.context is UNSPECIFIED
            else _clone_data(update.context)
        )
        if update.suspensions is UNSPECIFIED:
            new_suspensions = existing.suspensions
        else:
            new_suspensions = tuple(_clone_data(item) for item in update.suspensions)
        if update.errors is UNSPECIFIED:
            new_errors = existing.errors
        else:
            new_errors = tuple(update.errors)
        if update.progress_version is UNSPECIFIED:
            new_progress_version = existing.progress_version
        else:
            new_progress_version = _require_int(
                update.progress_version, "progress_version", min_value=0
            )

        self._invocations[inv_id] = InvocationRecord(
            invocation_id=existing.invocation_id,
            workflow_id=existing.workflow_id,
            workflow_version=existing.workflow_version,
            status=status,
            created_at=existing.created_at,
            updated_at=updated_at,
            entry=existing.entry,
            storage_options=existing.storage_options,
            input=new_input,
            outputs=new_outputs,
            context=new_context,
            suspensions=new_suspensions,
            errors=new_errors,
            progress_version=new_progress_version,
        )

    async def get_invocation(self, invocation_id: str) -> InvocationRecord | None:
        _require_non_empty_str(invocation_id, "invocation_id")
        stored = self._invocations.get(invocation_id)
        return None if stored is None else _clone_invocation(stored)

    async def list_invocations(
        self,
        *,
        workflow_id: str | None = None,
        status: InvocationStatus | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[InvocationSummary]:
        _require_int(limit, "limit", min_value=1)
        if workflow_id is not None:
            _require_non_empty_str(workflow_id, "workflow_id")

        end_idx = len(self._invocation_order)
        if cursor is not None:
            values = _decode_cursor(cursor, "inv")
            if (
                len(values) != 2
                or type(values[0]) is not int
                or type(values[1]) is not str
            ):
                raise InvalidCursorError("Invalid invocation cursor key.")
            cursor_key = (values[0], values[1])
            end_idx = bisect.bisect_left(self._invocation_order, cursor_key)

        items: list[InvocationSummary] = []
        has_more = False
        for idx in range(end_idx - 1, -1, -1):
            _, inv_id = self._invocation_order[idx]
            record = self._invocations[inv_id]
            if workflow_id is not None and record.workflow_id != workflow_id:
                continue
            if status is not None and record.status != status:
                continue
            if len(items) == limit:
                has_more = True
                break
            items.append(record.to_summary())

        next_cursor = (
            _encode_cursor("inv", [items[-1].created_at, items[-1].invocation_id])
            if has_more
            else None
        )
        return Page(items=items, next_cursor=next_cursor)

    # ------------------------------------------------------------------
    # Checkpoint
    # ------------------------------------------------------------------

    async def save_checkpoint(self, record: CheckpointRecord) -> None:
        if not isinstance(record, CheckpointRecord):
            raise TypeError("record must be a CheckpointRecord.")
        cp_id = _require_non_empty_str(record.checkpoint_id, "checkpoint_id")
        inv_id = _require_non_empty_str(record.invocation_id, "invocation_id")
        _require_non_empty_str(record.workflow_id, "workflow_id")
        _require_non_empty_str(record.workflow_version, "workflow_version")
        _require_int(record.created_at, "created_at")
        _require_int(record.progress_version, "progress_version", min_value=0)
        if cp_id in self._checkpoints:
            raise StorageConflictError(f"Checkpoint {cp_id!r} already exists.")

        cloned = _clone_checkpoint(record)
        self._checkpoints[cp_id] = cloned
        order = self._checkpoints_by_inv.setdefault(inv_id, [])
        bisect.insort(order, (cloned.created_at, cp_id))

    async def get_checkpoint(self, checkpoint_id: str) -> CheckpointRecord | None:
        _require_non_empty_str(checkpoint_id, "checkpoint_id")
        stored = self._checkpoints.get(checkpoint_id)
        return None if stored is None else _clone_checkpoint(stored)

    async def list_checkpoints(
        self,
        invocation_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[CheckpointSummary]:
        inv_id = _require_non_empty_str(invocation_id, "invocation_id")
        _require_int(limit, "limit", min_value=1)

        order = self._checkpoints_by_inv.get(inv_id, ())
        end_idx = len(order)
        if cursor is not None:
            values = _decode_cursor(cursor, "cp")
            if (
                len(values) != 2
                or type(values[0]) is not int
                or type(values[1]) is not str
            ):
                raise InvalidCursorError("Invalid checkpoint cursor key.")
            cursor_key = (values[0], values[1])
            end_idx = bisect.bisect_left(order, cursor_key)

        items: list[CheckpointSummary] = []
        has_more = False
        for idx in range(end_idx - 1, -1, -1):
            _, cp_id = order[idx]
            if len(items) == limit:
                has_more = True
                break
            items.append(self._checkpoints[cp_id].to_summary())

        next_cursor = (
            _encode_cursor("cp", [items[-1].created_at, items[-1].checkpoint_id])
            if has_more
            else None
        )
        return Page(items=items, next_cursor=next_cursor)

    # ------------------------------------------------------------------
    # RuntimeEvent & UserEvent
    # ------------------------------------------------------------------

    async def append_runtime_events(self, events: Sequence[RuntimeEventRecord]) -> None:
        self._append_channel(
            events,
            channel=self._runtime_events,
            expected_type=RuntimeEventRecord,
            cloner=_clone_runtime_event,
            channel_name="runtime",
        )

    async def list_runtime_events(
        self,
        invocation_id: str,
        *,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        limit: int = 100,
    ) -> list[RuntimeEventRecord]:
        return self._list_channel(
            invocation_id,
            channel=self._runtime_events,
            cloner=_clone_runtime_event,
            after_sequence=after_sequence,
            before_sequence=before_sequence,
            limit=limit,
        )

    async def append_user_events(self, events: Sequence[UserEventRecord]) -> None:
        self._append_channel(
            events,
            channel=self._user_events,
            expected_type=UserEventRecord,
            cloner=_clone_user_event,
            channel_name="user",
        )

    async def list_user_events(
        self,
        invocation_id: str,
        *,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        limit: int = 100,
    ) -> list[UserEventRecord]:
        return self._list_channel(
            invocation_id,
            channel=self._user_events,
            cloner=_clone_user_event,
            after_sequence=after_sequence,
            before_sequence=before_sequence,
            limit=limit,
        )

    @staticmethod
    def _append_channel[E: (RuntimeEventRecord, UserEventRecord)](
        events: Sequence[E],
        *,
        channel: dict[str, tuple[list[int], list[E]]],
        expected_type: type[E],
        cloner: Any,
        channel_name: str,
    ) -> None:
        if not events:
            return

        # Phase 1: validate and clone entire batch atomically before mutating state.
        seen_keys: set[tuple[str, int]] = set()
        staged: list[E] = []
        for event in events:
            if not isinstance(event, expected_type):
                raise TypeError(
                    f"Expected {expected_type.__name__}, got {type(event).__name__}."
                )
            inv_id = _require_non_empty_str(event.invocation_id, "invocation_id")
            seq = _require_int(event.sequence, "sequence", min_value=0)
            _require_int(event.timestamp, "timestamp")
            key = (inv_id, seq)
            if key in seen_keys:
                raise StorageConflictError(
                    f"Duplicate {channel_name} event ({inv_id!r}, {seq}) within batch."
                )
            bucket = channel.get(inv_id)
            if bucket is not None:
                seqs, _ = bucket
                pos = bisect.bisect_left(seqs, seq)
                if pos < len(seqs) and seqs[pos] == seq:
                    raise StorageConflictError(
                        f"{channel_name.capitalize()} event ({inv_id!r}, {seq}) "
                        "already exists."
                    )
            seen_keys.add(key)
            staged.append(cloner(event))

        # Phase 2: commit all staged events.
        for event in staged:
            bucket = channel.get(event.invocation_id)
            if bucket is None:
                channel[event.invocation_id] = ([event.sequence], [event])
            else:
                seqs, records = bucket
                if not seqs or event.sequence > seqs[-1]:
                    seqs.append(event.sequence)
                    records.append(event)
                else:
                    pos = bisect.bisect_left(seqs, event.sequence)
                    seqs.insert(pos, event.sequence)
                    records.insert(pos, event)

    @staticmethod
    def _list_channel[E: (RuntimeEventRecord, UserEventRecord)](
        invocation_id: str,
        *,
        channel: dict[str, tuple[list[int], list[E]]],
        cloner: Any,
        after_sequence: int | None,
        before_sequence: int | None,
        limit: int,
    ) -> list[E]:
        inv_id = _require_non_empty_str(invocation_id, "invocation_id")
        _require_int(limit, "limit", min_value=1)
        if after_sequence is not None:
            _require_int(after_sequence, "after_sequence")
        if before_sequence is not None:
            _require_int(before_sequence, "before_sequence")

        bucket = channel.get(inv_id)
        if bucket is None:
            return []
        seqs, records = bucket
        lo = 0 if after_sequence is None else bisect.bisect_right(seqs, after_sequence)
        hi = (
            len(seqs)
            if before_sequence is None
            else bisect.bisect_left(seqs, before_sequence)
        )
        if lo >= hi:
            return []

        if after_sequence is None and before_sequence is not None:
            start = max(lo, hi - limit)
            window = records[start:hi]
        else:
            end = min(hi, lo + limit)
            window = records[lo:end]
        return [cloner(event) for event in window]
