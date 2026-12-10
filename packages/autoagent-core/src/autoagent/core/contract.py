"""Calling-protocol metadata and callable signature inspection."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, get_type_hints

from .errors import ContractError

UNSET = object()


@dataclass(frozen=True, slots=True)
class OperatorContract:
    """Calling-protocol and raw type metadata for an operator.

    `input` is `None` for a zero-argument operator, or a raw Python type
    annotation for a one-argument operator (use `type(None)` when the single
    argument is explicitly annotated as `None`). `chunk` is `None` for a
    non-streaming operator, or the raw chunk type annotation for a streaming
    operator.
    """

    input: Any = None
    output: Any = Any
    chunk: Any = None

    def __post_init__(self) -> None:
        if self.output is None:
            object.__setattr__(self, "output", type(None))

    @property
    def accepts_input(self) -> bool:
        return self.input is not None


def callable_signature(
    handler: Callable[..., Any],
) -> tuple[inspect.Signature, dict[str, Any], Callable[..., Any]]:
    if not callable(handler):
        raise ContractError("Expected a callable.")
    target = handler
    if not (inspect.isroutine(handler) or inspect.isclass(handler)):
        # functools.partial signatures already account for their bound arguments.
        target = (
            handler.func if isinstance(handler, functools.partial) else handler.__call__
        )
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError) as exc:
        raise ContractError(f"Cannot inspect callable signature: {exc}") from exc
    try:
        hints = get_type_hints(target, include_extras=True)
    except (NameError, TypeError, ValueError):
        # Preserve raw annotations as metadata when forward references cannot be resolved.
        hints = {
            name: param.annotation
            for name, param in signature.parameters.items()
            if param.annotation is not inspect.Signature.empty
        }
        if signature.return_annotation is not inspect.Signature.empty:
            hints["return"] = signature.return_annotation
    return signature, hints, target
