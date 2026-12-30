"""Unified synchronous Codec for persisting and viewing Host execution data."""

from __future__ import annotations

import base64
import dataclasses
import importlib
import inspect
import math
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from types import MappingProxyType, UnionType
from typing import Annotated, Any, Protocol, Union, get_args, get_origin, overload
from uuid import UUID

from pydantic import BaseModel, TypeAdapter, ValidationError

from autoagent.core import (
    ErrorInfo,
    LoopIteration,
    RuntimeEventTiming,
    SuspensionInfo,
)

from .errors import CodecError

_MARKER = "__aa__"
_MISSING = object()

_BUILTIN_CORE_TYPES: dict[str, type[Any]] = {
    f"{cls.__module__}:{cls.__qualname__}": cls
    for cls in (LoopIteration, ErrorInfo, RuntimeEventTiming, SuspensionInfo)
}

_NON_FINITE_FLOATS: dict[str, float] = {
    "nan": float("nan"),
    "inf": float("inf"),
    "-inf": float("-inf"),
}

_SCALAR_LEAF_TYPES = (
    bool,
    Enum,
    int,
    float,
    str,
    bytes,
    datetime,
    date,
    time,
    timedelta,
    UUID,
    Decimal,
    PurePath,
)


@dataclass(frozen=True, slots=True)
class DegradedValue:
    """Marker produced when decoding a value degraded during non-strict encoding."""

    type: str
    reason: str


class Codec(Protocol):
    """Synchronous codec protocol for encoding, decoding, and JSON display views."""

    def encode(self, value: Any, *, strict: bool = False) -> Any:
        """Capture and encode ``value`` into an independent JSON-compatible structure."""
        ...

    @overload
    def decode[T](self, value: Any, as_type: type[T]) -> T: ...

    @overload
    def decode(self, value: Any, as_type: None = None) -> Any: ...

    def decode(self, value: Any, as_type: Any = None) -> Any:
        """Decode ``value`` using embedded type metadata and/or explicit ``as_type``."""
        ...

    def json_view(self, value: Any) -> Any:
        """Project encoded data to plain display JSON without loading business classes."""
        ...


@dataclass(slots=True)
class _EncodeState:
    strict: bool
    ancestors: set[int] = field(default_factory=set)
    counts: dict[int, int] = field(default_factory=dict)
    emitted: dict[int, int] = field(default_factory=dict)
    next_ref_id: int = 1
    custom_dicts: dict[int, Mapping[str, Any]] = field(default_factory=dict)
    keepalive: list[Any] = field(default_factory=list)


@dataclass(slots=True)
class _DecodeState:
    refs: dict[int, Any] = field(default_factory=dict)
    shared_ids: set[int] = field(default_factory=set)


@dataclass(slots=True)
class _ViewState:
    defs: dict[int, Mapping[str, Any]]
    max_depth: int
    budget: int
    active_refs: set[int] = field(default_factory=set)


def _type_path(cls: type[Any]) -> str:
    return f"{cls.__module__}:{cls.__qualname__}"


def _is_valid_dotted_ident(text: str) -> bool:
    return (
        isinstance(text, str)
        and bool(text)
        and all(part.isidentifier() for part in text.split("."))
    )


def _is_valid_module_name(text: str) -> bool:
    if not isinstance(text, str) or not text:
        return False
    return all(
        bool(part) and ":" not in part and not any(ch.isspace() for ch in part)
        for part in text.split(".")
    )


def _module_matches_prefix(module_name: str, prefix: str) -> bool:
    return module_name == prefix or module_name.startswith(f"{prefix}.")


def _has_class_from_dict(cls: type[Any]) -> bool:
    try:
        raw_attr = inspect.getattr_static(cls, "from_dict")
    except AttributeError:
        return False
    if isinstance(raw_attr, (classmethod, staticmethod)):
        return True
    bound = getattr(cls, "from_dict", None)
    if not callable(bound):
        return False
    try:
        inspect.signature(bound).bind({})
    except (TypeError, ValueError):
        return False
    return True


def _has_instance_to_dict(obj: Any) -> bool:
    return not isinstance(obj, type) and callable(getattr(obj, "to_dict", None))


def _check_locatable(cls: type[Any], path: str) -> str:
    module_name = getattr(cls, "__module__", None)
    qualname = getattr(cls, "__qualname__", None)
    if (
        not isinstance(module_name, str)
        or not isinstance(qualname, str)
        or "<locals>" in qualname
        or not _is_valid_module_name(module_name)
        or not _is_valid_dotted_ident(qualname)
    ):
        raise CodecError(
            f"Type {module_name!r}:{qualname!r} at {path} is not locatable "
            "for strict encoding."
        )
    module = sys.modules.get(module_name)
    if module is None:
        raise CodecError(
            f"Module {module_name!r} for type {module_name}:{qualname} at {path} "
            "is not loaded."
        )
    target: Any = module
    for part in qualname.split("."):
        target = getattr(target, part, _MISSING)
        if target is _MISSING:
            raise CodecError(
                f"Type {module_name}:{qualname} at {path} is not locatable on its module."
            )
    if target is not cls:
        raise CodecError(
            f"Type {module_name}:{qualname} at {path} does not resolve back to the "
            "original class."
        )
    return f"{module_name}:{qualname}"


def _parse_type_path(type_str: Any, path: str) -> tuple[str, str]:
    if not isinstance(type_str, str) or ":" not in type_str:
        raise CodecError(f"Invalid type identifier {type_str!r} at {path}.")
    module_name, qualname = type_str.split(":", 1)
    if not _is_valid_module_name(module_name) or not _is_valid_dotted_ident(qualname):
        raise CodecError(f"Invalid type identifier {type_str!r} at {path}.")
    if any(
        part.startswith("__") and part.endswith("__") for part in qualname.split(".")
    ):
        raise CodecError(f"Forbidden dunder attribute in type {type_str!r} at {path}.")
    return module_name, qualname


def _is_trackable_ref(obj: Any) -> bool:
    """Return True for container/object types that participate in shared references."""
    obj_type = type(obj)
    if obj_type in (list, dict, set) or isinstance(obj, BaseModel):
        return True
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        # Built-in hashable Core value dataclasses (e.g. LoopIteration in keys) need no ref IDs.
        return obj_type not in (
            LoopIteration,
            ErrorInfo,
            RuntimeEventTiming,
            SuspensionInfo,
        )
    return _has_instance_to_dict(obj)


