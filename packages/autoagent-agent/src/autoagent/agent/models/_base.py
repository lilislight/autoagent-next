"""Shared validation and base types for portable Agent data models."""

from __future__ import annotations

import math
from typing import Annotated

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError


def _coerce_finite_float(value: object) -> object:
    """Accept finite int/float while rejecting booleans and string coercion."""
    if isinstance(value, bool):
        raise PydanticCustomError(
            "finite_float",
            "Boolean values are not valid floating point numbers.",
        )
    if isinstance(value, (int, float)):
        result = float(value)
        if not math.isfinite(result):
            raise PydanticCustomError(
                "finite_float",
                "Floating point numbers must be finite.",
            )
        return result
    raise PydanticCustomError("finite_float", "Expected a finite number.")


NonEmpty = Annotated[StrictStr, Field(min_length=1, pattern=r"\S")]
FiniteFloat = Annotated[float, BeforeValidator(_coerce_finite_float)]


class Model(BaseModel):
    """Frozen data model with strict scalar types and finite JSON containers.

    Frozen instances are not revalidated recursively when embedded into outer
    models, avoiding repeated validation overhead on large media payloads while
    preserving JSON list-to-tuple deserialization ergonomics.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        validate_default=True,
        allow_inf_nan=False,
    )

    @field_validator("*", mode="after")
    @classmethod
    def _finite_containers(cls, value: object) -> object:
        # JsonValue also accepts floats; reject NaN/Infinity inside nested
        # JSON structures rather than silently serializing them as null.
        _check_finite(value)
        return value


class StructuredContentModel(Model):
    """Retain the distinction between absent data and an explicit JSON null.

    The presence flag survives default-inclusive serialization; relying on
    Pydantic's model_fields_set alone would lose this distinction after restore.
    """

    structured_content: JsonValue | None = None
    structured_content_present: StrictBool = False

    @model_validator(mode="after")
    def _consistent_presence(self) -> StructuredContentModel:
        if "structured_content_present" not in self.model_fields_set:
            object.__setattr__(
                self,
                "structured_content_present",
                "structured_content" in self.model_fields_set,
            )
            self.__pydantic_fields_set__.add("structured_content_present")
        if self.structured_content is not None and not self.structured_content_present:
            raise ValueError("Non-null structured content must be marked present.")
        return self


def _check_finite(value: object) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("JSON numbers must be finite.")
    if isinstance(value, dict):
        for item in value.values():
            _check_finite(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_finite(item)


__all__ = [
    "FiniteFloat",
    "Model",
    "NonEmpty",
    "StrictBool",
    "StrictInt",
    "StrictStr",
    "StructuredContentModel",
    "_check_finite",
]
