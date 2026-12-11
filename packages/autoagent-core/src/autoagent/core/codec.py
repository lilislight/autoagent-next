"""Versioned, opt-in JSON encoding for values and Core records."""

from __future__ import annotations

import json
from base64 import b64decode, b64encode
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime, timedelta, timezone
from math import isfinite
from types import MappingProxyType
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from .contract import UNSET
from .errors import SerializationError

_TAG = "$"
_VERSION = 1
_JSON_SCALARS = (type(None), bool, int, str)


@dataclass(frozen=True, slots=True)
class _Adapter:
    type_id: str
    encode: Callable[[Any], Any]
    decode: Callable[[Any], Any]


class Codec:
    """Convert supported Python values to and from a versioned JSON string."""

    def __init__(self) -> None:
        self._encoders: dict[type, _Adapter] = {}
        self._decoders: dict[str, _Adapter] = {}

    def register[T](
        self,
        value_type: type[T],
        *,
        type_id: str,
        encode: Callable[[T], Any],
        decode: Callable[[Any], T],
    ) -> None:
        """Register a symmetric conversion for an exact Python type."""
        if (
            not isinstance(value_type, type)
            or not callable(encode)
            or not callable(decode)
        ):
            raise TypeError("Codec registration requires a type and two callables.")
        if type(type_id) is not str or not type_id.strip():
            raise ValueError("Codec type ID must be a non-empty string.")
        if value_type in (
            *_JSON_SCALARS,
            float,
            list,
            dict,
            tuple,
            set,
            frozenset,
            bytes,
            UUID,
            date,
            datetime,
            MappingProxyType,
        ):
            raise ValueError(
                f"Cannot override built-in Codec type {value_type.__name__}."
            )
        if value_type in self._encoders or type_id in self._decoders:
            raise ValueError("Codec type or type ID already registered.")
        adapter = _Adapter(type_id, encode, decode)
        self._encoders[value_type] = adapter
        self._decoders[type_id] = adapter

    def dumps(self, value: Any) -> str:
        """Encode a supported value as JSON."""
        return self._dumps("value", value)

    def loads(self, data: str) -> Any:
        """Decode a value from JSON produced by this format."""
        return self._loads("value", data)

    def _dumps(self, kind: str, value: Any, records: tuple[type, ...] = ()) -> str:
        try:
            encoded = self._encode(value, set(), frozenset(records))
            envelope = {"version": _VERSION, "kind": kind, "value": encoded}
            return json.dumps(
                envelope, ensure_ascii=True, allow_nan=False, separators=(",", ":")
            )
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            if isinstance(exc, SerializationError):
                raise
            raise SerializationError(f"Cannot encode {kind}: {exc}") from exc

    def _loads(self, kind: str, data: str, records: tuple[type, ...] = ()) -> Any:
        try:
            envelope = json.loads(
                data, object_pairs_hook=_object, parse_constant=_bad_constant
            )
            if (
                type(envelope) is not dict
                or envelope.keys() != {"version", "kind", "value"}
                or type(envelope["version"]) is not int
                or envelope["version"] != _VERSION
                or envelope["kind"] != kind
            ):
                raise SerializationError(
                    f"Invalid {kind} JSON envelope or format version."
                )
            return self._decode(
                envelope["value"], {record.__name__: record for record in records}
            )
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
            if isinstance(exc, SerializationError):
                raise
            raise SerializationError(f"Cannot decode {kind}: {exc}") from exc

    def _encode(self, value: Any, active: set[int], records: frozenset[type]) -> Any:
        kind = type(value)
        if kind in _JSON_SCALARS or kind is float:
            return value
        if value is UNSET:
            return {_TAG: ["unset"]}
        if kind is bytes:
            return {_TAG: ["bytes", b64encode(value).decode("ascii")]}
        if kind is UUID:
            return {_TAG: ["uuid", value.hex]}
        if kind is date:
            return {_TAG: ["date", value.isoformat()]}
        if kind is datetime:
            return {_TAG: ["datetime", *_datetime_record(value)]}

        identity = id(value)
        if identity in active:
            raise SerializationError("Circular reference in JSON value.")
        active.add(identity)
        try:
            if kind in (list, tuple, set, frozenset):
                items = [self._encode(item, active, records) for item in value]
                return items if kind is list else {_TAG: [kind.__name__, items]}
            if kind in (dict, MappingProxyType):
                if (
                    kind is dict
                    and _TAG not in value
                    and all(type(key) is str for key in value)
                ):
                    return {
                        key: self._encode(item, active, records)
                        for key, item in value.items()
                    }
                pairs = [
                    [
                        self._encode(key, active, records),
                        self._encode(item, active, records),
                    ]
                    for key, item in value.items()
                ]
                return {_TAG: ["dict" if kind is dict else "mapping", pairs]}
            if kind in records:
                data = [
                    self._encode(getattr(value, field.name), active, records)
                    for field in fields(kind)
                ]
                return {_TAG: ["core", kind.__name__, data]}
            adapter = self._encoders.get(kind)
            if adapter is None:
                raise SerializationError(
                    f"No JSON Codec registered for {kind.__name__}."
                )
            try:
                data = adapter.encode(value)
            except Exception as exc:
                raise SerializationError(
                    f"Could not encode registered type {adapter.type_id!r}."
                ) from exc
            return {
                _TAG: ["custom", adapter.type_id, self._encode(data, active, records)]
            }
        finally:
            active.remove(identity)

    def _decode(self, value: Any, records: dict[str, type]) -> Any:
        kind = type(value)
        if kind in _JSON_SCALARS:
            return value
        if kind is float:
            if not isfinite(value):
                raise SerializationError("Non-finite JSON float.")
            return value
        if kind is list:
            return [self._decode(item, records) for item in value]
        if _TAG not in value:
            return {key: self._decode(item, records) for key, item in value.items()}
        if len(value) != 1 or type(value[_TAG]) is not list:
            raise SerializationError("Invalid JSON type marker.")

        match value[_TAG]:
            case ["unset"]:
                return UNSET
            case ["tuple" | "set" | "frozenset" as tag, list(items)]:
                values = [self._decode(item, records) for item in items]
                collection = {"tuple": tuple, "set": set, "frozenset": frozenset}[tag](
                    values
                )
                if len(collection) != len(values):
                    raise SerializationError("Duplicate items in encoded set.")
                return collection
            case ["dict" | "mapping" as tag, list(items)]:
                pairs = {}
                for item in items:
                    if type(item) is not list or len(item) != 2:
                        raise SerializationError("Invalid JSON mapping entry.")
                    key = self._decode(item[0], records)
                    if key in pairs:
                        raise SerializationError("Duplicate key in encoded mapping.")
                    pairs[key] = self._decode(item[1], records)
                return pairs if tag == "dict" else MappingProxyType(pairs)
            case ["bytes", str(data)]:
                return b64decode(data, validate=True)
            case ["uuid", str(data)]:
                return UUID(hex=data)
            case ["date", str(data)]:
                return date.fromisoformat(data)
            case ["datetime", str(data), fold, zone]:
                return _decode_datetime(data, fold, zone)
            case ["core", str(name), list(data)] if name in records:
                record = records[name]
                if len(data) != len(fields(record)):
                    raise SerializationError(f"Invalid field count for {name}.")
                return record(*(self._decode(item, records) for item in data))
            case ["custom", str(name), data] if name in self._decoders:
                adapter = self._decoders[name]
                decoded = self._decode(data, records)
                try:
                    return adapter.decode(decoded)
                except Exception as exc:
                    raise SerializationError(
                        f"Could not decode registered type {name!r}."
                    ) from exc
            case _:
                raise SerializationError("Unknown or malformed JSON type marker.")


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise SerializationError("Duplicate JSON object key.")
    return result