def _same_value_without_coercion(expected: Any, actual: Any) -> bool:
    """Verify Pydantic/dataclass validation did not coerce or alter a shared value."""
    if expected is actual:
        return True
    if type(expected) is not type(actual):
        return False
    if isinstance(expected, (list, tuple)):
        return len(expected) == len(actual) and all(
            _same_value_without_coercion(e, a)
            for e, a in zip(expected, actual, strict=True)
        )
    if isinstance(expected, dict):
        return expected.keys() == actual.keys() and all(
            _same_value_without_coercion(expected[k], actual[k]) for k in expected
        )
    if isinstance(expected, (set, frozenset)):
        return expected == actual
    if isinstance(expected, BaseModel):
        return all(
            _same_value_without_coercion(getattr(expected, name), getattr(actual, name))
            for name in type(expected).model_fields
        ) and _same_value_without_coercion(
            expected.model_extra or {}, actual.model_extra or {}
        )
    if dataclasses.is_dataclass(expected) and not isinstance(expected, type):
        return all(
            _same_value_without_coercion(
                getattr(expected, f.name), getattr(actual, f.name)
            )
            for f in dataclasses.fields(expected)
        )
    if isinstance(expected, float) and math.isnan(expected):
        return isinstance(actual, float) and math.isnan(actual)
    return bool(expected == actual)


def _contains_shared_id(value: Any, shared_ids: set[int], seen: set[int]) -> bool:
    obj_id = id(value)
    if obj_id in shared_ids:
        return True
    if obj_id in seen:
        return False
    if isinstance(value, (list, tuple, set, frozenset)):
        seen.add(obj_id)
        return any(_contains_shared_id(item, shared_ids, seen) for item in value)
    if isinstance(value, dict):
        seen.add(obj_id)
        return any(
            _contains_shared_id(k, shared_ids, seen)
            or _contains_shared_id(v, shared_ids, seen)
            for k, v in value.items()
        )
    if isinstance(value, BaseModel):
        seen.add(obj_id)
        return any(
            _contains_shared_id(getattr(value, name), shared_ids, seen)
            for name in type(value).model_fields
        )
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        seen.add(obj_id)
        return any(
            _contains_shared_id(getattr(value, f.name), shared_ids, seen)
            for f in dataclasses.fields(value)
            if hasattr(value, f.name)
        )
    return False


def _reconcile_shared(
    expected: Any, actual: Any, shared_ids: set[int], path: str
) -> Any:
    """Restore shared container identities after validation, rejecting coerced ones."""
    if id(expected) in shared_ids:
        if expected is actual:
            return actual
        if not _same_value_without_coercion(expected, actual):
            raise CodecError(
                f"Validation transformed shared object at {path}; "
                "cannot preserve shared reference reliably."
            )
        return expected
    if expected is actual or not _contains_shared_id(expected, shared_ids, set()):
        return actual
    if type(expected) is not type(actual):
        raise CodecError(
            f"Validation changed container type from {type(expected).__name__} to "
            f"{type(actual).__name__} at {path}; cannot preserve nested shared reference."
        )
    if type(expected) is list:
        if len(expected) != len(actual):
            raise CodecError(
                f"Validation changed list length at {path}; cannot preserve shared reference."
            )
        for idx, (exp_item, act_item) in enumerate(zip(expected, actual, strict=True)):
            actual[idx] = _reconcile_shared(
                exp_item, act_item, shared_ids, f"{path}[{idx}]"
            )
        return actual
    if type(expected) is tuple:
        if len(expected) != len(actual):
            raise CodecError(
                f"Validation changed tuple length at {path}; cannot preserve shared reference."
            )
        return tuple(
            _reconcile_shared(exp_item, act_item, shared_ids, f"{path}[{idx}]")
            for idx, (exp_item, act_item) in enumerate(
                zip(expected, actual, strict=True)
            )
        )
    if type(expected) is dict:
        if expected.keys() != actual.keys():
            raise CodecError(
                f"Validation changed dict keys at {path}; cannot preserve shared reference."
            )
        for k in expected:
            actual[k] = _reconcile_shared(
                expected[k], actual[k], shared_ids, f"{path}[{k!r}]"
            )
        return actual
    if isinstance(expected, BaseModel):
        for name in type(expected).model_fields:
            reconciled = _reconcile_shared(
                getattr(expected, name),
                getattr(actual, name),
                shared_ids,
                f"{path}.{name}",
            )
            if reconciled is not getattr(actual, name):
                object.__setattr__(actual, name, reconciled)
        return actual
    if dataclasses.is_dataclass(expected) and not isinstance(expected, type):
        for f in dataclasses.fields(expected):
            if hasattr(expected, f.name) and hasattr(actual, f.name):
                reconciled = _reconcile_shared(
                    getattr(expected, f.name),
                    getattr(actual, f.name),
                    shared_ids,
                    f"{path}.{f.name}",
                )
                if reconciled is not getattr(actual, f.name):
                    object.__setattr__(actual, f.name, reconciled)
        return actual
    return actual


