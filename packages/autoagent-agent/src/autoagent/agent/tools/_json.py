"""Internal JSON parsing, faithful policy-fact projection, and JSON Schema helpers."""

from __future__ import annotations

import dataclasses
import enum
import json
import math
from collections.abc import Mapping
from typing import Any, get_type_hints

import pydantic_core
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    JsonValue,
    RootModel,
    Secret,
    SecretBytes,
    SecretStr,
)
from pydantic.fields import FieldInfo

_SCALAR_CONSTRAINTS = frozenset(
    {
        "type",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "multipleOf",
        "format",
    }
)


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Decode JSON objects while rejecting duplicate keys."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON property: {key!r}")
        result[key] = value
    return result


def reject_non_finite(token: str) -> Any:
    """Reject NaN/Infinity constants directly during json.loads."""
    raise ValueError(f"JSON numbers must be finite, got {token!r}.")


def parse_finite_float(token: str) -> float:
    """Parse a JSON float while rejecting overflowed non-finite values like 1e999."""
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"JSON numbers must be finite, got {token!r}.")
    return value


def loads_strict_json(raw: str) -> Any:
    """Parse JSON rejecting duplicate keys and any non-finite float or constant."""
    return json.loads(
        raw,
        object_pairs_hook=unique_json_object,
        parse_float=parse_finite_float,
        parse_constant=reject_non_finite,
    )


