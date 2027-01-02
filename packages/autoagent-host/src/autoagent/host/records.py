"""Unified persistence Records, Summaries, StorageOptions, and field sentinels."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from time import time_ns
from typing import Any, Literal

from autoagent.core import (
    ErrorInfo,
    InvocationResult,
    InvocationStatus,
    RuntimeEvent,
    RuntimeEventTiming,
    RuntimeEventType,
    SuspensionInfo,
    UserEvent,
    WorkflowIR,
)

from .codec import Codec, DefaultCodec
from .metadata import extract_workflow_metadata, workflow_summary


def _now_us() -> int:
    return time_ns() // 1_000


def _validate_progress_version(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("progress_version must be a non-negative int.")
    return value


class _FieldSentinel(Enum):
    """Unique sentinel values distinguishing record states and update intent."""

    NOT_SAVED = "NOT_SAVED"
    UNSET = "UNSET"
    UNSPECIFIED = "UNSPECIFIED"

    def __repr__(self) -> str:
        return self.name


NOT_SAVED: Literal[_FieldSentinel.NOT_SAVED] = _FieldSentinel.NOT_SAVED
UNSET: Literal[_FieldSentinel.UNSET] = _FieldSentinel.UNSET
UNSPECIFIED: Literal[_FieldSentinel.UNSPECIFIED] = _FieldSentinel.UNSPECIFIED

type NotSavedType = Literal[_FieldSentinel.NOT_SAVED]
type UnsetType = Literal[_FieldSentinel.UNSET]
type UnspecifiedType = Literal[_FieldSentinel.UNSPECIFIED]


@dataclass(frozen=True, slots=True)
class StorageOptions:
    """Invocation-level persistence configuration (does not affect Checkpoints)."""

    save_input: bool = True
    save_outputs: bool = True
    save_context: bool = False
    save_runtime_events: bool = True
    save_user_events: bool = True

    def __post_init__(self) -> None:
        for name in (
            "save_input",
            "save_outputs",
            "save_context",
            "save_runtime_events",
            "save_user_events",
        ):
            if type(getattr(self, name)) is not bool:
                raise TypeError(f"StorageOptions.{name} must be a bool.")


def should_persist_user_event(event: UserEvent, options: StorageOptions) -> bool:
    """Return True if a Core UserEvent should be persisted under ``options``."""
    return options.save_user_events and event.persist


def _clone_timing(timing: RuntimeEventTiming | None) -> RuntimeEventTiming | None:
    if timing is None:
        return None
    conditions = (
        {k: _clone_timing(v) for k, v in timing.conditions.items()}  # type: ignore[misc]
        if timing.conditions
        else {}
    )
    return RuntimeEventTiming(
        elapsed_ns=timing.elapsed_ns,
        execution_ns=timing.execution_ns,
        queue_ns=timing.queue_ns,
        event_overhead_ns=timing.event_overhead_ns,
        backoff_ns=timing.backoff_ns,
        conditions=conditions,  # type: ignore[arg-type]
    )


def _encode_error_info(error: ErrorInfo, codec: Codec) -> ErrorInfo:
    """Return an ErrorInfo whose fields are guaranteed JSON-safe (degrading any invalid extras)."""
    raw_scope = error.scope
    safe_scope: tuple[tuple[str, int], ...] | None = None
    if raw_scope is not None:
        safe_scope = tuple(
            (str(region), int(iteration)) for region, iteration in raw_scope
        )
    return ErrorInfo(
        type=error.type
        if type(error.type) is str
        else str(codec.encode(error.type, strict=False)),
        message=(
            error.message
            if type(error.message) is str
            else str(codec.encode(error.message, strict=False))
        ),
        node_id=error.node_id,
        phase=error.phase,
        unit_index=error.unit_index,
        code=error.code,
        scope=safe_scope,
        edge_id=error.edge_id,
    )


def encode_suspensions(
    suspensions: Mapping[str, SuspensionInfo] | Sequence[SuspensionInfo],
    codec: Codec | None = None,
) -> tuple[SuspensionInfo, ...]:
    """Encode public SuspensionInfo requests via ``codec.encode(..., strict=False)``."""
    active_codec = DefaultCodec() if codec is None else codec
    items = suspensions.values() if isinstance(suspensions, Mapping) else suspensions
    return tuple(
        SuspensionInfo(
            id=item.id,
            request=active_codec.encode(item.request, strict=False),
        )
        for item in items
    )


def encode_errors(
    errors: Sequence[ErrorInfo],
    codec: Codec | None = None,
) -> tuple[ErrorInfo, ...]:
    """Normalize Core ErrorInfo entries for history storage."""
    active_codec = DefaultCodec() if codec is None else codec
    return tuple(_encode_error_info(err, active_codec) for err in errors)


# ---------------------------------------------------------------------------
# 1. WorkflowRecord & WorkflowSummary
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WorkflowSummary:
    """Lightweight summary of a persisted Workflow version (without full graph/schemas)."""

    workflow_id: str
    version: str
    failure_policy: str
    entry_node_ids: tuple[str, ...]
    exit_node_ids: tuple[str, ...]
    node_count: int
    edge_count: int
    loop_count: int
    group_count: int
    created_at: int


@dataclass(frozen=True, slots=True)
class WorkflowRecord:
    """Persisted static Metadata for one ``(workflow_id, version)`` definition."""

    workflow_id: str
    version: str
    metadata: dict[str, Any]
    created_at: int = field(default_factory=_now_us)

    @classmethod
    def from_ir(
        cls, ir: WorkflowIR, *, created_at: int | None = None
    ) -> WorkflowRecord:
        """Build a WorkflowRecord directly from a compiled Core WorkflowIR."""
        metadata = extract_workflow_metadata(ir)
        return cls(
            workflow_id=metadata["workflow_id"],
            version=metadata["version"],
            metadata=metadata,
            created_at=_now_us() if created_at is None else created_at,
        )

    def to_summary(self) -> WorkflowSummary:
        """Project a lightweight WorkflowSummary reusing Phase 1 metadata projection."""
        meta = self.metadata
        if all(
            key in meta
            for key in (
                "workflow_id",
                "version",
                "failure_policy",
                "entry_node_ids",
                "exit_node_ids",
                "nodes",
                "edges",
                "loop_regions",
                "groups",
            )
        ):
            projected = workflow_summary(meta, runnable=False)
            return WorkflowSummary(
                workflow_id=self.workflow_id,
                version=self.version,
                failure_policy=projected["failure_policy"],
                entry_node_ids=tuple(projected["entry_node_ids"]),
                exit_node_ids=tuple(projected["exit_node_ids"]),
                node_count=projected["node_count"],
                edge_count=projected["edge_count"],
                loop_count=projected["loop_count"],
                group_count=projected["group_count"],
                created_at=self.created_at,
            )
        return WorkflowSummary(
            workflow_id=self.workflow_id,
            version=self.version,
            failure_policy=str(meta.get("failure_policy", "fail_fast")),
            entry_node_ids=tuple(meta.get("entry_node_ids", ())),
            exit_node_ids=tuple(meta.get("exit_node_ids", ())),
            node_count=len(meta.get("nodes", ())),
            edge_count=len(meta.get("edges", ())),
            loop_count=len(meta.get("loop_regions", ())),
            group_count=len(meta.get("groups", ())),
            created_at=self.created_at,
        )


# ---------------------------------------------------------------------------
# 2. InvocationRecord, InvocationSummary & InvocationUpdate
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class InvocationSummary:
    """Lightweight summary for persisted Invocation list queries."""

    invocation_id: str
    workflow_id: str
    workflow_version: str
    status: InvocationStatus
    suspension_count: int
    error_count: int
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class InvocationRecord:
    """Unified persisted Invocation record combining metadata and latest boundary result.

    For ``input``, ``outputs``, and ``context``, four distinct states are preserved:
    - ``NOT_SAVED``: persistence disabled via ``StorageOptions``
    - ``UNSET``: original value absent (e.g. zero-argument Invocation input)
    - ``None``: explicit ``None`` value
    - any other JSON-compatible encoded payload: actual persisted value
    """

    invocation_id: str
    workflow_id: str
    workflow_version: str
    status: InvocationStatus
    created_at: int
    updated_at: int
    entry: str | None = None
    storage_options: StorageOptions = field(default_factory=StorageOptions)
    input: Any = UNSET
    outputs: Any = UNSET
    context: Any = NOT_SAVED
    suspensions: tuple[SuspensionInfo, ...] = ()
    errors: tuple[ErrorInfo, ...] = ()
    progress_version: int = 0

    @classmethod
    def from_result(
        cls,
        result: InvocationResult,
        *,
        workflow_id: str,
        workflow_version: str,
        created_at: int,
        updated_at: int | None = None,
        entry: str | None = None,
        input: Any = UNSET,
        storage_options: StorageOptions | None = None,
        codec: Codec | None = None,
        progress_version: int = 0,
    ) -> InvocationRecord:
        """Encode a Core InvocationResult into an InvocationRecord honoring StorageOptions."""
        _validate_progress_version(progress_version)
        options = StorageOptions() if storage_options is None else storage_options
        active_codec = DefaultCodec() if codec is None else codec

        if not options.save_input:
            stored_input: Any = NOT_SAVED
        elif input is UNSET or input is NOT_SAVED:
            stored_input = input
        else:
            stored_input = active_codec.encode(input, strict=False)

        if not options.save_outputs:
            stored_outputs: Any = NOT_SAVED
        else:
            stored_outputs = active_codec.encode(dict(result.outputs), strict=False)

        if not options.save_context:
            stored_context: Any = NOT_SAVED
        else:
            stored_context = active_codec.encode(dict(result.context), strict=False)

        return cls(
            invocation_id=result.invocation_id,
            workflow_id=workflow_id,
            workflow_version=workflow_version,
            status=result.state.status,
            created_at=created_at,
            updated_at=created_at if updated_at is None else updated_at,
            entry=entry,
            storage_options=options,
            input=stored_input,
            outputs=stored_outputs,
            context=stored_context,
            suspensions=encode_suspensions(result.state.suspensions, active_codec),
            errors=encode_errors(result.errors, active_codec),
            progress_version=progress_version,
        )

    def to_summary(self) -> InvocationSummary:
        """Project a lightweight InvocationSummary without business payloads."""
        return InvocationSummary(
            invocation_id=self.invocation_id,
            workflow_id=self.workflow_id,
            workflow_version=self.workflow_version,
            status=self.status,
            suspension_count=len(self.suspensions),
            error_count=len(self.errors),
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


@dataclass(frozen=True, slots=True)
class InvocationUpdate:
    """Partial update patch for an existing InvocationRecord.

    Fields left at ``UNSPECIFIED`` preserve their stored value; passing ``NOT_SAVED``,
    ``UNSET``, ``None``, ``()``, or an encoded value overwrites that field explicitly.
    """

    status: InvocationStatus | UnspecifiedType = UNSPECIFIED
    updated_at: int | UnspecifiedType = UNSPECIFIED
    input: Any = UNSPECIFIED
    outputs: Any = UNSPECIFIED
    context: Any = UNSPECIFIED
    suspensions: tuple[SuspensionInfo, ...] | UnspecifiedType = UNSPECIFIED
    errors: tuple[ErrorInfo, ...] | UnspecifiedType = UNSPECIFIED
    progress_version: int | UnspecifiedType = UNSPECIFIED

    @classmethod
    def from_result(
        cls,
        result: InvocationResult,
        *,
        updated_at: int | None = None,
        storage_options: StorageOptions | None = None,
        codec: Codec | None = None,
        progress_version: int | UnspecifiedType = UNSPECIFIED,
    ) -> InvocationUpdate:
        """Build a boundary update from a Core InvocationResult without re-sending input."""
        if progress_version is not UNSPECIFIED:
            _validate_progress_version(progress_version)
        options = StorageOptions() if storage_options is None else storage_options
        active_codec = DefaultCodec() if codec is None else codec

        stored_outputs: Any = (
            active_codec.encode(dict(result.outputs), strict=False)
            if options.save_outputs
            else NOT_SAVED
        )
        stored_context: Any = (
            active_codec.encode(dict(result.context), strict=False)
            if options.save_context
            else NOT_SAVED
        )
        return cls(
            status=result.state.status,
            updated_at=_now_us() if updated_at is None else updated_at,
            outputs=stored_outputs,
            context=stored_context,
            suspensions=encode_suspensions(result.state.suspensions, active_codec),
            errors=encode_errors(result.errors, active_codec),
            progress_version=progress_version,
        )


# ---------------------------------------------------------------------------
# 3. CheckpointRecord & CheckpointSummary
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CheckpointSummary:
    """Lightweight summary of a persisted Checkpoint (without snapshot payload)."""

    checkpoint_id: str
    invocation_id: str
    workflow_id: str
    workflow_version: str
    status: InvocationStatus
    created_at: int
    progress_version: int = 0


@dataclass(frozen=True, slots=True)
class CheckpointRecord:
    """Persisted strictly-encoded Core Checkpoint snapshot."""

    checkpoint_id: str
    invocation_id: str
    workflow_id: str
    workflow_version: str
    status: InvocationStatus
    checkpoint: Any
    created_at: int = field(default_factory=_now_us)
    progress_version: int = 0

    @classmethod
    def from_checkpoint(
        cls,
        checkpoint_id: str,
        checkpoint: Mapping[str, Any],
        *,
        codec: Codec | None = None,
        created_at: int | None = None,
        progress_version: int = 0,
    ) -> CheckpointRecord:
        """Strictly encode a native Core checkpoint dict into a CheckpointRecord."""
        _validate_progress_version(progress_version)
        active_codec = DefaultCodec() if codec is None else codec
        encoded = active_codec.encode(dict(checkpoint), strict=True)
        return cls(
            checkpoint_id=checkpoint_id,
            invocation_id=str(checkpoint["invocation_id"]),
            workflow_id=str(checkpoint["workflow_id"]),
            workflow_version=str(checkpoint["workflow_version"]),
            status=checkpoint["status"],
            checkpoint=encoded,
            created_at=_now_us() if created_at is None else created_at,
            progress_version=progress_version,
        )

    def to_summary(self) -> CheckpointSummary:
        """Project a lightweight CheckpointSummary without the snapshot body."""
        return CheckpointSummary(
            checkpoint_id=self.checkpoint_id,
            invocation_id=self.invocation_id,
            workflow_id=self.workflow_id,
            workflow_version=self.workflow_version,
            status=self.status,
            created_at=self.created_at,
            progress_version=self.progress_version,
        )


# ---------------------------------------------------------------------------
# 4. RuntimeEventRecord & 5. UserEventRecord
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RuntimeEventRecord:
    """Persisted RuntimeEvent preserving Core fields and independent sequence."""

    invocation_id: str
    sequence: int
    event_type: RuntimeEventType
    timestamp: int
    timing: RuntimeEventTiming | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    has_data: bool = False
    data: Any = None

    @classmethod
    def from_core(
        cls, event: RuntimeEvent, *, codec: Codec | None = None
    ) -> RuntimeEventRecord:
        """Encode a Core RuntimeEvent into a RuntimeEventRecord."""
        active_codec = DefaultCodec() if codec is None else codec
        return cls(
            invocation_id=event.invocation_id,
            sequence=event.sequence,
            event_type=event.event_type,
            timestamp=event.timestamp,
            timing=_clone_timing(event.timing),
            payload=active_codec.encode(dict(event.payload), strict=False),
            has_data=event.has_data,
            data=(
                active_codec.encode(event.data, strict=False)
                if event.has_data
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class UserEventRecord:
    """Persisted UserEvent preserving Core fields, independent sequence, and persist flag."""

    invocation_id: str
    sequence: int
    timestamp: int
    type: str
    data: Any = None
    persist: bool = True

    @classmethod
    def from_core(
        cls, event: UserEvent, *, codec: Codec | None = None
    ) -> UserEventRecord:
        """Encode a Core UserEvent into a UserEventRecord."""
        active_codec = DefaultCodec() if codec is None else codec
        return cls(
            invocation_id=event.invocation_id,
            sequence=event.sequence,
            timestamp=event.timestamp,
            type=event.type,
            data=active_codec.encode(event.data, strict=False),
            persist=event.persist,
        )


# ---------------------------------------------------------------------------
# Pagination container
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Page[T]:
    """Cursor-paginated query result page."""

    items: list[T]
    next_cursor: str | None = None
