"""Operator declaration."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .contract import OperatorContract


@dataclass(frozen=True, slots=True)
class Operator:
    id: str
    handler: Callable[..., Any]
    contract: OperatorContract | None = None
    continuations: Mapping[str, Callable[..., Any]] = field(default_factory=dict)
