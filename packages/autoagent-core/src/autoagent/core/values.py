"""Prepare invocation mappings and atomic OutputBinding patches."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any

from .errors import ContractError

EMPTY_BINDINGS: Mapping[str, Any] = MappingProxyType({})


def prepare_bindings(bindings: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Borrow the values and isolate the top-level binding names."""
    if bindings is None:
        return EMPTY_BINDINGS
    data = _copy_mapping(bindings, "bindings")
    return MappingProxyType(data) if data else EMPTY_BINDINGS


def prepare_context(context: Mapping[str, Any] | None) -> dict[str, Any]:
    """Copy an Invocation's initial top-level live Context mapping without copying values."""
    if context is None:
        return {}
    return _copy_mapping(context, "context")


def _copy_mapping(source: Mapping[str, Any], name: str) -> dict[str, Any]:
    if not isinstance(source, Mapping):
        raise ContractError(f"Invocation {name} must be a mapping.")
    result: dict[str, Any] = {}
    for key, value in source.items():
        if type(key) is not str:
            raise ContractError("Workflow mapping keys must be strings.")
        result[key] = value
    return result


def prepare_context_patch(
    sets: Any, deletes: Any
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Validate an OutputBinding top-level patch atomically before commit."""
    if not isinstance(sets, Mapping):
        raise ContractError("ContextPatch.set must be a mapping.")
    prepared_set: dict[str, Any] = {}
    if sets:
        for key, value in sets.items():
            if type(key) is not str:
                raise ContractError("Workflow mapping keys must be strings.")
            prepared_set[key] = value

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
