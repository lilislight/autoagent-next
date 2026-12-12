"""Enforce the synchronous workflow hook boundary."""

import inspect
from collections.abc import Callable
from typing import Any

from ..errors import ContractError


class HookResultError(ContractError):
    """A hook returned a value that violates its synchronous protocol."""


def call_hook(hook: Callable[..., Any], *args: Any) -> Any:
    result = hook(*args)
    if result is None:
        return None
    if (
        inspect.isawaitable(result)
        or inspect.isasyncgen(result)
        or inspect.isgenerator(result)
    ):
        if inspect.iscoroutine(result) or inspect.isgenerator(result):
            result.close()
        raise HookResultError("Workflow hooks must return synchronously.")
    return result
