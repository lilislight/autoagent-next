"""Public errors and lightweight invocation failure details."""

from dataclasses import dataclass


class AutoAgentError(Exception):
    """Base class for Workflow Core errors."""


class WorkflowCompileError(AutoAgentError, ValueError):
    def __init__(self, message: str, *, code: str = "INVALID_WORKFLOW") -> None:
        super().__init__(message)
        self.code = code


class ContractError(AutoAgentError, ValueError):
    """An execution or calling protocol contract was violated."""


class InvocationControlError(AutoAgentError, RuntimeError):
    """An invocation control is invalid in its current state or event loop."""


class SerializationError(AutoAgentError, ValueError):
    """A value or record cannot be encoded or decoded by the JSON codec."""


class LoopControlError(AutoAgentError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class WorkflowNoOutput(AutoAgentError):
    """Execution settled without reaching a structural exit."""


class WorkflowStalled(AutoAgentError):
    """Execution settled with a selected edge or an unfinished loop scope."""

    code = "WORKFLOW_STALLED"


class UnitTimeoutError(AutoAgentError, TimeoutError):
    """An operator attempt exceeded its deadline."""


@dataclass(frozen=True, slots=True)
class ErrorInfo:
    """A confirmed error, with both source Node and Edge IDs for Condition failures."""

    type: str
    message: str
    node_id: str | None = None
    phase: str | None = None
    unit_index: int | None = None
    code: str | None = None
    scope: tuple[tuple[str, int], ...] | None = None
    edge_id: str | None = None


def error_code(exc: BaseException) -> str | None:
    """Read an optional string error code without coercing arbitrary objects."""
    code = getattr(exc, "code", None)
    return code if type(code) is str else None
