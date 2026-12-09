"""Internal JSON normalization, fact projection, and JSON Schema validation helpers."""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import ipaddress
import json
import math
import pathlib
import uuid
from collections.abc import Mapping
from typing import Any

import pydantic_core
from pydantic import BaseModel, JsonValue
from pydantic.fields import FieldInfo

_LEAF_STRING_TYPES = (
    pathlib.PurePath,
    uuid.UUID,
    decimal.Decimal,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
)
_LEAF_ISOFORMAT_TYPES = (datetime.datetime, datetime.date, datetime.time)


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


def input_field_key(field_name: str, field_info: FieldInfo) -> str:
    """Return the canonical input key for a Pydantic field, ignoring serialization_alias."""
    if isinstance(field_info.validation_alias, str):
        return field_info.validation_alias
    if isinstance(field_info.alias, str):
        return field_info.alias
    return field_name


def project_policy_fact(value: Any) -> Any:
    """Project a validated Python value into faithful JSON facts for policy evaluation.

    Reads real model/dataclass field values directly instead of calling Pydantic
    output serializers, so display serializers, serialization_alias, and
    Field(exclude=True) cannot alter or hide security-relevant values.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Policy fact numbers must be finite.")
        return value
    if isinstance(value, enum.Enum):
        return project_policy_fact(value.value)
    if isinstance(value, BaseModel):
        result: dict[str, Any] = {}
        for field_name, field_info in type(value).model_fields.items():
            key = input_field_key(field_name, field_info)
            if key in result:
                raise ValueError(
                    f"Duplicate projected policy fact key {key!r} on "
                    f"{type(value).__name__}."
                )
            result[key] = project_policy_fact(getattr(value, field_name))
        if value.model_extra:
            for extra_key, extra_val in value.model_extra.items():
                if not isinstance(extra_key, str):
                    raise TypeError("Policy fact object keys must be strings.")
                if extra_key in result:
                    raise ValueError(
                        f"Extra key {extra_key!r} conflicts with field on "
                        f"{type(value).__name__}."
                    )
                result[extra_key] = project_policy_fact(extra_val)
        return result
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: project_policy_fact(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        projected: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("Policy fact object keys must be strings.")
            projected[key] = project_policy_fact(item)
        return projected
    if isinstance(value, (list, tuple, set, frozenset)):
        return [project_policy_fact(item) for item in value]
    if isinstance(value, _LEAF_ISOFORMAT_TYPES):
        return value.isoformat()
    if isinstance(value, _LEAF_STRING_TYPES):
        return str(value)
    raise TypeError(
        f"Cannot faithfully project value of type {type(value).__name__} "
        "into JSON policy facts."
    )


def encode_json_text(value: Any) -> str:
    """Convert an ordinary Python/Pydantic value to strict finite JSON text."""
    jsonable = pydantic_core.to_jsonable_python(value)
    return json.dumps(jsonable, ensure_ascii=False, allow_nan=False)


def _format_jsonschema_error(error: Any) -> str:
    loc = ".".join(str(part) for part in error.absolute_path) or "arguments"
    validator = getattr(error, "validator", None)
    validator_value = getattr(error, "validator_value", None)
    if validator == "type":
        return f"{loc}: expected type {validator_value!r}"
    if validator == "enum":
        return f"{loc}: value is not one of the allowed choices"
    if validator == "const":
        return f"{loc}: value does not match required constant"
    if validator == "pattern":
        return f"{loc}: string does not match pattern"
    if validator == "format":
        return f"{loc}: string does not match format {validator_value!r}"
    return f"{loc}: {error.message}"


def validate_against_json_schema(
    instance: dict[str, Any],
    schema: Mapping[str, Any],
    *,
    tool_name: str,
) -> str | None:
    """Validate parsed JSON arguments against a tool's JSON Schema without remote refs.

    Returns a readable error string when arguments violate the schema, or None
    when valid. Invalid schemas or remote/unresolvable $ref errors raise ValueError.
    """
    from jsonschema.exceptions import SchemaError
    from jsonschema.validators import validator_for
    from referencing import Registry
    from referencing.exceptions import NoSuchResource, Unresolvable

    def _deny_remote_ref(uri: str) -> Any:
        raise NoSuchResource(ref=uri)

    schema_dict = dict(schema)
    validator_type = validator_for(schema_dict)
    try:
        validator_type.check_schema(schema_dict)
    except SchemaError as exc:
        raise ValueError(
            f"Tool {tool_name!r} has an invalid parameter schema: {exc.message}"
        ) from exc

    validator = validator_type(
        schema_dict, registry=Registry(retrieve=_deny_remote_ref)
    )
    try:
        errors = sorted(
            validator.iter_errors(instance),
            key=lambda item: tuple(str(part) for part in item.absolute_path),
        )
    except Unresolvable as exc:
        raise ValueError(
            f"Tool {tool_name!r} parameter schema references an unresolvable or "
            f"remote schema: {exc}"
        ) from exc

    if not errors:
        return None
    return "; ".join(_format_jsonschema_error(err) for err in errors[:8])
