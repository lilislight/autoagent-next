"""Declarative workflow graph, execution policies, and hook types."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Protocol

from .operator import Operator
from .user_events import UserEvents

InvocationContext = Mapping[str, Any]
FailurePolicy = Literal["fail_fast", "continue_running_node", "continue_running_branch"]
_EMPTY_PATCH_SET: Mapping[str, Any] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class ContextPatch:
    """Top-level context replacements and deletions returned by OutputBinding."""

    set: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_PATCH_SET)
    delete: Iterable[str] = ()


@dataclass(frozen=True, slots=True)
class InputMappingContext:
    context: InvocationContext
    incoming: Mapping[str, Any]
    invocation_input: Any = None


@dataclass(frozen=True, slots=True)
class OutputBindingContext:
    """Read live context and final output to produce an optional top-level patch."""

    context: InvocationContext
    output: Any


@dataclass(frozen=True, slots=True)
class ConditionContext:
    context: InvocationContext
    source_node_id: str
    output: Any


@dataclass(frozen=True, slots=True)
class AggregationContext:
    context: InvocationContext
    inputs: tuple[Any, ...]
    outputs: tuple[Any, ...]


@dataclass(frozen=True, slots=True)
class StreamContext:
    context: InvocationContext
    input: Any


InputMapping = Callable[[InputMappingContext], Any]
OutputBinding = Callable[[OutputBindingContext], ContextPatch | None]
Condition = Callable[[ConditionContext], bool]
Aggregation = Callable[[AggregationContext], Any]


class StreamReducer(Protocol):
    def initial(self, ctx: StreamContext) -> Any: ...
    def add(self, ctx: StreamContext, state: Any, chunk: Any) -> Any: ...
    def finish(self, ctx: StreamContext, state: Any) -> Any: ...


@dataclass(frozen=True, slots=True)
class Map:
    max_concurrency: int
    aggregate: Aggregation | None = None

    def __post_init__(self) -> None:
        if type(self.max_concurrency) is not int or self.max_concurrency < 1:
            raise ValueError("Map.max_concurrency must be a positive integer.")


@dataclass(frozen=True, slots=True)
class Stream:
    reducer: StreamReducer


@dataclass(frozen=True, slots=True)
class TimeoutPolicy:
    seconds: float

    def __post_init__(self) -> None:
        _validate_seconds(self.seconds, "TimeoutPolicy.seconds")
        if self.seconds == 0:
            raise ValueError("TimeoutPolicy.seconds must be positive.")


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Retry a unit up to max_attempts times, including the first attempt."""

    max_attempts: int
    backoff_seconds: float = 0.0
    retry_on: tuple[type[Exception], ...] = (Exception,)

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or self.max_attempts < 1:
            raise ValueError("RetryPolicy.max_attempts must be a positive integer.")
        _validate_seconds(self.backoff_seconds, "RetryPolicy.backoff_seconds")
        if (
            not isinstance(self.retry_on, tuple)
            or not self.retry_on
            or not all(
                isinstance(item, type) and issubclass(item, Exception)
                for item in self.retry_on
            )
        ):
            raise TypeError(
                "RetryPolicy.retry_on must be a non-empty tuple of Exception types."
            )


def _validate_seconds(value: float, name: str) -> None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative.")


@dataclass(frozen=True, slots=True)
class Node:
    id: str
    operator: Operator
    input_mapping: InputMapping | None = None
    output_binding: OutputBinding | None = None
    map: Map | None = None
    stream: Stream | None = None
    retry: RetryPolicy | None = None
    timeout: TimeoutPolicy | None = None
    user_events: UserEvents | None = None


@dataclass(frozen=True, slots=True)
class Edge:
    id: str
    source: str
    target: str
    condition: Condition | None = None


@dataclass(frozen=True, slots=True)
class SubWorkflow:
    """Embed one Workflow at compile time through a selected entry and exit."""

    id: str
    workflow: Workflow
    entry_node_id: str | None = None
    exit_node_id: str | None = None


@dataclass(frozen=True, slots=True)
class Workflow:
    id: str
    nodes: tuple[Node | SubWorkflow, ...]
    edges: tuple[Edge, ...]
    failure_policy: FailurePolicy = "fail_fast"
    version: str = "1"
