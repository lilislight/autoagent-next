"""Type formatting, JSON Schema extraction, and pure JSON value normalization."""

from __future__ import annotations

import ast
import functools
import inspect
import math
import warnings
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Mapping,
    MutableMapping,
    MutableSequence,
    MutableSet,
    Sequence,
)
from collections.abc import Set as AbstractSet
from types import MappingProxyType, UnionType
from typing import (
    Annotated,
    Any,
    ForwardRef,
    Literal,
    NewType,
    TypeAliasType,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

from pydantic import TypeAdapter
from pydantic.json_schema import PydanticJsonSchemaWarning

_UNIONS = (Union, UnionType)
_ARRAY_ORIGINS = (
    list,
    set,
    frozenset,
    Sequence,
    MutableSequence,
    AbstractSet,
    MutableSet,
    Collection,
    Iterable,
)
_SET_ORIGINS = (set, frozenset, AbstractSet, MutableSet)
_OBJECT_ORIGINS = (dict, Mapping, MutableMapping)


def exact_str(value: str) -> str:
    """Return an exact built-in str instance so user str subclasses are not retained."""
    return value if type(value) is str else str.__str__(value)


def freeze_json(value: Any) -> Any:
    """Validate and freeze a JSON-compatible structure using exact built-in primitives."""
    if value is None or type(value) is bool:
        return value
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, int):
        return value if type(value) is int else int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite float is not valid JSON.")
        return value if type(value) is float else float(value)
    if isinstance(value, str):
        return exact_str(value)
    if isinstance(value, MappingProxyType):
        changed = False
        frozen_proxy: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings.")
            fkey = exact_str(key)
            fitem = freeze_json(item)
            if fkey is not key or fitem is not item:
                changed = True
            frozen_proxy[fkey] = fitem
        return MappingProxyType(frozen_proxy) if changed else value
    if isinstance(value, Mapping):
        frozen_dict: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings.")
            frozen_dict[exact_str(key)] = freeze_json(item)
        return MappingProxyType(frozen_dict)
    if isinstance(value, tuple):
        frozen_tuple = tuple(freeze_json(item) for item in value)
        if all(left is right for left, right in zip(frozen_tuple, value, strict=True)):
            return value
        return frozen_tuple
    if isinstance(value, list):
        return tuple(freeze_json(item) for item in value)
    raise TypeError(f"Unsupported non-JSON value of type {type(value).__name__!r}.")


