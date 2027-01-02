"""Public error types for AutoAgent Host."""

from __future__ import annotations

from autoagent.core import CheckpointError


class HostError(Exception):
    """Base error for AutoAgent Host."""


class WorkflowAlreadyRegisteredError(HostError, ValueError):
    """Raised when registering a (workflow_id, version) already in the registry."""

    def __init__(self, workflow_id: str, version: str) -> None:
        self.workflow_id = workflow_id
        self.version = version
        super().__init__(
            f"Workflow {workflow_id!r} version {version!r} is already registered."
        )


class WorkflowNotFoundError(HostError, LookupError):
    """Raised when a requested workflow or (workflow_id, version) is not registered."""

    def __init__(self, workflow_id: str, version: str | None = None) -> None:
        self.workflow_id = workflow_id
        self.version = version
        if version is None:
            message = f"Workflow {workflow_id!r} is not registered."
        else:
            message = f"Workflow {workflow_id!r} version {version!r} is not registered."
        super().__init__(message)


class HostStateError(HostError, RuntimeError):
    """Raised when a Host operation violates lifecycle or event loop ownership rules."""


class AmbiguousWorkflowVersionError(HostError, ValueError):
    """Raised when version is omitted for a workflow with multiple registered versions."""

    def __init__(self, workflow_id: str, versions: tuple[str, ...]) -> None:
        self.workflow_id = workflow_id
        self.versions = versions
        joined = ", ".join(repr(v) for v in versions)
        super().__init__(
            f"Workflow {workflow_id!r} has multiple registered versions ({joined}); "
            "specify version explicitly."
        )


class InvocationAlreadyExistsError(HostError, ValueError):
    """Raised when creating an invocation with an ID already present in the Host."""

    def __init__(self, invocation_id: str) -> None:
        self.invocation_id = invocation_id
        super().__init__(f"Invocation {invocation_id!r} already exists in this Host.")


class InvocationNotFoundError(HostError, LookupError):
    """Raised when a requested invocation ID is not hosted by this Host."""

    def __init__(self, invocation_id: str) -> None:
        self.invocation_id = invocation_id
        super().__init__(f"Invocation {invocation_id!r} is not hosted by this Host.")


class CheckpointNotFoundError(HostError, LookupError):
    """Raised when a requested checkpoint ID does not exist in Storage."""

    def __init__(self, checkpoint_id: str) -> None:
        self.checkpoint_id = checkpoint_id
        super().__init__(f"Checkpoint {checkpoint_id!r} was not found.")


class CheckpointConflictError(HostError, CheckpointError):
    """Raised when a checkpoint conflicts with persisted invocation identity, status, or progress."""


class CodecError(HostError, ValueError):
    """Raised when encoding, decoding, or projecting data violates Codec contracts."""


class StorageError(HostError):
    """Base error for Host Storage backend operations."""


class StorageNotConfiguredError(StorageError, RuntimeError):
    """Raised when an operation requires Storage on a Host configured without Storage."""


class StorageConflictError(StorageError, ValueError):
    """Raised when a Storage write conflicts with an existing record or duplicate key."""


class StorageNotFoundError(StorageError, LookupError):
    """Raised when a Storage mutation targets a missing record."""


class InvalidCursorError(StorageError, ValueError):
    """Raised when a pagination cursor is malformed or incompatible with the query."""
