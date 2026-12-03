"""Compile-time callable contracts and runtime Python-value validation."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, get_type_hints

from pydantic import TypeAdapter, ValidationError
from pydantic.errors import PydanticSchemaGenerationError

from .errors import ContractError
from .values import freeze, materialize

UNSET = object()


@dataclass(frozen=True, slots=True)
class ValueContract:
    annotation: Any
    _adapter: TypeAdapter[Any] | None = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        annotation = self.annotation
        if annotation is inspect.Signature.empty:
            annotation = Any
        elif annotation is None:
            annotation = type(None)
        object.__setattr__(self, "annotation", annotation)
        try:
            adapter = None if annotation is Any else TypeAdapter(annotation)
        except (PydanticSchemaGenerationError, TypeError) as exc:
            raise ContractError(
                f"Unsupported workflow value annotation {annotation!r}."
            ) from exc
        object.__setattr__(self, "_adapter", adapter)

    def validate(self, value: Any) -> Any:
        """Validate a Python value using the effective annotation."""
        if self._adapter is None:
            return value
        try:
            return self._adapter.validate_python(value, strict=True)
        except ValidationError as exc:
            details = exc.errors(
                include_url=False, include_context=False, include_input=False
            )
            raise ContractError(
                f"Value does not satisfy {self.annotation!r}: {details}"
            ) from None

    def capture(self, value: Any) -> Any:
        """Validate and take an immutable snapshot."""
        return freeze(self.validate(value))

    def capture_hook_value(self, value: Any) -> Any:
        """Capture a hook result that can contain existing read-only views."""
        captured = freeze(value)
        if self._adapter is None:
            return captured
        return self.capture(materialize(captured))

    def materialize(self, value: Any) -> Any:
        """Return a fresh business value from its snapshot."""
        return materialize(value)


@dataclass(frozen=True, slots=True)
class OperatorContract:
    """Input contract is absent for a zero-argument operator."""

    input: ValueContract | None
    output: ValueContract
    chunk: ValueContract | None = None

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
        import functools

        target = (
            handler.func if isinstance(handler, functools.partial) else handler.__call__
        )
    try:
        signature = inspect.signature(handler)
        hints = get_type_hints(target, include_extras=True)
    except (NameError, TypeError, ValueError) as exc:
        raise ContractError(f"Cannot resolve callable signature: {exc}") from exc
    return signature, hints, target
