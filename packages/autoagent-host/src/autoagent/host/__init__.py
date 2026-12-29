"""Worker-local hosting infrastructure for AutoAgent Core."""

from .errors import (
    AmbiguousWorkflowVersionError,
    HostError,
    HostStateError,
    InvocationAlreadyExistsError,
    InvocationNotFoundError,
    WorkflowAlreadyRegisteredError,
    WorkflowNotFoundError,
)
from .host import Host, InvocationInfo
from .metadata import (
    DefinitionKind,
    extract_workflow_metadata,
    get_definition,
    get_entry_input,
    get_entry_inputs,
    workflow_graph,
    workflow_summary,
)
from .registry import WorkflowRegistry

__version__ = "0.1.0"

__all__ = [
    "AmbiguousWorkflowVersionError",
    "DefinitionKind",
    "Host",
    "HostError",
    "HostStateError",
    "InvocationAlreadyExistsError",
    "InvocationInfo",
    "InvocationNotFoundError",
    "WorkflowAlreadyRegisteredError",
    "WorkflowNotFoundError",
    "WorkflowRegistry",
    "__version__",
    "extract_workflow_metadata",
    "get_definition",
    "get_entry_input",
    "get_entry_inputs",
    "workflow_graph",
    "workflow_summary",
]
