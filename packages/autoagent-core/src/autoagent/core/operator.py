"""Operator declaration."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .contract import OperatorContract


@dataclass(frozen=True, slots=True)
class Operator:
    id: str
    handler: Callable[..., Any]
    contract: OperatorContract | None = None
