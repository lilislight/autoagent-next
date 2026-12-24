"""Segment-local operator capabilities and returned suspension control values."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from .errors import ContractError


class _RuntimeAPIError(ContractError):
    """A contract violation reported by Core's segment capability."""


@dataclass(frozen=True, slots=True)
class Suspension:
    """Annotate an operator return that can suspend its current attempt."""

    _origin: RuntimeAPI
    _target: str | None
    _request: Any
    _output: Any


@dataclass(slots=True)
class _SlotAccess:
    owner: asyncio.Task[Any] | None
    bindings: Mapping[str, Any]
    streaming: bool | None = None
    api: RuntimeAPI | None = None

    def check_owner(self) -> None:
        if self.owner is not None:
            try:
                if self.owner is asyncio.current_task():
                    return
            except RuntimeError:
                # A copied context can reach a thread without an event loop.
                pass
        raise _RuntimeAPIError("Runtime API belongs to a different operator segment.")


_current: ContextVar[_SlotAccess | None] = ContextVar("autoagent_segment", default=None)


_NO_SEGMENT = nullcontext()


def _isolated_invocation() -> AbstractContextManager[None]:
    """Hide any enclosing operator without allocating a guard for top-level calls."""
    return _NO_SEGMENT if _current.get() is None else _hide_segment()


@contextmanager
def _hide_segment() -> Iterator[None]:
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


class RuntimeAPI:
    """Capabilities scoped to the operator segment currently executing."""

    __slots__ = ("_streaming",)

    def __init__(self, *, streaming: bool) -> None:
        self._streaming = streaming

    @classmethod
    def current(cls) -> RuntimeAPI:
        access = _current.get()
        if access is None or access.streaming is None:
            raise _RuntimeAPIError("Runtime API requires an active operator segment.")
        access.check_owner()
        if access.api is None:
            access.api = RuntimeAPI(streaming=access.streaming)
        return access.api

    def _access(self) -> _SlotAccess:
        access = _current.get()
        if access is None or access.api is not self:
            raise _RuntimeAPIError(
                "Runtime API belongs to a different operator segment."
            )
        access.check_owner()
        return access

    @property
    def bindings(self) -> Mapping[str, Any]:
        """Read the current invocation's borrowed runtime objects."""
        return self._access().bindings

    def suspend(
        self, *, request: Any, output: Any, continuation: str | None = None
    ) -> Suspension:
        """Return a suspension for the current handler to propagate to Core."""
        self._access()
        if self._streaming:
            raise _RuntimeAPIError("A streaming segment cannot suspend.")
        return Suspension(self, continuation, request, output)
