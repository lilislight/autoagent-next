"""Node-level business messages and their mapper configuration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from .codec import _DEFAULT_CODEC, Codec
from .errors import ErrorInfo, SerializationError
from .scheduler.models import ExecutionScope, LoopIteration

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
    request: Any = None


@dataclass(frozen=True, slots=True)
class UserEventSpec:
    """A mapper's requested message. None is valid data."""

    type: str
    data: Any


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
    """A business message. Timestamp is Unix epoch microseconds."""

    invocation_id: str
    sequence: int
    timestamp: int
    type: str
    data: Any

    def to_json(self, *, codec: Codec | None = None) -> str:
        """Encode this business message with the Core Codec."""
        return (codec or _DEFAULT_CODEC)._dumps("user-event", self, _USER_RECORDS)

    @classmethod
    def from_json(cls, data: str, *, codec: Codec | None = None) -> UserEvent:
        """Decode a User Event without calling its mapper."""
        value = (codec or _DEFAULT_CODEC)._loads("user-event", data, _USER_RECORDS)
        if (
            type(value) is not UserEvent
            or type(value.invocation_id) is not str
            or type(value.sequence) is not int
            or type(value.timestamp) is not int
            or type(value.type) is not str
            or not value.type.strip()
        ):
            raise SerializationError("Invalid User Event fields.")
        return value


# Mapper data can explicitly contain execution scopes and errors.
_USER_RECORDS = (UserEvent, LoopIteration, ErrorInfo)
