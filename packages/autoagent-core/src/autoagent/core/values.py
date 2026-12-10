"""Prepare live Context top-level mappings and atomic OutputBinding patches."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any

from .errors import ContractError

EMPTY_CONTEXT: MappingProxyType[str, Any] = MappingProxyType({})


def prepare_context(context: Mapping[str, Any] | None) -> dict[str, Any]:
    """Copy an Invocation's initial top-level live Context mapping without copying values."""
    if context is None:
        return {}
    if not isinstance(context, Mapping):
        raise ContractError("Invocation context must be a mapping.")
    result: dict[str, Any] = {}
    for key, value in context.items():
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
