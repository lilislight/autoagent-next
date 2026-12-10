"""Own detached native business values and prepare live Context patches."""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Mapping
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel

from .errors import ContractError

type JsonValue = (
    None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
)

EMPTY_CONTEXT: MappingProxyType[str, Any] = MappingProxyType({})


def _check_model_extras(model_type: type[BaseModel], extra: dict[str, Any]) -> None:
    fields = model_type.model_fields
    reserved = set(fields)
    for info in fields.values():
        reserved.update(
            alias
            for alias in (info.alias, info.validation_alias)
            if isinstance(alias, str)
        )
    if not reserved.isdisjoint(extra):
        raise ContractError("Model extras cannot shadow fields or aliases.")


def model_values(value: BaseModel) -> dict[str, Any]:
    """Read canonical field names and JSON extras without running serializers."""
    model_type = type(value)
    fields = model_type.model_fields
    extra = value.model_extra or {}
    if extra:
        _check_model_extras(model_type, extra)
    return {
        **{name: getattr(value, name) for name in fields if hasattr(value, name)},
        **extra,
    }


def own_value(value: Any, *, typed: bool = False, share_aliases: bool = True) -> Any:
    """Validate and detach a native JSON/DTO value tree."""
    kind = type(value)
    if kind is str or kind is int or kind is bool or value is None:
        return value
    if kind is float:
        if not math.isfinite(value):
            raise ContractError("Workflow numbers must be finite.")
        return value
    memo: dict[int, tuple[Any, Any]] | None = {} if share_aliases else None
    return _own(value, typed, set(), memo)


def _own(
    value: Any,
    typed: bool,
    active: set[int],
    memo: dict[int, tuple[Any, Any]] | None,
) -> Any:
    kind = type(value)
    if kind is str or kind is int or kind is bool or value is None:
        return value
    if kind is float:
        if not math.isfinite(value):
            raise ContractError("Workflow numbers must be finite.")
        return value

    identity = id(value)
    if identity in active:
        raise ContractError("Workflow values cannot contain reference cycles.")
    if memo is not None:
        cached = memo.get(identity)
        if cached is not None:
            return cached[1]
    active.add(identity)
    try:

        def child(item: Any) -> Any:
            return _own(item, typed, active, memo)

        if kind is dict:
            result: Any = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise ContractError("Workflow mapping keys must be strings.")
                result[key] = child(item)
        elif kind is list:
            result = [child(item) for item in value]
        elif kind is MappingProxyType:
            items: dict[str, Any] = {}
            for key, item in _proxy_items(value):
                if type(key) is not str:
                    raise ContractError("Workflow mapping keys must be strings.")
                items[key] = child(item)
            result = items
        elif issubclass(kind, BaseModel):
            if not typed:
                name = type.__getattribute__(kind, "__name__")
                raise ContractError(
                    f"{name} is not a supported workflow value in an untyped container."
                    " Encode it with its contract."
                )
            values = model_values(value)
            fields = kind.model_fields
            extra_memo: dict[int, tuple[Any, Any]] | None = (
                {} if memo is not None else None
            )
            detached = {
                key: child(item)
                if key in fields
                else _own(item, False, active, extra_memo)
                for key, item in values.items()
            }
            result = BaseModel.model_construct.__func__(
                kind, _fields_set=set(value.__pydantic_fields_set__), **detached
            )
        else:
            name = type.__getattribute__(kind, "__name__")
            raise ContractError(f"{name} is not a supported workflow value.")
        if memo is not None:
            # Keep the source object alive for the capture duration so CPython
            # cannot reuse its id() for later dynamically created temporary values.
            memo[identity] = (value, result)
        return result
    finally:
        active.remove(identity)


def detach_validated(value: Any, *, typed: bool = False) -> Any:
    """Sanitize and detach containers inside freshly Pydantic-validated values.

    Freshly constructed BaseModel instances from contract validation are kept in
    place while their nested containers, floats, and untyped extras are checked
    and detached.
    """
    kind = type(value)
    if kind is str or kind is int or kind is bool or value is None:
        return value
    if kind is float:
        if not math.isfinite(value):
            raise ContractError("Workflow numbers must be finite.")
        return value
    if not typed:
        return _own(value, False, set(), {})
    return _detach_typed(value, set(), {})


def _detach_typed(
    value: Any, active: set[int], memo: dict[int, tuple[Any, Any]]
) -> Any:
    kind = type(value)
    if kind is str or kind is int or kind is bool or value is None:
        return value
    if kind is float:
        if not math.isfinite(value):
            raise ContractError("Workflow numbers must be finite.")
        return value

    identity = id(value)
    if identity in active:
        raise ContractError("Workflow values cannot contain reference cycles.")
    cached = memo.get(identity)
    if cached is not None:
        return cached[1]
    active.add(identity)
    try:
        if kind is dict:
            result: Any = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise ContractError("Workflow mapping keys must be strings.")
                result[key] = _detach_typed(item, active, memo)
        elif kind is list:
            result = [_detach_typed(item, active, memo) for item in value]
        elif issubclass(kind, BaseModel):
            raw = value.__dict__
            for key, item in raw.items():
                item_kind = type(item)
                if (
                    item_kind is str
                    or item_kind is int
                    or item_kind is bool
                    or item is None
                ):
                    continue
                if item_kind is float:
                    if not math.isfinite(item):
                        raise ContractError("Workflow numbers must be finite.")
                    continue
                detached = _detach_typed(item, active, memo)
                if detached is not item:
                    raw[key] = detached
            extra = value.__pydantic_extra__
            if extra:
                _check_model_extras(kind, extra)
                extra_memo: dict[int, tuple[Any, Any]] = {}
                for key, item in extra.items():
                    extra[key] = _own(item, False, active, extra_memo)
            result = value
        else:
            name = type.__getattribute__(kind, "__name__")
            raise ContractError(f"{name} is not a supported workflow value.")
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
    """Return an independent writable copy of an owned native business value."""
    kind = type(value)
    if kind is str or kind is int or kind is bool or value is None or kind is float:
        return value
    if kind is dict:
        return {key: materialize(item) for key, item in value.items()}
    if kind is list:
        return [materialize(item) for item in value]
    if issubclass(kind, BaseModel):
        fields = {key: materialize(item) for key, item in value.__dict__.items()}
        extra = value.__pydantic_extra__
        if extra:
            for key, item in extra.items():
                fields[key] = materialize(item)
        return BaseModel.model_construct.__func__(
            kind, _fields_set=set(value.__pydantic_fields_set__), **fields
        )
    return value


def typed_record(value: Any) -> JsonValue:
    """Encode an owned, contract-validated value using canonical field names."""
    kind = type(value)
    if kind is str or kind is int or kind is bool or value is None or kind is float:
        return value
    if kind is dict:
        return {key: typed_record(item) for key, item in value.items()}
    if kind is list:
        return [typed_record(item) for item in value]
    if issubclass(kind, BaseModel):
        record = {key: typed_record(item) for key, item in value.__dict__.items()}
        extra = value.__pydantic_extra__
        if extra:
            for key, item in extra.items():
                record[key] = typed_record(item)
        return record
    return value


def serialize_value(value: JsonValue) -> JsonValue:
    """Return a detached, JSON-compatible record for an untyped value."""
    return own_value(value, share_aliases=False)


def deserialize_value(record: JsonValue) -> JsonValue:
    """Check and detach an untyped JSON record."""
    return own_value(record, share_aliases=False)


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
        result[key] = _own(value, False, active, memo)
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
            prepared_set[key] = _own(value, False, active, memo)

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
