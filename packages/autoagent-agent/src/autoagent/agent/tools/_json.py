"""Internal JSON normalization and validation helpers for tools and policies."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

import pydantic_core
from pydantic import JsonValue


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Decode JSON objects while rejecting duplicate keys."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON property: {key!r}")
        result[key] = value
    return result


def check_finite_json(value: Any) -> None:
    """Reject NaN and Infinity anywhere inside a parsed JSON structure."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("JSON numbers must be finite.")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings.")
            check_finite_json(item)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            check_finite_json(item)


def parse_json_object(raw: str) -> dict[str, JsonValue]:
    """Parse a JSON string into a finite dict, rejecting duplicate keys and non-objects."""
    decoded = json.loads(raw, object_pairs_hook=unique_json_object)
    check_finite_json(decoded)
    if not isinstance(decoded, dict):
        raise TypeError("Tool arguments must be a JSON object.")
    return decoded


def clone_json_value(value: Any) -> Any:
    """Validate and deeply clone a JSON-compatible value into plain Python containers."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("JSON numbers must be finite.")
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings.")
            result[key] = clone_json_value(item)
        return result
    if isinstance(value, (list, tuple)):
        return [clone_json_value(item) for item in value]
    raise TypeError(f"Expected JSON-compatible value, got {type(value).__name__}.")


def clone_json_mapping(mapping: Mapping[str, Any]) -> dict[str, JsonValue]:
    """Validate and deeply clone a JSON-compatible mapping."""
    if not isinstance(mapping, Mapping):
        raise TypeError(f"Expected a mapping, got {type(mapping).__name__}.")
    return clone_json_value(mapping)


def encode_json_text(value: Any) -> str:
    """Convert an ordinary Python/Pydantic value to strict finite JSON text."""
    jsonable = pydantic_core.to_jsonable_python(value)
    return json.dumps(jsonable, ensure_ascii=False, allow_nan=False)
