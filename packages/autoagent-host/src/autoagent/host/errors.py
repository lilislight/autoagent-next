"""Public error types for AutoAgent Host."""

from __future__ import annotations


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
    """Raised when a requested (workflow_id, version) is not registered."""

    def __init__(self, workflow_id: str, version: str) -> None:
        self.workflow_id = workflow_id
        self.version = version
        super().__init__(
            f"Workflow {workflow_id!r} version {version!r} is not registered."
        )