def check_finite_json(value: Any) -> None:
    """Reject NaN, Infinity, or non-string object keys inside JSON structures."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("JSON numbers must be finite.")
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings.")
            check_finite_json(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            check_finite_json(item)


def parse_json_object(raw: str) -> dict[str, JsonValue]:
    """Parse a JSON string into a finite dict, rejecting duplicate keys and non-objects."""
    decoded = loads_strict_json(raw)
    if not isinstance(decoded, dict):
        raise TypeError("Tool arguments must be a JSON object.")
    return decoded


_UNSET_SCALAR = object()


def _normalize_scalar(value: Any) -> Any:
    """Normalize Enum and scalar subclasses (e.g. IntEnum, StrEnum) to exact JSON primitives."""
    if isinstance(value, enum.Enum):
        return _normalize_scalar(value.value)
    if value is None:
        return None
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        f = float(value)
        if not math.isfinite(f):
            raise ValueError("JSON numbers must be finite.")
        return f
    if isinstance(value, str):
        return str(value)
    return _UNSET_SCALAR


def clone_json_value(value: Any) -> Any:
    """Validate and deeply clone a JSON-compatible value into plain native JSON containers."""
    scalar = _normalize_scalar(value)
    if scalar is not _UNSET_SCALAR:
        return scalar
    if isinstance(value, enum.Enum):
        return clone_json_value(value.value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings.")
            out[str(key)] = clone_json_value(item)
        return out
    if isinstance(value, (list, tuple)):
        return [clone_json_value(item) for item in value]
    raise TypeError(f"Expected JSON-compatible value, got {type(value).__name__}.")


def clone_json_mapping(mapping: Mapping[str, Any]) -> dict[str, JsonValue]:
    """Validate and deeply clone a JSON-compatible mapping."""
    if not isinstance(mapping, Mapping):
        raise TypeError(f"Expected a mapping, got {type(mapping).__name__}.")
    return clone_json_value(mapping)


def input_field_key(field_name: str, field_info: FieldInfo) -> str:
    """Return the canonical validation-schema key for a Pydantic field."""
    alias = field_info.validation_alias
    if isinstance(alias, str):
        return alias
    if isinstance(alias, AliasChoices):
        for choice in alias.choices:
            if isinstance(choice, str):
                return choice
            if (
                isinstance(choice, AliasPath)
                and len(choice.path) == 1
                and isinstance(choice.path[0], str)
            ):
                return choice.path[0]
        return field_name
    if isinstance(alias, AliasPath):
        return field_name
    return field_info.alias if isinstance(field_info.alias, str) else field_name


def _project_fields(
    value: Any,
    fields: Mapping[str, FieldInfo],
    extras: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for field_name, field_info in fields.items():
        key = input_field_key(field_name, field_info)
        if key in out:
            raise ValueError(
                f"Duplicate policy fact key {key!r} on {type(value).__name__}."
            )
        out[key] = project_policy_fact(getattr(value, field_name))
    for extra_key, extra_val in (extras or {}).items():
        if not isinstance(extra_key, str):
            raise TypeError("Policy fact object keys must be strings.")
        if extra_key in out:
            raise ValueError(
                f"Extra key {extra_key!r} conflicts with field on {type(value).__name__}."
            )
        out[extra_key] = project_policy_fact(extra_val)
    return out


def project_policy_fact(value: Any) -> Any:
    """Project validated Python values into faithful JSON facts without display serializers."""
    scalar = _normalize_scalar(value)
    if scalar is not _UNSET_SCALAR:
        return scalar
    if isinstance(value, enum.Enum):
        return project_policy_fact(value.value)
    if isinstance(value, (Secret, SecretStr, SecretBytes)):
        return project_policy_fact(value.get_secret_value())
    if isinstance(value, RootModel):
        return project_policy_fact(value.root)
    if isinstance(value, BaseModel):
        return _project_fields(value, type(value).model_fields, value.model_extra)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        cls = type(value)
        pydantic_fields = getattr(cls, "__pydantic_fields__", None)
        if isinstance(pydantic_fields, Mapping):
            cfg = getattr(cls, "__pydantic_config__", None)
            extras = (
                {
                    k: v
                    for k, v in getattr(value, "__dict__", {}).items()
                    if k not in pydantic_fields and not k.startswith("__pydantic_")
                }
                if isinstance(cfg, Mapping) and cfg.get("extra") == "allow"
                else None
            )
            return _project_fields(value, pydantic_fields, extras)
        try:
            hints = get_type_hints(cls, include_extras=True)
        except Exception:  # noqa: BLE001
            hints = {}
        std_fields = {
            f.name: FieldInfo.from_annotated_attribute(
                hints.get(f.name, f.type),
                ... if f.default is dataclasses.MISSING else f.default,
            )
            for f in dataclasses.fields(value)
        }
        return _project_fields(value, std_fields)
    if isinstance(value, Mapping):
        mapped: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = (
                raw_key
                if isinstance(raw_key, str)
                else str(raw_key)
                if isinstance(raw_key, (bool, int, float))
                else str(pydantic_core.to_jsonable_python(raw_key))
            )
            if key in mapped:
                raise ValueError(f"Duplicate JSON object key after projection: {key!r}")
            mapped[key] = project_policy_fact(item)
        return mapped
    if isinstance(value, (list, tuple, set, frozenset)):
        return [project_policy_fact(item) for item in value]
    leaf = pydantic_core.to_jsonable_python(value)
    check_finite_json(leaf)
    return leaf


def encode_json_text(value: Any) -> str:
    """Convert an ordinary Python/Pydantic value to strict finite JSON text."""
    return json.dumps(
        pydantic_core.to_jsonable_python(value), ensure_ascii=False, allow_nan=False
    )


def _format_jsonschema_error(error: Any) -> str:
    """Format a jsonschema ValidationError safely without echoing raw instance values."""
    loc = ".".join(str(part) for part in error.absolute_path) or "arguments"
    validator = getattr(error, "validator", None)
    expected = getattr(error, "validator_value", None)
    if (
        validator == "required"
        and isinstance(expected, list)
        and isinstance(error.instance, Mapping)
    ):
        missing = [
            k for k in expected if isinstance(k, str) and k not in error.instance
        ]
        if missing:
            return f"{loc}: missing required field(s): {', '.join(missing)}"
    if validator == "additionalProperties" and isinstance(error.instance, Mapping):
        allowed = set(error.schema.get("properties", ()))
        extras = sorted(str(k) for k in error.instance if k not in allowed)
        if extras:
            return f"{loc}: unexpected field(s): {', '.join(extras)}"
    if validator in _SCALAR_CONSTRAINTS:
        return f"{loc}: violates {validator} constraint ({expected!r})"
    return f"{loc}: violates {validator} constraint" if validator else f"{loc}: invalid"


def validate_against_json_schema(
    instance: dict[str, Any], schema: Mapping[str, Any], *, tool_name: str
) -> str | None:
    """Validate parsed JSON arguments against a tool's JSON Schema without remote refs."""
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

    return (
        "; ".join(_format_jsonschema_error(err) for err in errors[:8])
        if errors
        else None
    )
