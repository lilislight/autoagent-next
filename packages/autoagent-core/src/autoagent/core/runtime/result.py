"""Public projections of the invocation's committed products."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from ..errors import ErrorInfo

InvocationStatus = Literal[
    "created",
    "running",
    "pausing",
    "paused",
    "suspended",
    "cancelling",
    "completed",
    "failed",
    "cancelled",
]
SuspensionID = str


@dataclass(frozen=True, slots=True)
class SuspensionInfo:
    """An unresolved request and the ID used to respond to it."""

    id: SuspensionID
    request: Any = field(repr=False)


class ObservationChanges:
    """Wake current waiters and let slow observers detect coalesced changes."""

    __slots__ = ("_waiters", "closed", "revision")

    def __init__(self) -> None:
        self.revision = 0
        self.closed = False
        self._waiters: set[asyncio.Future[None]] = set()

    def publish(self) -> None:
        self.revision += 1
        if not self._waiters:
            return
        owner = asyncio.get_running_loop()
        waiters = self._waiters.copy()
        self._waiters.clear()
        # A pre-drive watch can be waiting on a different loop.
        for waiter in waiters:
            if waiter.get_loop() is owner and not waiter.done():
                waiter.set_result(None)

    async def wait(self, revision: int) -> None:
        if self.closed or revision != self.revision:
            return
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.add(waiter)
        try:
            await waiter
        finally:
            self._waiters.discard(waiter)

    def close(self) -> None:
        self.closed = True
        for waiter in self._waiters:
            loop = waiter.get_loop()
            if not loop.is_closed():
                loop.call_soon_threadsafe(_wake_waiter, waiter)
        self._waiters.clear()


def _wake_waiter(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


@dataclass(slots=True)
class Observation:
    """Share live observation state with observers without holding execution state."""

    exit_ids: tuple[str, ...]
    context: MappingProxyType[str, Any]
    status: InvocationStatus = "created"
    suspensions: dict[SuspensionID, SuspensionInfo] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    errors: list[ErrorInfo] = field(default_factory=list)
    changes: ObservationChanges | None = field(default=None, init=False, repr=False)

    def publish(self) -> None:
        if self.changes is not None:
            self.changes.publish()

    def set_status(self, status: InvocationStatus) -> None:
        if self.status != status:
            self.status = status
            self.publish()

    def boundary(self) -> Observation:
        return Observation(
            tuple(key for key in self.exit_ids if key in self.outputs),
            MappingProxyType(self.context.copy()),
            self.status,
            self.suspensions.copy(),
            self.outputs.copy(),
            self.errors.copy(),
        )


@dataclass(frozen=True, slots=True)
class InvocationState:
    """Read-only lifecycle and unresolved requests."""

    _data: Observation = field(repr=False)

    @property
    def status(self) -> InvocationStatus:
        return self._data.status

    @property
    def suspensions(self) -> Mapping[SuspensionID, SuspensionInfo]:
        return MappingProxyType(self._data.suspensions)


class _ExitOutputs(Mapping[str, Any]):
    __slots__ = ("_data",)

    def __init__(self, data: Observation) -> None:
        self._data = data

    def __getitem__(self, key: str) -> Any:
        return self._data.outputs[key]

    def __iter__(self) -> Iterator[str]:
        return (key for key in self._data.exit_ids if key in self._data.outputs)

    def __len__(self) -> int:
        return len(self._data.outputs)


@dataclass(frozen=True, slots=True)
class InvocationResult:
    """Observable invocation products backed by native business values and boundary snapshots."""

    invocation_id: str
    state: InvocationState

    @property
    def outputs(self) -> Mapping[str, Any]:
        return _ExitOutputs(self.state._data)

    @property
    def context(self) -> Mapping[str, Any]:
        """Read committed Context live or at the returned control boundary."""
        return self.state._data.context

    @property
    def errors(self) -> tuple[ErrorInfo, ...]:
        return tuple(self.state._data.errors)