class DefaultCodec:
    """Default JSON-compatible Codec with shared-reference preservation and trust boundaries.

    Default automatic decoding admission rules (when ``as_type`` is ``None``):
    - Built-in JSON primitives, containers (``list``, ``dict``, ``tuple``, ``set``,
      ``frozenset``), ``bytes``, ``datetime``/``date``/``time``/``timedelta``,
      ``UUID``, ``Decimal``, ``Path``/``PurePath``, and public AutoAgent Core types
      (``LoopIteration``, ``ErrorInfo``, ``RuntimeEventTiming``, ``SuspensionInfo``)
      are always allowed.
    - Application types (``Enum``, Pydantic ``BaseModel``, ``dataclass``, and custom
      ``to_dict``/``from_dict`` classes) are NOT admitted merely because their module
      is present in ``sys.modules``. Configure ``trusted_modules`` with module prefix
      names (matched strictly on dotted segment boundaries, e.g. ``"myapp.models"``)
      or ``trusted_types`` for explicit already-loaded classes; no per-class
      registration is required when using ``trusted_modules``.
    - Passing explicit ``as_type`` to ``decode`` uses that target type directly
      without importing the module named in the payload; nested automatic decoding
      still enforces the configured trust boundary.
    """

    def __init__(
        self,
        *,
        trusted_modules: Iterable[str] = (),
        trusted_types: Iterable[type[Any]] = (),
        max_json_view_depth: int = 64,
        max_json_view_nodes: int = 10_000,
    ) -> None:
        prefixes: list[str] = []
        for prefix in trusted_modules:
            if not _is_valid_module_name(prefix):
                raise ValueError(f"Invalid trusted module prefix: {prefix!r}")
            prefixes.append(prefix)
        self._trusted_modules: tuple[str, ...] = tuple(prefixes)

        explicit_types: dict[str, type[Any]] = {}
        for cls in trusted_types:
            if not isinstance(cls, type):
                raise TypeError(f"trusted_types entries must be types, got {cls!r}")
            explicit_types[_type_path(cls)] = cls
        self._trusted_types: dict[str, type[Any]] = explicit_types

        if type(max_json_view_depth) is not int or max_json_view_depth <= 0:
            raise ValueError("max_json_view_depth must be a positive integer.")
        if type(max_json_view_nodes) is not int or max_json_view_nodes <= 0:
            raise ValueError("max_json_view_nodes must be a positive integer.")
        self._max_json_view_depth = max_json_view_depth
        self._max_json_view_nodes = max_json_view_nodes

    @property
    def trusted_modules(self) -> tuple[str, ...]:
        """Configured trusted module prefixes for automatic type restoration."""
        return self._trusted_modules

    # ------------------------------------------------------------------
    # Encode
    # ------------------------------------------------------------------

    def encode(self, value: Any, *, strict: bool = False) -> Any:
        """Encode ``value`` into an independent JSON-compatible data structure."""
        state = _EncodeState(strict=strict)
        self._scan_refs(value, "$", state)
        state.ancestors.clear()
        return self._encode_node(value, "$", state)

    def _scan_refs(self, value: Any, path: str, state: _EncodeState) -> None:
        if value is None or isinstance(value, _SCALAR_LEAF_TYPES):
            return

        obj_id = id(value)
        if obj_id in state.ancestors:
            if state.strict:
                raise CodecError(
                    f"Circular reference detected at {path} "
                    f"(type {_type_path(type(value))})."
                )
            return

        if _is_trackable_ref(value):
            if obj_id in state.counts:
                state.counts[obj_id] += 1
                return
            state.counts[obj_id] = 1
            state.keepalive.append(value)

        state.ancestors.add(obj_id)
        try:
            obj_type = type(value)
            if obj_type in (list, tuple, set, frozenset):
                for idx, item in enumerate(value):
                    self._scan_refs(item, f"{path}[{idx}]", state)
            elif obj_type is dict or isinstance(value, MappingProxyType):
                for k, v in value.items():
                    self._scan_refs(k, f"{path}.<key:{k!r}>", state)
                    self._scan_refs(v, f"{path}[{k!r}]", state)
            elif isinstance(value, BaseModel):
                for name in type(value).model_fields:
                    self._scan_refs(getattr(value, name), f"{path}.{name}", state)
                if value.model_extra:
                    for name, extra_val in value.model_extra.items():
                        self._scan_refs(extra_val, f"{path}.{name}", state)
            elif dataclasses.is_dataclass(value) and not isinstance(value, type):
                for f in dataclasses.fields(value):
                    if hasattr(value, f.name):
                        self._scan_refs(
                            getattr(value, f.name), f"{path}.{f.name}", state
                        )
            elif _has_instance_to_dict(value):
                try:
                    raw = value.to_dict()
                except Exception as exc:
                    if state.strict:
                        raise CodecError(
                            f"to_dict() failed for {_type_path(type(value))} "
                            f"at {path}: {exc}"
                        ) from exc
                    return
                if not isinstance(raw, Mapping):
                    if state.strict:
                        raise CodecError(
                            f"to_dict() for {_type_path(type(value))} at {path} "
                            f"must return a mapping, got {type(raw).__name__}."
                        )
                    return
                raw_to_scan = (
                    raw
                    if type(raw) is dict or isinstance(raw, MappingProxyType)
                    else dict(raw)
                )
                state.custom_dicts[obj_id] = raw_to_scan
                state.keepalive.append(raw_to_scan)
                self._scan_refs(raw_to_scan, f"{path}.to_dict()", state)
        finally:
            state.ancestors.discard(obj_id)

    def _encode_node(self, value: Any, path: str, state: _EncodeState) -> Any:
        # 1. Primitive & enum scalars (check bool before int; Enum before int/str).
        if value is None or type(value) is bool or type(value) is str:
            return value
        if isinstance(value, Enum):
            cls = type(value)
            type_str = _check_locatable(cls, path) if state.strict else _type_path(cls)
            return {
                _MARKER: "enum",
                "type": type_str,
                "value": self._encode_node(value.value, f"{path}.value", state),
            }
        if type(value) is int:
            return value
        if type(value) is float:
            if math.isfinite(value):
                return value
            if math.isnan(value):
                return {_MARKER: "float", "value": "nan"}
            return {_MARKER: "float", "value": "inf" if value > 0 else "-inf"}
        if type(value) is bytes:
            return {_MARKER: "bytes", "value": base64.b64encode(value).decode("ascii")}
        if type(value) is datetime:
            return {_MARKER: "datetime", "value": value.isoformat()}
        if type(value) is date:
            return {_MARKER: "date", "value": value.isoformat()}
        if type(value) is time:
            return {_MARKER: "time", "value": value.isoformat()}
        if type(value) is timedelta:
            return {
                _MARKER: "timedelta",
                "days": value.days,
                "seconds": value.seconds,
                "microseconds": value.microseconds,
            }
        if type(value) is UUID:
            return {_MARKER: "uuid", "value": str(value)}
        if type(value) is Decimal:
            return {_MARKER: "decimal", "value": str(value)}
        if isinstance(value, PurePath):
            if isinstance(value, Path):
                kind = "path"
            elif type(value) is PurePosixPath:
                kind = "posix"
            elif type(value) is PureWindowsPath:
                kind = "windows"
            else:
                kind = "path"
            return {_MARKER: "path", "kind": kind, "value": str(value)}

        # 2. Cycle & shared-reference checks.
        obj_id = id(value)
        if obj_id in state.ancestors:
            if state.strict:
                raise CodecError(
                    f"Circular reference detected at {path} "
                    f"(type {_type_path(type(value))})."
                )
            return {
                _MARKER: "degraded",
                "type": _type_path(type(value)),
                "reason": "circular reference",
            }
        if obj_id in state.emitted:
            return {_MARKER: "ref", "id": state.emitted[obj_id]}

        ref_id: int | None = None
        if state.counts.get(obj_id, 0) > 1:
            ref_id = state.next_ref_id
            state.next_ref_id += 1
            state.emitted[obj_id] = ref_id

        state.ancestors.add(obj_id)
        try:
            obj_type = type(value)

            # 3. Built-in containers.
            if obj_type is list:
                items = [
                    self._encode_node(item, f"{path}[{idx}]", state)
                    for idx, item in enumerate(value)
                ]
                if ref_id is not None:
                    return {_MARKER: "list", "id": ref_id, "items": items}
                return items

            if obj_type is tuple:
                return {
                    _MARKER: "tuple",
                    "items": [
                        self._encode_node(item, f"{path}[{idx}]", state)
                        for idx, item in enumerate(value)
                    ],
                }

            if obj_type is set:
                encoded_set: dict[str, Any] = {
                    _MARKER: "set",
                    "items": [
                        self._encode_node(item, f"{path}[{idx}]", state)
                        for idx, item in enumerate(value)
                    ],
                }
                if ref_id is not None:
                    encoded_set["id"] = ref_id
                return encoded_set

            if obj_type is frozenset:
                return {
                    _MARKER: "frozenset",
                    "items": [
                        self._encode_node(item, f"{path}[{idx}]", state)
                        for idx, item in enumerate(value)
                    ],
                }

            if obj_type is dict or isinstance(value, MappingProxyType):
                if (
                    ref_id is None
                    and all(type(k) is str for k in value)
                    and _MARKER not in value
                ):
                    return {
                        k: self._encode_node(v, f"{path}[{k!r}]", state)
                        for k, v in value.items()
                    }
                encoded_dict: dict[str, Any] = {
                    _MARKER: "dict",
                    "items": [
                        [
                            self._encode_node(k, f"{path}.<key:{k!r}>", state),
                            self._encode_node(v, f"{path}[{k!r}]", state),
                        ]
                        for k, v in value.items()
                    ],
                }
                if ref_id is not None:
                    encoded_dict["id"] = ref_id
                return encoded_dict

            # 4. Pydantic BaseModel (read raw field references directly, never model_dump).
            if isinstance(value, BaseModel):
                cls = type(value)
                type_str = (
                    _check_locatable(cls, path) if state.strict else _type_path(cls)
                )
                envelope: dict[str, Any] = {
                    _MARKER: "pydantic",
                    "type": type_str,
                    "fields": {
                        name: self._encode_node(
                            getattr(value, name), f"{path}.{name}", state
                        )
                        for name in cls.model_fields
                    },
                }
                if value.model_extra:
                    envelope["extra"] = {
                        name: self._encode_node(extra_val, f"{path}.{name}", state)
                        for name, extra_val in value.model_extra.items()
                    }
                if ref_id is not None:
                    envelope["id"] = ref_id
                return envelope

            # 5. Dataclass instances (read raw attributes directly, never asdict).
            if dataclasses.is_dataclass(value) and not isinstance(value, type):
                cls = type(value)
                type_str = (
                    _check_locatable(cls, path) if state.strict else _type_path(cls)
                )
                envelope = {
                    _MARKER: "dataclass",
                    "type": type_str,
                    "fields": {
                        f.name: self._encode_node(
                            getattr(value, f.name), f"{path}.{f.name}", state
                        )
                        for f in dataclasses.fields(value)
                        if hasattr(value, f.name)
                    },
                }
                if ref_id is not None:
                    envelope["id"] = ref_id
                return envelope

            # 6. Custom to_dict / from_dict objects.
            if _has_instance_to_dict(value):
                cls = type(value)
                if state.strict:
                    type_str = _check_locatable(cls, path)
                    if not _has_class_from_dict(cls):
                        raise CodecError(
                            f"Type {type_str} at {path} defines to_dict() but lacks "
                            "class-level from_dict(data) required for strict encoding."
                        )
                else:
                    type_str = _type_path(cls)

                raw_dict = state.custom_dicts.get(obj_id)
                if raw_dict is None:
                    if state.strict:
                        raise CodecError(
                            f"Failed to export mapping via to_dict() for {type_str} at {path}."
                        )
                    return {
                        _MARKER: "degraded",
                        "type": type_str,
                        "reason": "to_dict() failed or returned non-mapping",
                    }
                envelope = {
                    _MARKER: "custom",
                    "type": type_str,
                    "data": self._encode_node(raw_dict, f"{path}.to_dict()", state),
                }
                if ref_id is not None:
                    envelope["id"] = ref_id
                return envelope

            # 7. Unsupported value.
            if state.strict:
                raise CodecError(
                    f"Unsupported type {_type_path(type(value))} at {path} "
                    "in strict encoding."
                )
            return {
                _MARKER: "degraded",
                "type": _type_path(type(value)),
                "reason": "unsupported type",
            }
        finally:
            state.ancestors.discard(obj_id)

    # ------------------------------------------------------------------
    # Decode
    # ------------------------------------------------------------------

    @overload
    def decode[T](self, value: Any, as_type: type[T]) -> T: ...

    @overload
    def decode(self, value: Any, as_type: None = None) -> Any: ...

    def decode(self, value: Any, as_type: Any = None) -> Any:
        """Decode encoded or plain JSON ``value`` back to native Python values."""
        return self._decode_node(value, as_type, "$", _DecodeState())

    @staticmethod
    def _register_ref(
        node: Mapping[str, Any], obj: Any, state: _DecodeState, path: str
    ) -> Any:
        if "id" in node:
            ref_id = node["id"]
            if type(ref_id) is not int or ref_id in state.refs:
                raise CodecError(f"Invalid or duplicate ref id {ref_id!r} at {path}.")
            state.refs[ref_id] = obj
            state.shared_ids.add(id(obj))
        return obj

    def _resolve_trusted_class(
        self, type_str: Any, expected_kind: str, path: str
    ) -> type[Any]:
        module_name, qualname = _parse_type_path(type_str, path)
        full_path = f"{module_name}:{qualname}"

        cls: type[Any] | None = _BUILTIN_CORE_TYPES.get(full_path)
        if cls is None:
            cls = self._trusted_types.get(full_path)

        if cls is None:
            if not any(
                _module_matches_prefix(module_name, prefix)
                for prefix in self._trusted_modules
            ):
                raise CodecError(
                    f"Untrusted type {full_path!r} at {path}; configure "
                    "trusted_modules or pass explicit as_type."
                )
            module = sys.modules.get(module_name)
            if module is None:
                try:
                    module = importlib.import_module(module_name)
                except Exception as exc:
                    raise CodecError(
                        f"Failed to import module {module_name!r} for {full_path!r} "
                        f"at {path}: {exc}"
                    ) from exc
            target: Any = module
            for part in qualname.split("."):
                target = getattr(target, part, _MISSING)
                if target is _MISSING:
                    raise CodecError(
                        f"Type {full_path!r} at {path} no longer exists on module "
                        f"{module_name!r}."
                    )
            if not isinstance(target, type):
                raise CodecError(
                    f"Resolved target {full_path!r} at {path} is not a class."
                )
            defining_module = getattr(target, "__module__", "")
            if not any(
                _module_matches_prefix(defining_module, prefix)
                for prefix in self._trusted_modules
            ):
                raise CodecError(
                    f"Resolved class {full_path!r} at {path} is defined in untrusted "
                    f"module {defining_module!r}."
                )
            cls = target

        self._verify_class_kind(cls, expected_kind, path)
        return cls

    @staticmethod
    def _verify_class_kind(
        target_cls: type[Any], expected_kind: str, path: str
    ) -> None:
        if expected_kind == "enum" and not issubclass(target_cls, Enum):
            raise CodecError(
                f"Type {_type_path(target_cls)} at {path} is not an Enum subclass."
            )
        if expected_kind == "pydantic" and not issubclass(target_cls, BaseModel):
            raise CodecError(
                f"Type {_type_path(target_cls)} at {path} is not a Pydantic BaseModel."
            )
        if expected_kind == "dataclass" and not dataclasses.is_dataclass(target_cls):
            raise CodecError(
                f"Type {_type_path(target_cls)} at {path} is not a dataclass."
            )
        if expected_kind == "custom" and not _has_class_from_dict(target_cls):
            raise CodecError(
                f"Type {_type_path(target_cls)} at {path} does not provide class-level "
                "from_dict(data)."
            )

    def _match_explicit_class(
        self, payload_type: Any, as_type: Any, expected_kind: str, path: str
    ) -> type[Any]:
        """Resolve an explicit ``as_type`` directly without importing payload's module."""
        module_name, qualname = _parse_type_path(payload_type, path)
        full_path = f"{module_name}:{qualname}"

        origin = get_origin(as_type)
        if origin is Annotated:
            return self._match_explicit_class(
                payload_type, get_args(as_type)[0], expected_kind, path
            )
        if origin in (Union, UnionType):
            for member in get_args(as_type):
                m_origin = get_origin(member)
                candidate = get_args(member)[0] if m_origin is Annotated else member
                if isinstance(candidate, type) and _type_path(candidate) == full_path:
                    self._verify_class_kind(candidate, expected_kind, path)
                    return candidate
            raise CodecError(
                f"Type conflict at {path}: payload type {full_path!r} does not match "
                f"explicit target {as_type!r}."
            )

        if not isinstance(as_type, type):
            raise CodecError(
                f"Type conflict at {path}: payload type {full_path!r} cannot be "
                f"decoded as {as_type!r}."
            )
        expected_path = _type_path(as_type)
        if expected_path != full_path:
            raise CodecError(
                f"Type conflict at {path}: payload has type {full_path!r}, "
                f"explicit as_type is {expected_path!r}."
            )
        self._verify_class_kind(as_type, expected_kind, path)
        return as_type

    def _decode_node(
        self, value: Any, as_type: Any, path: str, state: _DecodeState
    ) -> Any:
        if isinstance(value, Mapping) and _MARKER in value:
            return self._decode_tagged(value, as_type, path, state)
        if as_type is not None:
            return self._decode_plain_as_type(value, as_type, path, state)
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if isinstance(value, list):
            return [
                self._decode_node(item, None, f"{path}[{idx}]", state)
                for idx, item in enumerate(value)
            ]
        if isinstance(value, Mapping):
            return {
                k: self._decode_node(v, None, f"{path}[{k!r}]", state)
                for k, v in value.items()
            }
        raise CodecError(
            f"Unexpected non-JSON value of type {type(value).__name__} at {path}."
        )

    def _decode_tagged(
        self, node: Mapping[str, Any], as_type: Any, path: str, state: _DecodeState
    ) -> Any:
        tag = node[_MARKER]

        if tag == "ref":
            ref_id = node.get("id")
            if type(ref_id) is not int or ref_id not in state.refs:
                raise CodecError(f"Unresolved reference id {ref_id!r} at {path}.")
            target = state.refs[ref_id]
            if as_type is not None:
                self._check_decoded_against_as_type(target, as_type, path)
            return target

        if tag == "degraded":
            if as_type is not None and as_type is not DegradedValue:
                raise CodecError(
                    f"Cannot decode degraded value ({node.get('type')!r}) at {path} "
                    f"as {as_type!r}."
                )
            return DegradedValue(
                type=str(node.get("type", "unknown")),
                reason=str(node.get("reason", "degraded")),
            )

        if tag in ("enum", "pydantic", "dataclass", "custom"):
            cls = (
                self._match_explicit_class(node.get("type"), as_type, tag, path)
                if as_type is not None
                else self._resolve_trusted_class(node.get("type"), tag, path)
            )
            if tag == "enum":
                raw_val = self._decode_node(
                    node.get("value"), None, f"{path}.value", state
                )
                try:
                    return cls(raw_val)
                except ValueError as exc:
                    raise CodecError(
                        f"Invalid enum value {raw_val!r} for {_type_path(cls)} "
                        f"at {path}: {exc}"
                    ) from exc
            if tag == "pydantic":
                return self._decode_pydantic(cls, node, path, state)
            if tag == "dataclass":
                return self._decode_dataclass(cls, node, path, state)

            raw_data = self._decode_node(node.get("data"), None, f"{path}.data", state)
            if not isinstance(raw_data, Mapping):
                raise CodecError(
                    f"Custom payload data for {_type_path(cls)} at {path} must be a mapping."
                )
            try:
                instance = cls.from_dict(
                    raw_data if type(raw_data) is dict else dict(raw_data)
                )
            except Exception as exc:
                raise CodecError(
                    f"from_dict() failed for {_type_path(cls)} at {path}: {exc}"
                ) from exc
            return self._register_ref(node, instance, state, path)

        decoded: Any
        if tag == "list":
            raw_items = node.get("items")
            if not isinstance(raw_items, list):
                raise CodecError(f"Invalid list payload at {path}.")
            result_list = [
                self._decode_node(item, None, f"{path}[{idx}]", state)
                for idx, item in enumerate(raw_items)
            ]
            decoded = self._register_ref(node, result_list, state, path)
        elif tag == "tuple":
            raw_items = node.get("items")
            if not isinstance(raw_items, list):
                raise CodecError(f"Invalid tuple payload at {path}.")
            decoded = tuple(
                self._decode_node(item, None, f"{path}[{idx}]", state)
                for idx, item in enumerate(raw_items)
            )
        elif tag == "set":
            raw_items = node.get("items")
            if not isinstance(raw_items, list):
                raise CodecError(f"Invalid set payload at {path}.")
            result_set = {
                self._decode_node(item, None, f"{path}[{idx}]", state)
                for idx, item in enumerate(raw_items)
            }
            decoded = self._register_ref(node, result_set, state, path)
        elif tag == "frozenset":
            raw_items = node.get("items")
            if not isinstance(raw_items, list):
                raise CodecError(f"Invalid frozenset payload at {path}.")
            decoded = frozenset(
                self._decode_node(item, None, f"{path}[{idx}]", state)
                for idx, item in enumerate(raw_items)
            )
        elif tag == "dict":
            raw_items = node.get("items")
            if not isinstance(raw_items, list):
                raise CodecError(f"Invalid dict payload at {path}.")
            result_dict: dict[Any, Any] = {}
            for idx, pair in enumerate(raw_items):
                if not isinstance(pair, list) or len(pair) != 2:
                    raise CodecError(f"Invalid dict item at {path}[{idx}].")
                dk = self._decode_node(pair[0], None, f"{path}[{idx}].key", state)
                dv = self._decode_node(pair[1], None, f"{path}[{dk!r}]", state)
                result_dict[dk] = dv
            decoded = self._register_ref(node, result_dict, state, path)
        elif tag == "float":
            raw_val = node.get("value")
            if not isinstance(raw_val, str) or raw_val not in _NON_FINITE_FLOATS:
                raise CodecError(f"Invalid float marker {raw_val!r} at {path}.")
            decoded = _NON_FINITE_FLOATS[raw_val]
        elif tag == "bytes":
            raw_val = node.get("value")
            if not isinstance(raw_val, str):
                raise CodecError(f"Invalid bytes payload at {path}.")
            try:
                decoded = base64.b64decode(raw_val.encode("ascii"), validate=True)
            except Exception as exc:
                raise CodecError(f"Invalid base64 bytes at {path}: {exc}") from exc
        elif tag == "datetime":
            decoded = self._parse_iso(datetime.fromisoformat, node.get("value"), path)
        elif tag == "date":
            decoded = self._parse_iso(date.fromisoformat, node.get("value"), path)
        elif tag == "time":
            decoded = self._parse_iso(time.fromisoformat, node.get("value"), path)
        elif tag == "timedelta":
            days, seconds, microseconds = (
                node.get("days"),
                node.get("seconds"),
                node.get("microseconds"),
            )
            if not (
                type(days) is int and type(seconds) is int and type(microseconds) is int
            ):
                raise CodecError(f"Invalid timedelta payload at {path}.")
            decoded = timedelta(days=days, seconds=seconds, microseconds=microseconds)
        elif tag == "uuid":
            raw_val = node.get("value")
            if not isinstance(raw_val, str):
                raise CodecError(f"Invalid UUID payload at {path}.")
            try:
                decoded = UUID(raw_val)
            except ValueError as exc:
                raise CodecError(f"Invalid UUID at {path}: {exc}") from exc
        elif tag == "decimal":
            raw_val = node.get("value")
            if not isinstance(raw_val, str):
                raise CodecError(f"Invalid Decimal payload at {path}.")
            try:
                decoded = Decimal(raw_val)
            except InvalidOperation as exc:
                raise CodecError(f"Invalid Decimal at {path}: {exc}") from exc
        elif tag == "path":
            raw_val = node.get("value")
            kind = node.get("kind", "path")
            if not isinstance(raw_val, str):
                raise CodecError(f"Invalid Path payload at {path}.")
            if kind == "posix":
                decoded = PurePosixPath(raw_val)
            elif kind == "windows":
                decoded = PureWindowsPath(raw_val)
            elif kind == "path":
                decoded = Path(raw_val)
            else:
                raise CodecError(f"Unknown Path kind {kind!r} at {path}.")
        else:
            raise CodecError(f"Unknown codec tag {tag!r} at {path}.")

        if as_type is not None:
            self._check_decoded_against_as_type(decoded, as_type, path)
        return decoded

    def _decode_pydantic(
        self,
        cls: type[BaseModel],
        node: Mapping[str, Any],
        path: str,
        state: _DecodeState,
    ) -> BaseModel:
        raw_fields = node.get("fields")
        if not isinstance(raw_fields, Mapping):
            raise CodecError(f"Invalid Pydantic fields payload at {path}.")
        decoded_fields: dict[str, Any] = {
            name: self._decode_node(val, None, f"{path}.{name}", state)
            for name, val in raw_fields.items()
        }
        raw_extra = node.get("extra")
        if raw_extra is not None:
            if not isinstance(raw_extra, Mapping):
                raise CodecError(f"Invalid Pydantic extra payload at {path}.")
            for name, val in raw_extra.items():
                decoded_fields[name] = self._decode_node(
                    val, None, f"{path}.{name}", state
                )

        try:
            validated = cls.model_validate(decoded_fields, by_name=True)
        except ValidationError as exc:
            raise CodecError(
                f"Pydantic validation failed for {_type_path(cls)} at {path}: {exc}"
            ) from exc

        if state.shared_ids:
            for name, expected_val in decoded_fields.items():
                if name in cls.model_fields:
                    actual_val = getattr(validated, name)
                    reconciled = _reconcile_shared(
                        expected_val, actual_val, state.shared_ids, f"{path}.{name}"
                    )
                    if reconciled is not actual_val:
                        object.__setattr__(validated, name, reconciled)
                elif (
                    validated.model_extra is not None and name in validated.model_extra
                ):
                    actual_val = validated.model_extra[name]
                    reconciled = _reconcile_shared(
                        expected_val, actual_val, state.shared_ids, f"{path}.{name}"
                    )
                    if reconciled is not actual_val:
                        validated.model_extra[name] = reconciled

        return self._register_ref(node, validated, state, path)

    def _decode_dataclass(
        self, cls: type[Any], node: Mapping[str, Any], path: str, state: _DecodeState
    ) -> Any:
        raw_fields = node.get("fields")
        if not isinstance(raw_fields, Mapping):
            raise CodecError(f"Invalid dataclass fields payload at {path}.")
        decoded_fields: dict[str, Any] = {
            name: self._decode_node(val, None, f"{path}.{name}", state)
            for name, val in raw_fields.items()
        }
        dc_fields = {f.name: f for f in dataclasses.fields(cls)}
        init_kwargs = {
            name: val
            for name, val in decoded_fields.items()
            if name in dc_fields and dc_fields[name].init
        }
        try:
            instance = cls(**init_kwargs)
        except Exception as exc:
            raise CodecError(
                f"Failed to construct dataclass {_type_path(cls)} at {path}: {exc}"
            ) from exc

        for name, val in decoded_fields.items():
            if name in dc_fields and not dc_fields[name].init:
                object.__setattr__(instance, name, val)

        if state.shared_ids:
            for name, expected_val in decoded_fields.items():
                if name in dc_fields and hasattr(instance, name):
                    actual_val = getattr(instance, name)
                    reconciled = _reconcile_shared(
                        expected_val, actual_val, state.shared_ids, f"{path}.{name}"
                    )
                    if reconciled is not actual_val:
                        object.__setattr__(instance, name, reconciled)

        return self._register_ref(node, instance, state, path)

    def _decode_plain_as_type(
        self, value: Any, as_type: Any, path: str, state: _DecodeState
    ) -> Any:
        decoded_inner = self._decode_node(value, None, path, state)
        if get_origin(as_type) is not None:
            try:
                return TypeAdapter(as_type).validate_python(decoded_inner)
            except ValidationError as exc:
                raise CodecError(
                    f"Failed to decode value at {path} as {as_type!r}: {exc}"
                ) from exc

        if as_type is Any:
            return decoded_inner
        if as_type is type(None):
            if decoded_inner is not None:
                raise CodecError(
                    f"Expected None at {path}, got {type(decoded_inner).__name__}."
                )
            return None
        if as_type in (bool, int, str, list, dict):
            if type(decoded_inner) is not as_type:
                raise CodecError(
                    f"Expected {as_type.__name__} at {path}, "
                    f"got {type(decoded_inner).__name__}."
                )
            return decoded_inner
        if as_type is float:
            if type(decoded_inner) not in (int, float):
                raise CodecError(
                    f"Expected float at {path}, got {type(decoded_inner).__name__}."
                )
            return float(decoded_inner)
        if as_type in (tuple, set, frozenset):
            if not isinstance(decoded_inner, list):
                raise CodecError(
                    f"Expected JSON array for {as_type.__name__} at {path}, "
                    f"got {type(decoded_inner).__name__}."
                )
            return as_type(decoded_inner)
        if as_type is bytes:
            if not isinstance(decoded_inner, str):
                raise CodecError(f"Expected base64 string for bytes at {path}.")
            try:
                return base64.b64decode(decoded_inner.encode("ascii"), validate=True)
            except Exception as exc:
                raise CodecError(f"Invalid base64 bytes at {path}: {exc}") from exc
        if as_type is datetime:
            return self._parse_iso(datetime.fromisoformat, decoded_inner, path)
        if as_type is date:
            return self._parse_iso(date.fromisoformat, decoded_inner, path)
        if as_type is time:
            return self._parse_iso(time.fromisoformat, decoded_inner, path)
        if as_type is timedelta:
            if isinstance(decoded_inner, Mapping):
                days = decoded_inner.get("days", 0)
                seconds = decoded_inner.get("seconds", 0)
                microseconds = decoded_inner.get("microseconds", 0)
                if (
                    type(days) is int
                    and type(seconds) is int
                    and type(microseconds) is int
                ):
                    return timedelta(
                        days=days, seconds=seconds, microseconds=microseconds
                    )
            if type(decoded_inner) in (int, float):
                return timedelta(seconds=decoded_inner)
            raise CodecError(f"Invalid timedelta value at {path}.")
        if as_type is UUID:
            if not isinstance(decoded_inner, str):
                raise CodecError(f"Expected string for UUID at {path}.")
            try:
                return UUID(decoded_inner)
            except ValueError as exc:
                raise CodecError(f"Invalid UUID at {path}: {exc}") from exc
        if as_type is Decimal:
            if not isinstance(decoded_inner, (str, int, float)) or isinstance(
                decoded_inner, bool
            ):
                raise CodecError(f"Expected string or number for Decimal at {path}.")
            try:
                return Decimal(str(decoded_inner))
            except InvalidOperation as exc:
                raise CodecError(f"Invalid Decimal at {path}: {exc}") from exc
        if isinstance(as_type, type) and issubclass(as_type, PurePath):
            if not isinstance(decoded_inner, str):
                raise CodecError(f"Expected string for {as_type.__name__} at {path}.")
            return as_type(decoded_inner)
        if isinstance(as_type, type) and issubclass(as_type, Enum):
            try:
                return as_type(decoded_inner)
            except ValueError as exc:
                raise CodecError(
                    f"Invalid value {decoded_inner!r} for enum {_type_path(as_type)} "
                    f"at {path}: {exc}"
                ) from exc
        if isinstance(as_type, type) and issubclass(as_type, BaseModel):
            if not isinstance(decoded_inner, Mapping):
                raise CodecError(
                    f"Expected mapping for Pydantic model {_type_path(as_type)} at {path}."
                )
            try:
                return as_type.model_validate(
                    decoded_inner, by_alias=True, by_name=True
                )
            except ValidationError as exc:
                raise CodecError(
                    f"Pydantic validation failed for {_type_path(as_type)} at {path}: {exc}"
                ) from exc
        if isinstance(as_type, type) and dataclasses.is_dataclass(as_type):
            if not isinstance(decoded_inner, Mapping):
                raise CodecError(
                    f"Expected mapping for dataclass {_type_path(as_type)} at {path}."
                )
            try:
                return TypeAdapter(as_type).validate_python(decoded_inner)
            except ValidationError as exc:
                raise CodecError(
                    f"Dataclass validation failed for {_type_path(as_type)} at {path}: {exc}"
                ) from exc
        if isinstance(as_type, type) and _has_class_from_dict(as_type):
            if not isinstance(decoded_inner, Mapping):
                raise CodecError(
                    f"Expected mapping for {_type_path(as_type)}.from_dict() at {path}."
                )
            try:
                return as_type.from_dict(dict(decoded_inner))
            except Exception as exc:
                raise CodecError(
                    f"from_dict() failed for {_type_path(as_type)} at {path}: {exc}"
                ) from exc

        raise CodecError(f"Unsupported decode target type {as_type!r} at {path}.")

    @staticmethod
    def _check_decoded_against_as_type(decoded: Any, as_type: Any, path: str) -> None:
        if as_type is Any:
            return
        if get_origin(as_type) is not None:
            try:
                TypeAdapter(as_type).validate_python(decoded)
            except ValidationError as exc:
                raise CodecError(
                    f"Type conflict at {path}: decoded {type(decoded).__name__} "
                    f"does not satisfy {as_type!r}: {exc}"
                ) from exc
            return
        if as_type is int and type(decoded) is bool:
            raise CodecError(f"Type conflict at {path}: expected int, got bool.")
        if as_type is date and isinstance(decoded, datetime):
            raise CodecError(f"Type conflict at {path}: expected date, got datetime.")
        if isinstance(as_type, type) and not isinstance(decoded, as_type):
            raise CodecError(
                f"Type conflict at {path}: decoded {type(decoded).__name__} "
                f"is not an instance of {as_type.__name__}."
            )

    @staticmethod
    def _parse_iso(parser: Any, raw: Any, path: str) -> Any:
        if not isinstance(raw, str):
            raise CodecError(
                f"Expected ISO string at {path}, got {type(raw).__name__}."
            )
        try:
            return parser(raw)
        except ValueError as exc:
            raise CodecError(f"Invalid ISO value {raw!r} at {path}: {exc}") from exc

    # ------------------------------------------------------------------
    # JSON View (no business class loading, no recovery methods)
    # ------------------------------------------------------------------

    def json_view(self, value: Any) -> Any:
        """Project encoded data to plain display JSON without loading business classes.

        Non-cyclic shared references are expanded transparently with no internal markers.
        Raises ``CodecError`` if a cyclic reference, depth beyond ``max_json_view_depth``,
        or expanded node count beyond ``max_json_view_nodes`` is encountered.
        """
        defs: dict[int, Mapping[str, Any]] = {}
        self._collect_defs(value, defs)
        state = _ViewState(
            defs=defs,
            max_depth=self._max_json_view_depth,
            budget=self._max_json_view_nodes,
        )
        return self._project_view(value, 0, state)

    def _collect_defs(self, value: Any, defs: dict[int, Mapping[str, Any]]) -> None:
        if isinstance(value, list):
            for item in value:
                self._collect_defs(item, defs)
            return
        if not isinstance(value, Mapping):
            return
        if _MARKER not in value:
            for v in value.values():
                self._collect_defs(v, defs)
            return

        tag = value[_MARKER]
        if tag != "ref" and type(value.get("id")) is int:
            defs[value["id"]] = value
        if tag in ("list", "tuple", "set", "frozenset"):
            items = value.get("items")
            if isinstance(items, list):
                for item in items:
                    self._collect_defs(item, defs)
        elif tag == "dict":
            items = value.get("items")
            if isinstance(items, list):
                for pair in items:
                    if isinstance(pair, list) and len(pair) == 2:
                        self._collect_defs(pair[0], defs)
                        self._collect_defs(pair[1], defs)
        elif tag in ("pydantic", "dataclass"):
            for section in ("fields", "extra"):
                mapping = value.get(section)
                if isinstance(mapping, Mapping):
                    for v in mapping.values():
                        self._collect_defs(v, defs)
        elif tag == "custom":
            self._collect_defs(value.get("data"), defs)
        elif tag == "enum":
            self._collect_defs(value.get("value"), defs)

    def _project_view(self, value: Any, depth: int, state: _ViewState) -> Any:
        if depth > state.max_depth:
            raise CodecError(
                f"json_view exceeded maximum nesting depth ({state.max_depth})."
            )
        state.budget -= 1
        if state.budget < 0:
            raise CodecError(
                f"json_view exceeded maximum expanded node limit "
                f"({self._max_json_view_nodes})."
            )

        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if isinstance(value, list):
            return [self._project_view(item, depth + 1, state) for item in value]
        if not isinstance(value, Mapping):
            raise CodecError(
                f"Unexpected non-JSON value of type {type(value).__name__} in json_view."
            )
        if _MARKER not in value:
            return {
                str(k): self._project_view(v, depth + 1, state)
                for k, v in value.items()
            }

        tag = value[_MARKER]
        if tag == "ref":
            ref_id = value.get("id")
            if type(ref_id) is not int or ref_id not in state.defs:
                raise CodecError(f"Unresolved reference id {ref_id!r} in json_view.")
            if ref_id in state.active_refs:
                raise CodecError(f"Cyclic reference id {ref_id!r} in json_view.")
            return self._project_view(state.defs[ref_id], depth + 1, state)

        own_ref_id = value.get("id") if type(value.get("id")) is int else None
        if own_ref_id is not None:
            if own_ref_id in state.active_refs:
                raise CodecError(f"Cyclic reference id {own_ref_id!r} in json_view.")
            state.active_refs.add(own_ref_id)
        try:
            return self._project_tagged_body(tag, value, depth, state)
        finally:
            if own_ref_id is not None:
                state.active_refs.discard(own_ref_id)

    def _project_tagged_body(
        self, tag: Any, value: Mapping[str, Any], depth: int, state: _ViewState
    ) -> Any:
        if tag in ("list", "tuple", "set", "frozenset"):
            items = value.get("items")
            if not isinstance(items, list):
                raise CodecError(f"Invalid {tag} payload in json_view.")
            return [self._project_view(item, depth + 1, state) for item in items]

        if tag == "dict":
            items = value.get("items")
            if not isinstance(items, list):
                raise CodecError("Invalid dict payload in json_view.")
            pairs: list[tuple[Any, Any]] = []
            all_str_keys = True
            for pair in items:
                if not isinstance(pair, list) or len(pair) != 2:
                    raise CodecError("Invalid dict item in json_view.")
                pk = self._project_view(pair[0], depth + 1, state)
                pv = self._project_view(pair[1], depth + 1, state)
                if type(pk) is not str:
                    all_str_keys = False
                pairs.append((pk, pv))
            if all_str_keys:
                return {k: v for k, v in pairs}
            return [{"key": k, "value": v} for k, v in pairs]

        if tag in (
            "float",
            "bytes",
            "datetime",
            "date",
            "time",
            "uuid",
            "decimal",
            "path",
        ):
            return value.get("value")

        if tag == "timedelta":
            return {
                "days": value.get("days"),
                "seconds": value.get("seconds"),
                "microseconds": value.get("microseconds"),
            }

        if tag == "enum":
            return self._project_view(value.get("value"), depth + 1, state)

        if tag in ("pydantic", "dataclass"):
            fields_map = value.get("fields")
            if not isinstance(fields_map, Mapping):
                raise CodecError(f"Invalid {tag} fields payload in json_view.")
            projected: dict[str, Any] = {
                str(k): self._project_view(v, depth + 1, state)
                for k, v in fields_map.items()
            }
            extra_map = value.get("extra")
            if isinstance(extra_map, Mapping):
                for k, v in extra_map.items():
                    projected[str(k)] = self._project_view(v, depth + 1, state)
            return projected

        if tag == "custom":
            return self._project_view(value.get("data"), depth + 1, state)

        if tag == "degraded":
            return {
                "degraded": True,
                "type": value.get("type", "unknown"),
                "reason": value.get("reason", "degraded"),
            }

        raise CodecError(f"Unknown codec tag {tag!r} in json_view.")
