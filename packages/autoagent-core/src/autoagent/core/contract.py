"""Calling-protocol metadata and callable signature inspection."""

from __future__ import annotations

import functools
import inspect
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, get_type_hints

from .errors import ContractError

UNSET = object()


@dataclass(frozen=True, slots=True)
class OperatorContract:
    """Explicit calling-protocol and raw type metadata for an operator.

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


def inspect_callable(
    handler: Callable[..., Any],
) -> tuple[inspect.Signature, Callable[..., Any]]:
    """Inspect a callable's signature and underlying execution target."""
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
    return signature, target


def resolve_annotation(target: Callable[..., Any], annotation: Any) -> Any:
    """Resolve one annotation independently, preserving raw metadata on failure."""
    if annotation is None:
        return type(None)
    if not isinstance(annotation, str):
        return annotation
    unwrapped = inspect.unwrap(target)
    globalns = getattr(unwrapped, "__globals__", None)
    if globalns is None:
        module = sys.modules.get(getattr(unwrapped, "__module__", ""))
        globalns = vars(module) if module is not None else {}

    class _Holder:
        __annotations__ = {"value": annotation}

    try:
        return get_type_hints(_Holder, globalns=globalns, include_extras=True)["value"]
    except (NameError, TypeError, ValueError, SyntaxError):
        return annotation