def thaw_json(value: Any) -> Any:
    """Convert a frozen JSON structure into detached standard Python dict/list primitives."""
    if isinstance(value, Mapping):
        return {exact_str(key): thaw_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [thaw_json(item) for item in value]
    return value


def callable_name(obj: Any) -> str:
    """Derive a readable name for a callable or reducer without invoking user code."""
    target = obj
    while isinstance(target, functools.partial):
        target = target.func
    if inspect.ismethod(target):
        owner = _clean_qualname(type(target.__self__))
        func_name = getattr(target.__func__, "__name__", None)
        if isinstance(func_name, str) and func_name:
            return exact_str(f"{owner}.{func_name}")
    if inspect.isroutine(target) or isinstance(target, type):
        if isinstance(target, type):
            return exact_str(_clean_qualname(target))
        name = getattr(target, "__name__", None)
        if isinstance(name, str) and name:
            return exact_str(name)
        qualname = getattr(target, "__qualname__", None)
        if isinstance(qualname, str) and qualname:
            return exact_str(qualname.split("<locals>.")[-1])
    return exact_str(_clean_qualname(type(target)))


def same_annotation(left: Any, right: Any) -> bool:
    """Compare two type annotations safely without coercing unrelated values."""
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    try:
        return bool(left == right)
    except Exception:  # noqa: BLE001 - Annotations may carry arbitrary user objects.
        return False


def format_type(annotation: Any) -> str:
    """Format a Python type annotation into a concise human-readable string."""
    if annotation is None or annotation is type(None):
        return "None"
    if annotation is Any:
        return "Any"
    if annotation is Ellipsis:
        return "..."
    if isinstance(annotation, str):
        text = exact_str(annotation)
        if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
            try:
                unquoted = ast.literal_eval(text)
                if isinstance(unquoted, str):
                    return exact_str(unquoted)
            except (SyntaxError, ValueError):
                pass
        return text
    if isinstance(annotation, ForwardRef):
        return exact_str(annotation.__forward_arg__)
    if isinstance(annotation, TypeAliasType):
        return exact_str(annotation.__name__)
    if isinstance(annotation, (NewType, TypeVar)):
        return exact_str(annotation.__name__)

    origin = get_origin(annotation)
    if origin is not None:
        args = get_args(annotation)
        if origin in _UNIONS:
            return " | ".join(format_type(arg) for arg in args)
        if origin is Literal:
            return f"Literal[{', '.join(repr(arg) for arg in args)}]"
        if origin is Annotated and args:
            return format_type(args[0])
        if origin is Callable:
            if not args:
                return "Callable"
            if len(args) == 2 and args[0] is Ellipsis:
                return f"Callable[..., {format_type(args[1])}]"
            if len(args) == 2 and isinstance(args[0], (list, tuple)):
                params = ", ".join(format_type(param) for param in args[0])
                return f"Callable[[{params}], {format_type(args[1])}]"
        origin_name = format_type(origin)
        if origin is tuple and not args and hasattr(annotation, "__args__"):
            return "tuple[()]"
        if args:
            return f"{origin_name}[{', '.join(format_type(arg) for arg in args)}]"
        return origin_name

    if isinstance(annotation, type):
        return exact_str(_clean_qualname(annotation))

    return exact_str(repr(annotation))


def extract_json_schema(annotation: Any) -> Mapping[str, Any] | None:
    """Extract a frozen standard JSON Schema for an annotation, falling back safely."""
    raw = _extract_raw_schema(annotation)
    if raw is None:
        return None
    return freeze_json(raw)


def wrap_array_schema(item_schema: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Build a frozen array JSON Schema for Map entry inputs, hoisting root $defs."""
    if item_schema is None:
        return freeze_json({"type": "array"})
    raw_item = thaw_json(item_schema)
    defs = raw_item.pop("$defs", None)
    result: dict[str, Any] = {"type": "array", "items": raw_item}
    if isinstance(defs, dict) and defs:
        result["$defs"] = defs
    return freeze_json(result)


def _clean_qualname(cls: type[Any]) -> str:
    qualname = getattr(cls, "__qualname__", None)
    if isinstance(qualname, str) and qualname:
        return qualname.split("<locals>.")[-1]
    return cls.__name__


def _is_type_expression(annotation: Any) -> bool:
    if annotation is None or annotation is type(None):
        return True
    if annotation is Any or isinstance(annotation, str):
        return False
    if isinstance(annotation, (type, TypeAliasType, TypeVar, NewType)):
        return True
    return get_origin(annotation) is not None


def _is_strict_json(value: Any) -> bool:
    if value is None or isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, Mapping):
        return all(isinstance(k, str) and _is_strict_json(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return all(_is_strict_json(v) for v in value)
    return False


def _sanitize_schema_dict(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("Schema keys must be strings.")
            if key in ("default", "example", "examples") and not _is_strict_json(item):
                continue
            cleaned[key] = _sanitize_schema_dict(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize_schema_dict(item) for item in value]
    if not _is_strict_json(value):
        raise ValueError("Schema contains non-JSON primitive.")
    return value


def _extract_raw_schema(annotation: Any) -> dict[str, Any] | None:
    if annotation is None or annotation is type(None):
        return {"type": "null"}
    if not _is_type_expression(annotation):
        return None

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", PydanticJsonSchemaWarning)
            generated = TypeAdapter(annotation).json_schema()
        if isinstance(generated, dict):
            sanitized = _sanitize_schema_dict(generated)
            return sanitized if sanitized else None
    except Exception:  # noqa: BLE001 - Fall back to known outer container shapes.
        return _fallback_container_schema(annotation)

    return None


def _fallback_container_schema(annotation: Any) -> dict[str, Any] | None:
    if isinstance(annotation, TypeAliasType):
        return _extract_raw_schema(annotation.__value__)

    origin = get_origin(annotation)
    if origin is None:
        return None
    args = get_args(annotation)

    if origin is Annotated and args:
        return _extract_raw_schema(args[0])

    if origin in _ARRAY_ORIGINS:
        schema: dict[str, Any] = {"type": "array"}
        if origin in _SET_ORIGINS:
            schema["uniqueItems"] = True
        if len(args) == 1:
            item_schema = _extract_raw_schema(args[0])
            if item_schema is not None:
                schema["items"] = item_schema
        return schema

    if origin is tuple:
        if not args:
            if hasattr(annotation, "__args__"):
                return {"type": "array", "minItems": 0, "maxItems": 0}
            return {"type": "array"}
        if len(args) == 2 and args[1] is Ellipsis:
            schema = {"type": "array"}
            item_schema = _extract_raw_schema(args[0])
            if item_schema is not None:
                schema["items"] = item_schema
            return schema
        return {
            "type": "array",
            "minItems": len(args),
            "maxItems": len(args),
            "prefixItems": [_extract_raw_schema(arg) or {} for arg in args],
        }

    if origin in _OBJECT_ORIGINS and (not args or args[0] in (str, Any)):
        schema = {"type": "object"}
        if len(args) == 2:
            value_schema = _extract_raw_schema(args[1])
            if value_schema is not None:
                schema["additionalProperties"] = value_schema
        return schema

    return None
