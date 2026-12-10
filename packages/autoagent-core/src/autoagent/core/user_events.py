"""Node-level business messages and their mapper configuration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from .scheduler.models import ExecutionScope
from .values import JsonValue

UserEventPhase = Literal[
    "chunk", "call_output", "node_output", "suspended", "responded", "error"
]
UserEventHandler = Literal["entry", "continuation"]


@dataclass(frozen=True, slots=True)
class UserEventContext:
    """A read-only result and the identity of the work that produced it.

    For suspended and responded, call identity refers to the call that
    suspended. `continuation_name` is the pending target.
    """

    phase: UserEventPhase
    invocation_id: str
    node_id: str
    scope: ExecutionScope
    value: Any
    unit_index: int | None = None
    attempt: int | None = None
    segment_index: int | None = None
    handler: UserEventHandler | None = None
    handler_name: str | None = None
    suspension_id: str | None = None
    continuation_name: str | None = None
    request: JsonValue = None


@dataclass(frozen=True, slots=True)
class UserEventSpec:
    """A mapper's requested message. A None payload is valid."""

    kind: str
    payload: JsonValue


UserEventMapper = Callable[[UserEventContext], UserEventSpec | None]


@dataclass(frozen=True, slots=True)
class UserEvents:
    """Map the selected phases of a Node to business messages."""

    chunk: UserEventMapper | None = None
    call_output: UserEventMapper | None = None
    node_output: UserEventMapper | None = None
    suspended: UserEventMapper | None = None
    responded: UserEventMapper | None = None
    error: UserEventMapper | None = None


@dataclass(frozen=True, slots=True)
class UserEvent:
    """An owned business message. Timestamp is Unix epoch microseconds."""

    invocation_id: str
    sequence: int
    timestamp: int
    kind: str
    payload: JsonValue
    phase: UserEventPhase
    node_id: str
    scope: ExecutionScope
    unit_index: int | None = None
    attempt: int | None = None
    segment_index: int | None = None
    handler: UserEventHandler | None = None
    handler_name: str | None = None
    suspension_id: str | None = None
    continuation_name: str | None = None
