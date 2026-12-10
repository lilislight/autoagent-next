"""Own immutable snapshots and convert untyped JSON business values."""

from __future__ import annotations

import math
from collections.abc import (
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    MutableSequence,
    Sequence,
)
from operator import index as index_value
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel

from .errors import ContractError

type JsonValue = (
    None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
)

EMPTY_CONTEXT: Mapping[str, Any] = MappingProxyType({})
_DELETED = object()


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


def _freeze(value: Any, typed: bool, active: set[int], memo: dict[int, Any]) -> Any:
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
    if identity in memo:
        return memo[identity]
    active.add(identity)
    try:

        def child(item: Any) -> Any:
            return _freeze(item, typed, active, memo)

        if kind is _MappingEdit or kind is _ListEdit:
            result = value.snapshot(child)
        elif kind is MappingProxyType:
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
        memo[identity] = result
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


def prepare_context(context: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if context is None:
        return EMPTY_CONTEXT
    if not isinstance(context, Mapping):
        raise ContractError("Invocation context must be a mapping.")
    return freeze(context)


def edit_context(context: Mapping[str, Any]) -> MutableMapping[str, Any]:
    return _MappingEdit(context)


def commit_context(edit: MutableMapping[str, Any]) -> Mapping[str, Any]:
    return freeze(edit)


def context_changes(edit: _MappingEdit, committed: Mapping[str, Any]) -> _OwnedMap:
    """Describe committed top-level replacements and deletions from an edit."""
    replacements = {}
    deleted = []
    for key, value in edit._changes.items():
        if value is _DELETED:
            deleted.append(key)
        else:
            replacements[key] = committed[key]
    for key in edit._children:
        if committed[key] is not edit._base[key]:
            replacements[key] = committed[key]
    return _OwnedMap({"set": _OwnedMap(replacements), "deleted": _FrozenList(deleted)})


def _editable(value: Any) -> Any:
    if isinstance(value, _OwnedMap):
        return _MappingEdit(freeze(value))
    if isinstance(value, _FrozenList):
        return _ListEdit(freeze(value))
    return value


class _MappingEdit(MutableMapping[Any, Any]):
    """Copy only changed mapping layers when a binding succeeds."""

    def __init__(self, base: Mapping[str, Any]) -> None:
        self._base = base
        self._changes: dict[Any, Any] = {}
        self._children: dict[Any, Any] = {}

    def __getitem__(self, key: Any) -> Any:
        if key in self._changes:
            value = self._changes[key]
            if value is _DELETED:
                raise KeyError(key)
            editable = _editable(value)
            if editable is not value:
                self._changes[key] = editable
            return editable
        if key in self._children:
            return self._children[key]
        value = self._base[key]
        editable = _editable(value)
        if editable is not value:
            self._children[key] = editable
        return editable

    def __setitem__(self, key: Any, value: Any) -> None:
        if type(key) is not str:
            raise ContractError("Workflow mapping keys must be strings.")
        self._children.pop(key, None)
        self._changes[key] = value

    def __delitem__(self, key: Any) -> None:
        self[key]
        self._children.pop(key, None)
        if key in self._base:
            self._changes[key] = _DELETED
        else:
            del self._changes[key]

    def __iter__(self) -> Iterator[Any]:
        for key in self._base:
            if self._changes.get(key) is not _DELETED:
                yield key
        for key in self._changes:
            if key not in self._base:
                yield key

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def snapshot(self, freeze_child: Any) -> Mapping[Any, Any]:
        updates = {}
        for key, child in self._children.items():
            frozen = freeze_child(child)
            if frozen is not self._base[key]:
                updates[key] = frozen
        if not updates and not self._changes:
            return self._base
        result = (
            self._base._items.copy()
            if isinstance(self._base, _OwnedMap)
            else dict(self._base)
        )
        result.update(updates)
        for key, value in self._changes.items():
            if value is _DELETED:
                del result[key]
            else:
                result[key] = freeze_child(value)
        return _OwnedMap(result)


class _ListEdit(MutableSequence[Any]):
    def __init__(self, base: _FrozenList) -> None:
        self._base = base
        self._items: list[Any] | None = None
        self._children: dict[int, Any] = {}

    def __getitem__(self, index: int | slice) -> Any:
        if isinstance(index, slice):
            return [self[position] for position in range(*index.indices(len(self)))]
        index = index_value(index)
        if self._items is not None:
            value = self._items[index]
            editable = _editable(value)
            if editable is not value:
                self._items[index] = editable
            return editable
        value = self._base[index]
        position = index if index >= 0 else index + len(self._base)
        if position in self._children:
            value = self._children[position]
        editable = _editable(value)
        if editable is not value:
            self._children[position] = editable
        return editable

    def __setitem__(self, index: int | slice, value: Any) -> None:
        if isinstance(index, slice) or self._items is not None:
            self._mutable_items()[index] = value
            return
        index = index_value(index)
        self._base[index]
        position = index if index >= 0 else index + len(self._base)
        self._children[position] = value

    def __delitem__(self, index: int | slice) -> None:
        del self._mutable_items()[index]

    def __len__(self) -> int:
        return len(self._base) if self._items is None else len(self._items)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, (list, _FrozenList, _ListEdit)):
            return NotImplemented
        return self is other or (
            len(self) == len(other)
            and all(
                left is right or left == right
                for left, right in zip(self, other, strict=True)
            )
        )

    def insert(self, index: int, value: Any) -> None:
        self._mutable_items().insert(index, value)

    def _mutable_items(self) -> list[Any]:
        if self._items is None:
            self._items = list(self._base)
            for index, item in self._children.items():
                self._items[index] = item
            self._children.clear()
        return self._items

    def snapshot(self, freeze_child: Any) -> _FrozenList:
        if self._items is not None:
            return _FrozenList(map(freeze_child, self._items))
        updated = None
        for index, item in self._children.items():
            frozen = freeze_child(item)
            if frozen is not self._base[index]:
                if updated is None:
                    updated = list(self._base)
                updated[index] = frozen
        return self._base if updated is None else _FrozenList(updated)