def _bad_constant(constant: str) -> Any:
    raise SerializationError(f"Invalid JSON constant {constant}.")


def _datetime_record(value: datetime) -> tuple[str, int, list[str] | None]:
    zone = value.tzinfo
    if zone is None:
        data = None
    elif type(zone) is timezone:
        data = ["offset", value.tzname()]
    elif type(zone) is ZoneInfo and zone.key is not None:
        data = ["zone", zone.key]
    else:
        raise SerializationError("Cannot preserve this datetime timezone.")
    return value.isoformat(), value.fold, data


def _decode_datetime(data: str, fold: int, zone: Any) -> datetime:
    value = datetime.fromisoformat(data)
    if type(fold) is not int or fold not in (0, 1):
        raise SerializationError("Invalid datetime fold.")
    offset = value.utcoffset()
    match zone:
        case None if offset is None:
            return value.replace(fold=fold)
        case ["offset", str(name)] if offset is not None:
            tz = (
                UTC
                if (offset, name) == (timedelta(0), "UTC")
                else timezone(offset, name)
            )
            return value.replace(tzinfo=tz, fold=fold)
        case ["zone", str(key)] if offset is not None:
            candidate = value.replace(tzinfo=ZoneInfo(key), fold=fold)
            if candidate.utcoffset() == offset:
                return candidate
    raise SerializationError("Invalid or incompatible datetime timezone.")


_DEFAULT_CODEC = Codec()
