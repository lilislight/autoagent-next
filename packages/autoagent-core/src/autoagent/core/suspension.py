"""Segment-local operator capabilities and returned suspension control values."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from .errors import ContractError
from .values import JsonValue


@dataclass(frozen=True, slots=True)
class Suspension:
    """Annotate an operator return that can suspend its current attempt."""

    _origin: RuntimeAPI
    _target: str | None
    _request: JsonValue
    _output: Any


_current: ContextVar[RuntimeAPI | None] = ContextVar("autoagent_segment", default=None)


class RuntimeAPI:
    """Capabilities scoped to the operator segment currently executing."""

    __slots__ = ("_owner", "_streaming")

    def __init__(self, *, streaming: bool) -> None:
        self._owner = asyncio.current_task()
        self._streaming = streaming

    @classmethod
    def current(cls) -> RuntimeAPI:
        api = _current.get()
        if api is None:
            raise ContractError("Runtime API requires an active operator segment.")
        api._check_owner()
        return api

    def suspend(
        self, *, request: JsonValue, output: Any, continuation: str | None = None
    ) -> Suspension:
        """Return a suspension for the current handler to propagate to Core."""
        self._check_owner()
        if self._streaming:
            raise ContractError("A streaming segment cannot suspend.")
        return Suspension(self, continuation, request, output)

    def _check_owner(self) -> None:
        if _current.get() is self and self._owner is not None:
            try:
                if self._owner is asyncio.current_task():
                    return
            except RuntimeError:
                # A copied context can reach a thread without an event loop.
                pass
        raise ContractError("Runtime API belongs to a different operator segment.")
