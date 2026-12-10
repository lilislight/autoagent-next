"""Own immutable snapshots and convert untyped JSON business values."""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel

from .errors import ContractError

type JsonValue = (
    None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
)

EMPTY_CONTEXT: MappingProxyType[str, Any] = MappingProxyType({})


class _FrozenList(Sequence[Any]):
    """Read-only list whose backing tuple stays private."""

    __slots__ = ("_items", "_typed")

    def __init__(self, items: Iterable[Any], *, typed: bool = False) -> None:
        values = tuple(items)
        object.__setattr__(self, "_items", values)
        object.__setattr__(
            self, "_typed", typed and any(_contains_model(item) for item in values)
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Workflow snapshots are read-only.")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Workflow snapshots are read-only.")

    def __getitem__(self, index: int | slice) -> Any:
        item = self._items[index]
        return (
            _FrozenList(item, typed=self._typed) if isinstance(index, slice) else item
        )

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._items)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _FrozenList):
            return self._items == other._items
        if isinstance(other, list):
            return self._items == tuple(other)
        return NotImplemented


class _OwnedMap(Mapping[str, Any]):
    """Read-only owned mapping with an unexposed backing dictionary."""

    __slots__ = ("__weakref__", "_items", "_typed")

    def __init__(self, items: dict[str, Any], *, typed: bool = False) -> None:
        object.__setattr__(self, "_items", MappingProxyType(items))
        object.__setattr__(
            self,
            "_typed",
            typed and any(_contains_model(item) for item in items.values()),
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Workflow snapshots are read-only.")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Workflow snapshots are read-only.")

    def __getitem__(self, key: str) -> Any:
        return self._items[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def items(self):
        return self._items.items()


class _FrozenModel:
    __slots__ = ("__weakref__", "_fields_set", "_model_type", "_values")

    def __init__(self, model: BaseModel, values: _OwnedMap) -> None:
        object.__setattr__(self, "_model_type", type(model))
        object.__setattr__(self, "_values", values)
        object.__setattr__(self, "_fields_set", frozenset(model.model_fields_set))

    def __getattr__(self, name: str) -> Any:
        try:
            return self._values[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Workflow snapshots are read-only.")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Workflow snapshots are read-only.")

    def __eq__(self, other: object) -> bool:
        if isinstance(other, BaseModel):
            return self._model_type is type(other) and self._values == model_values(
                other
            )
        if isinstance(other, _FrozenModel):
            return (
                self._model_type is other._model_type and self._values == other._values
            )
        return NotImplemented

    def model_dump(self, **options: Any) -> dict[str, Any]:
        """Dump a detached copy using the DTO's ordinary Pydantic options."""
        return BaseModel.model_dump(materialize(self), **options)


def _contains_model(value: Any) -> bool:
    return isinstance(value, _FrozenModel) or (
        isinstance(value, (_OwnedMap, _FrozenList)) and value._typed
    )


def model_values(value: BaseModel) -> dict[str, Any]:
    """Read canonical field names and JSON extras without running serializers."""
    fields = type(value).model_fields
    extra = value.model_extra or {}
    if extra:
        reserved = set(fields)
        for info in fields.values():
            reserved.update(
                alias
                for alias in (info.alias, info.validation_alias)
                if isinstance(alias, str)
            )
        if not reserved.isdisjoint(extra):
            raise ContractError("Model extras cannot shadow fields or aliases.")
    return {
        **{name: getattr(value, name) for name in fields if hasattr(value, name)},
        **extra,
    }


def freeze(value: Any, *, typed: bool = False) -> Any:
    """Own a JSON tree, optionally allowing models validated by a contract."""
    kind = type(value)
    if kind is str or kind is int or kind is bool or value is None:
        return value
    return _freeze(value, typed, set(), {})


def _freeze(
    value: Any,
    typed: bool,
    active: set[int],
    memo: dict[int, tuple[Any, Any]],
) -> Any:
    kind = type(value)
    if kind is str or kind is int or kind is bool or value is None:
        return value
    if kind is float:
        if not math.isfinite(value):
            raise ContractError("Workflow numbers must be finite.")
        return value
    if (kind is _FrozenList or kind is _OwnedMap) and (typed or not value._typed):
        return value
    if kind is _FrozenModel:
        if typed:
            return value
        raise ContractError(
            "An untyped workflow value cannot contain a model. Encode it with its contract."
        )

    identity = id(value)
    if identity in active:
        raise ContractError("Workflow values cannot contain reference cycles.")
    cached = memo.get(identity)
    if cached is not None:
        return cached[1]
    active.add(identity)
    try:

        def child(item: Any) -> Any:
            return _freeze(item, typed, active, memo)

        if kind is MappingProxyType:
            items = {}
            for key, item in _proxy_items(value):
                if type(key) is not str:
                    raise ContractError("Workflow mapping keys must be strings.")
                items[key] = child(item)
            result = _OwnedMap(items, typed=typed)
        elif kind is dict or kind is _OwnedMap:
            if any(type(key) is not str for key in value):
                raise ContractError("Workflow mapping keys must be strings.")
            result = _OwnedMap(
                {key: child(item) for key, item in value.items()}, typed=typed
            )
        elif kind is list or kind is _FrozenList:
            result = _FrozenList(map(child, value), typed=typed)
        elif typed and isinstance(value, BaseModel):
            values = model_values(value)
            fields = type(value).model_fields
            result = _FrozenModel(
                value,
                _OwnedMap(
                    {
                        key: child(item)
                        if key in fields
                        else _freeze(item, False, active, {})
                        for key, item in values.items()
                    },
                    typed=True,
                ),
            )
        else:
            name = type.__getattribute__(kind, "__name__")
            raise ContractError(f"{name} is not a supported workflow value.")
        # Keep the source object alive for the capture duration so CPython
        # cannot reuse its id() for later dynamically created temporary values.
        memo[identity] = (value, result)
        return result
    finally:
        active.remove(identity)


def _proxy_items(value: MappingProxyType[str, Any]) -> Iterator[tuple[str, Any]]:
    # A mapping proxy can delegate iteration and pair unpacking to user code.
    try:
        if any(type(key) is not str for key in value):
            raise ContractError("Workflow mapping keys must be strings.")
        for pair in value.items():
            key, item = pair
            yield key, item
    except ContractError:
        raise
    except Exception as exc:
        raise ContractError("Could not read workflow mapping items.") from exc


def materialize(value: Any) -> Any:
    """Build fresh Python business objects from an owned snapshot."""
    return _unpack(value, record=False)


def typed_record(value: Any) -> JsonValue:
    """Encode an owned, contract-validated value using canonical field names."""
    return _unpack(value, record=True)


def _unpack(value: Any, *, record: bool) -> Any:
    if isinstance(value, _FrozenModel):
        fields = _unpack(value._values, record=record)
        if record:
            return fields
        return BaseModel.model_construct.__func__(
            value._model_type, _fields_set=set(value._fields_set), **fields
        )
    if isinstance(value, _OwnedMap):
        return {key: _unpack(item, record=record) for key, item in value.items()}
    if isinstance(value, _FrozenList):
        return [_unpack(item, record=record) for item in value]
    return value


def serialize_value(value: JsonValue) -> JsonValue:
    """Return a detached, JSON-compatible record for an untyped value."""
    return materialize(freeze(value))


def deserialize_value(record: JsonValue) -> JsonValue:
    """Check and detach an untyped JSON record."""
    return serialize_value(record)


def prepare_context(context: Mapping[str, Any] | None) -> dict[str, Any]:
    """Capture an Invocation's initial top-level live Context dictionary."""
    if context is None:
        return {}
    if not isinstance(context, Mapping):
        raise ContractError("Invocation context must be a mapping.")
    active = {id(context)}
    memo: dict[int, tuple[Any, Any]] = {}
    items = (
        _proxy_items(context) if type(context) is MappingProxyType else context.items()
    )
    result: dict[str, Any] = {}
    for key, value in items:
        if type(key) is not str:
            raise ContractError("Workflow mapping keys must be strings.")
        result[key] = _freeze(value, False, active, memo)
    return result


def prepare_context_patch(
    sets: Any, deletes: Any
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Validate and capture an OutputBinding top-level patch before commit."""
    if not isinstance(sets, Mapping):
        raise ContractError("ContextPatch.set must be a mapping.")
    prepared_set: dict[str, Any] = {}
    if sets:
        active = {id(sets)}
        memo: dict[int, tuple[Any, Any]] = {}
        items = _proxy_items(sets) if type(sets) is MappingProxyType else sets.items()
        for key, value in items:
            if type(key) is not str:
                raise ContractError("Workflow mapping keys must be strings.")
            prepared_set[key] = _freeze(value, False, active, memo)

    if isinstance(deletes, (str, bytes, bytearray, Mapping)) or not isinstance(
        deletes, Iterable
    ):
        raise ContractError("ContextPatch.delete must be an iterable of string keys.")
    prepared_delete: list[str] = []
    seen: set[str] = set()
    for key in deletes:
        if type(key) is not str:
            raise ContractError("Workflow mapping keys must be strings.")
        if key in prepared_set:
            raise ContractError(f"ContextPatch cannot both set and delete key {key!r}.")
        if key not in seen:
            seen.add(key)
            prepared_delete.append(key)

    return prepared_set, tuple(prepared_delete)
