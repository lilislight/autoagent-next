"""Isolate business values and share immutable workflow snapshots."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, MutableMapping, MutableSequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from operator import index as index_value
from types import MappingProxyType
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from .errors import ContractError

EMPTY_CONTEXT: Mapping[str, Any] = MappingProxyType({})
_ATOMIC = {
    type(None),
    bool,
    int,
    float,
    str,
    bytes,
    Decimal,
    date,
    datetime,
    time,
    timedelta,
    UUID,
}
_DELETED = object()


class _FrozenList(tuple):
    """Preserve list identity at the boundary while exposing a read-only sequence."""

    __slots__ = ()


class _FrozenSet(frozenset):
    __slots__ = ()


class _FrozenByteArray(bytes):
    pass


class _FrozenModel:
    __slots__ = ("__weakref__", "_extra", "_fields", "_fields_set", "_model_type")

    def __init__(
        self,
        model: BaseModel,
        fields: Mapping[str, Any],
        extra: Mapping[str, Any] | None,
    ) -> None:
        object.__setattr__(self, "_model_type", type(model))
        object.__setattr__(self, "_fields", fields)
        object.__setattr__(self, "_extra", extra)
        object.__setattr__(self, "_fields_set", frozenset(model.model_fields_set))

    def __getattr__(self, name: str) -> Any:
        if name in self._fields:
            return self._fields[name]
        if self._extra is not None and name in self._extra:
            return self._extra[name]
        raise AttributeError(name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Workflow model snapshots are read-only.")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Workflow model snapshots are read-only.")

    def __eq__(self, other: object) -> bool:
        if isinstance(other, BaseModel):
            other = freeze(other)
        if not isinstance(other, _FrozenModel):
            return NotImplemented
        return (
            self._model_type is other._model_type
            and self._fields == other._fields
            and self._extra == other._extra
        )

    def model_dump(self, **options: Any) -> Any:
        """Export a separate Python value with Pydantic's dump options."""
        return materialize(self).model_dump(**options)


def freeze(value: Any) -> Any:
    """Take ownership without copying values that are already immutable."""
    if type(value) in _ATOMIC:
        return value
    return _freeze(value, set(), {})


def _freeze(value: Any, active: set[int], memo: dict[int, Any]) -> Any:
    kind = type(value)
    if kind in _ATOMIC or isinstance(value, Enum):
        return value
    if isinstance(
        value, (_FrozenList, _FrozenSet, _FrozenByteArray, _OwnedMap, _FrozenModel)
    ):
        return value
    identity = id(value)
    if identity in active:
        raise ContractError("Workflow values cannot contain reference cycles.")
    if identity in memo:
        return memo[identity]
    active.add(identity)
    try:

        def item(child: Any) -> Any:
            return _freeze(child, active, memo)

        if isinstance(value, (_MappingEdit, _ListEdit)):
            result = value.snapshot(item)
        elif isinstance(value, Mapping):
            if any(
                key_type not in (str, int, bool, float, bytes)
                for key_type in map(type, value)
            ):
                raise ContractError(
                    "Workflow mapping keys must be immutable scalar values."
                )
            result = _OwnedMap({key: item(child) for key, child in value.items()})
        elif isinstance(value, list):
            result = _FrozenList(map(item, value))
        elif isinstance(value, tuple):
            result = tuple(map(item, value))
        elif isinstance(value, set):
            result = _FrozenSet(map(item, value))
        elif isinstance(value, frozenset):
            result = frozenset(map(item, value))
        elif isinstance(value, BaseModel):
            fields = {
                name: item(value.__dict__[name])
                for name in type(value).model_fields
                if name in value.__dict__
            }
            extra = None if value.model_extra is None else item(value.model_extra)
            result = _FrozenModel(value, _OwnedMap(fields), extra)
        elif isinstance(value, bytearray):
            result = _FrozenByteArray(value)
        else:
            raise ContractError(
                f"{kind.__name__} cannot be isolated as a workflow value."
            )
        memo[identity] = result
        return result
    finally:
        active.remove(identity)


def materialize(value: Any) -> Any:
    """Build fresh mutable business objects for an operator attempt or caller."""
    if type(value) in _ATOMIC:
        return value
    return _materialize(value, {})


def _materialize(value: Any, memo: dict[int, Any]) -> Any:
    identity = id(value)
    if identity in memo:
        return memo[identity]

    def item(child: Any) -> Any:
        return _materialize(child, memo)

    if isinstance(value, _OwnedMap):
        result = {key: item(child) for key, child in value.items()}
    elif isinstance(value, _FrozenModel):
        # The snapshot already stores canonical field names. Passing those
        # names to model_construct would resolve aliases a second time.
        result = object.__new__(value._model_type)
        BaseModel.__setstate__(
            result,
            {
                "__dict__": {
                    name: item(child) for name, child in value._fields.items()
                },
                "__pydantic_extra__": item(value._extra),
                "__pydantic_fields_set__": set(value._fields_set),
                "__pydantic_private__": None,
            },
        )
        if value._model_type.__pydantic_post_init__ is not None:
            result.model_post_init(None)
    elif isinstance(value, _FrozenList):
        result = list(map(item, value))
    elif isinstance(value, tuple):
        result = tuple(map(item, value))
    elif isinstance(value, _FrozenSet):
        result = set(map(item, value))
    elif isinstance(value, frozenset):
        result = frozenset(map(item, value))
    elif isinstance(value, _FrozenByteArray):
        result = bytearray(value)
    else:
        return value
    memo[identity] = result
    return result


class _OwnedMap(Mapping[Any, Any]):
    """A mapping known to contain only runtime-owned immutable values."""

    __slots__ = ("__weakref__", "_items")

    def __init__(self, items: dict[Any, Any]) -> None:
        object.__setattr__(self, "_items", MappingProxyType(items))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Workflow snapshots are read-only.")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Workflow snapshots are read-only.")

    def __getitem__(self, key: Any) -> Any:
        return self._items[key]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)


def prepare_context(context: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if context is None:
        return EMPTY_CONTEXT
    if not isinstance(context, Mapping) or any(type(key) is not str for key in context):
        raise ContractError("Invocation context must be a mapping with string keys.")
    return freeze(context)


def edit_context(context: Mapping[str, Any]) -> MutableMapping[str, Any]:
    return _MappingEdit(context, context_root=True)


def commit_context(edit: MutableMapping[str, Any]) -> Mapping[str, Any]:
    return freeze(edit)


def _editable(value: Any) -> Any:
    if isinstance(value, _OwnedMap):
        return _MappingEdit(value)
    if isinstance(value, _FrozenList):
        return _ListEdit(value)
    return value


class _MappingEdit(MutableMapping[Any, Any]):
    """Copy only changed mapping layers when a binding succeeds."""

    def __init__(self, base: Mapping[Any, Any], *, context_root: bool = False) -> None:
        self._base = base
        self._changes: dict[Any, Any] = {}
        self._children: dict[Any, Any] = {}
        self._context_root = context_root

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
        if self._context_root and type(key) is not str:
            raise ContractError("Invocation context keys must be strings.")
        if type(key) not in (str, int, bool, float, bytes):
            raise ContractError(
                "Workflow mapping keys must be immutable scalar values."
            )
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
