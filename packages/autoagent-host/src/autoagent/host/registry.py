"""In-process Workflow Registry for Phase 1.1."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from autoagent.core import Workflow, WorkflowCompiler, WorkflowIR

from ._schema import exact_str
from .errors import WorkflowAlreadyRegisteredError, WorkflowNotFoundError
from .metadata import (
    EdgeMetadata,
    EntryInputSchema,
    LoopRegionMetadata,
    NodeMetadata,
    WorkflowGraph,
    WorkflowGroupMetadata,
    WorkflowMetadata,
    WorkflowSummary,
    extract_workflow_metadata,
)


@dataclass(frozen=True, slots=True)
class RegisteredWorkflow:
    """One active registration pairing executable WorkflowIR with static WorkflowMetadata."""

    workflow_id: str
    version: str
    ir: WorkflowIR
    metadata: WorkflowMetadata


class WorkflowRegistry:
    """In-memory registry of executable WorkflowIRs and static WorkflowMetadata keyed by (id, version)."""

    def __init__(self, workflows: Iterable[Workflow | WorkflowIR] = ()) -> None:
        self._compiler = WorkflowCompiler()
        self._entries: dict[tuple[str, str], RegisteredWorkflow] = {}
        for item in workflows:
            self.register(item)

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, tuple) or len(key) != 2:
            return False
        workflow_id, version = key
        if not isinstance(workflow_id, str) or type(version) is not str:
            return False
        return (exact_str(workflow_id), version) in self._entries

    def register(self, workflow: Workflow | WorkflowIR) -> RegisteredWorkflow:
        """Compile (if Workflow), extract metadata, and atomically publish a registration."""
        if isinstance(workflow, Workflow):
            if (
                isinstance(workflow.id, str)
                and type(workflow.version) is str
                and (exact_str(workflow.id), workflow.version) in self._entries
            ):
                raise WorkflowAlreadyRegisteredError(
                    exact_str(workflow.id), workflow.version
                )
            ir = self._compiler.compile(workflow)
        elif isinstance(workflow, WorkflowIR):
            if (
                isinstance(workflow.workflow_id, str)
                and type(workflow.version) is str
                and (exact_str(workflow.workflow_id), workflow.version) in self._entries
            ):
                raise WorkflowAlreadyRegisteredError(
                    exact_str(workflow.workflow_id), workflow.version
                )
            ir = workflow
        else:
            raise TypeError("Expected Workflow or WorkflowIR.")

        metadata = extract_workflow_metadata(ir)
        key = (metadata.workflow_id, metadata.version)
        if key in self._entries:
            raise WorkflowAlreadyRegisteredError(key[0], key[1])

        entry = RegisteredWorkflow(
            workflow_id=metadata.workflow_id,
            version=metadata.version,
            ir=ir,
            metadata=metadata,
        )
        self._entries[key] = entry
        return entry

    def is_registered(self, workflow_id: str, version: str) -> bool:
        """Return whether (workflow_id, version) is currently registered."""
        key = _validate_key(workflow_id, version)
        return key in self._entries

    def find_ir(self, workflow_id: str, version: str) -> WorkflowIR | None:
        """Return the executable WorkflowIR for (workflow_id, version), or None if absent."""
        key = _validate_key(workflow_id, version)
        entry = self._entries.get(key)
        return None if entry is None else entry.ir

    def get_ir(self, workflow_id: str, version: str) -> WorkflowIR:
        """Return the executable WorkflowIR for (workflow_id, version)."""
        return self._require_entry(workflow_id, version).ir

    def list_registered(
        self, *, workflow_id: str | None = None
    ) -> tuple[WorkflowSummary, ...]:
        """List summaries of currently registered workflows in registration order."""
        if workflow_id is not None and not isinstance(workflow_id, str):
            raise TypeError("workflow_id must be a string or None.")
        target = None if workflow_id is None else exact_str(workflow_id)
        return tuple(
            entry.metadata.to_summary(runnable=True)
            for entry in self._entries.values()
            if target is None or entry.workflow_id == target
        )

    def list_versions(self, workflow_id: str) -> tuple[str, ...]:
        """List currently registered versions of workflow_id in registration order."""
        if not isinstance(workflow_id, str):
            raise TypeError("workflow_id must be a string.")
        target = exact_str(workflow_id)
        return tuple(
            entry.version
            for entry in self._entries.values()
            if entry.workflow_id == target
        )

    def get_metadata(self, workflow_id: str, version: str) -> WorkflowMetadata:
        """Return full static WorkflowMetadata for (workflow_id, version)."""
        return self._require_entry(workflow_id, version).metadata

    def get_summary(self, workflow_id: str, version: str) -> WorkflowSummary:
        """Return lightweight WorkflowSummary for (workflow_id, version)."""
        return self._require_entry(workflow_id, version).metadata.to_summary(
            runnable=True
        )

    def get_graph(self, workflow_id: str, version: str) -> WorkflowGraph:
        """Return lightweight WorkflowGraph for (workflow_id, version)."""
        return self._require_entry(workflow_id, version).metadata.to_graph(
            runnable=True
        )

    def get_workflow_definition(
        self, workflow_id: str, version: str
    ) -> WorkflowMetadata:
        """Return the workflow-level and structural definition metadata."""
        return self._require_entry(workflow_id, version).metadata

    def get_node_definition(
        self, workflow_id: str, version: str, node_id: str
    ) -> NodeMetadata:
        """Return detailed NodeMetadata for one node in (workflow_id, version)."""
        if not isinstance(node_id, str):
            raise TypeError("node_id must be a string.")
        return self._require_entry(workflow_id, version).metadata.get_node(
            exact_str(node_id)
        )

    def get_edge_definition(
        self, workflow_id: str, version: str, edge_id: str
    ) -> EdgeMetadata:
        """Return detailed EdgeMetadata for one edge in (workflow_id, version)."""
        if not isinstance(edge_id, str):
            raise TypeError("edge_id must be a string.")
        return self._require_entry(workflow_id, version).metadata.get_edge(
            exact_str(edge_id)
        )

    def get_group_definition(
        self, workflow_id: str, version: str, group_id: str
    ) -> WorkflowGroupMetadata:
        """Return WorkflowGroupMetadata for one SubWorkflow placement group."""
        if not isinstance(group_id, str):
            raise TypeError("group_id must be a string.")
        return self._require_entry(workflow_id, version).metadata.get_group(
            exact_str(group_id)
        )

    def get_loop_definition(
        self, workflow_id: str, version: str, loop_id: str
    ) -> LoopRegionMetadata:
        """Return LoopRegionMetadata for one loop region in (workflow_id, version)."""
        if not isinstance(loop_id, str):
            raise TypeError("loop_id must be a string.")
        return self._require_entry(workflow_id, version).metadata.get_loop(
            exact_str(loop_id)
        )

    def get_entry_input_schema(
        self,
        workflow_id: str,
        version: str,
        *,
        entry_node_id: str | None = None,
    ) -> EntryInputSchema:
        """Return EntryInputSchema for a selected or unique structural entry node."""
        if entry_node_id is not None and not isinstance(entry_node_id, str):
            raise TypeError("entry_node_id must be a string or None.")
        target = None if entry_node_id is None else exact_str(entry_node_id)
        return self._require_entry(
            workflow_id, version
        ).metadata.get_entry_input_schema(target)

    def get_entry_input_schemas(
        self, workflow_id: str, version: str
    ) -> tuple[EntryInputSchema, ...]:
        """Return EntryInputSchema for all structural entry nodes of (workflow_id, version)."""
        return self._require_entry(
            workflow_id, version
        ).metadata.get_entry_input_schemas()

    def _require_entry(self, workflow_id: str, version: str) -> RegisteredWorkflow:
        key = _validate_key(workflow_id, version)
        entry = self._entries.get(key)
        if entry is None:
            raise WorkflowNotFoundError(key[0], key[1])
        return entry


def _validate_key(workflow_id: str, version: str) -> tuple[str, str]:
    if not isinstance(workflow_id, str):
        raise TypeError("workflow_id must be a string.")
    if type(version) is not str:
        raise TypeError("version must be a string.")
    return (exact_str(workflow_id), version)
