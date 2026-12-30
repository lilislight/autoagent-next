"""Map accepted results and deliver their optional business messages."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from time import time_ns
from typing import Any

from ._event_recording import exception_message
from .errors import ContractError
from .executor.hooks import call_hook
from .scheduler.models import OccurrenceKey
from .user_events import (
    UserEvent,
    UserEventContext,
    UserEventHandler,
    UserEventMapper,
    UserEventPhase,
    UserEventSpec,
)

_logger = logging.getLogger("autoagent.core.user_events")


@dataclass(frozen=True, slots=True)
class UserEventCall:
    unit_index: int
    attempt: int
    segment_index: int
    handler_name: str | None


class UserEventRecorder:
    __slots__ = ("handler", "invocation_id", "sequence")

    def __init__(self, invocation_id: str, handler: UserEventHandler) -> None:
        self.invocation_id = invocation_id
        self.handler = handler
        self.sequence = 0

    def map(
        self,
        mapper: UserEventMapper,
        phase: UserEventPhase,
        key: OccurrenceKey,
        value: Any,
        *,
        call: UserEventCall | None = None,
        suspension_id: str | None = None,
        continuation_name: str | None = None,
        request: Any = None,
    ) -> None:
        context = UserEventContext(
            phase,
            self.invocation_id,
            *key,
            value,
            unit_index=None if call is None else call.unit_index,
            attempt=None if call is None else call.attempt,
            segment_index=None if call is None else call.segment_index,
            handler=None
            if call is None
            else "entry"
            if call.handler_name is None
            else "continuation",
            handler_name=None if call is None else call.handler_name,
            suspension_id=suspension_id,
            continuation_name=continuation_name,
            request=request,
        )
        try:
            spec = call_hook(mapper, context)
        except Exception as exc:  # noqa: BLE001 - The mapper is user code.
            self._report(context, "mapper", exc)
            return
        if spec is None:
            return
        try:
            if not issubclass(type(spec), UserEventSpec):
                raise ContractError(
                    "A UserEventMapper must return UserEventSpec or None."
                )
            event_type, data, persist = spec.type, spec.data, spec.persist
        except Exception as exc:  # noqa: BLE001 - A spec may have user-defined accessors.
            self._report(context, "spec", exc)
            return
        try:
            if not issubclass(type(event_type), str) or not str.strip(event_type):
                raise ContractError("A User Event type must be a non-empty string.")
            if type(persist) is not bool:
                raise ContractError("UserEventSpec.persist must be a bool.")
            event_type = str.__str__(event_type)
        except ContractError as exc:
            self._report(context, "spec", exc)
            return

        self.sequence += 1
        event = UserEvent(
            self.invocation_id,
            self.sequence,
            time_ns() // 1_000,
            event_type,
            data,
            persist,
        )
        try:
            call_hook(self.handler, event)
        except Exception as exc:  # noqa: BLE001 - The handler owns delivery failures.
            self._report(context, "handler", exc)

    def _report(self, context: UserEventContext, stage: str, error: Exception) -> None:
        try:
            _logger.error(
                "User Event %s failed for %s node=%s phase=%s: %s: %s",
                stage,
                self.invocation_id,
                context.node_id,
                context.phase,
                type.__getattribute__(type(error), "__name__"),
                exception_message(error),
            )
        except Exception:  # noqa: BLE001, S110 - Best-effort reporting.
            pass
