"""In-process Workflow Registry."""

from __future__ import annotations

import copy
from collections.abc import Iterable
from typing import Any

from autoagent.core import Workflow, WorkflowCompiler, WorkflowIR

from .errors import WorkflowAlreadyRegisteredError, WorkflowNotFoundError
from .metadata import (
    DefinitionKind,
    extract_workflow_metadata,
    get_definition,
    get_entry_input,
    get_entry_inputs,
    workflow_graph,
    workflow_summary,
)


class WorkflowRegistry:
    """In-memory registry of executable WorkflowIRs and static Metadata keyed by (id, version)."""

    def __init__(self, workflows: Iterable[Workflow | WorkflowIR] = ()) -> None:
        self._compiler = WorkflowCompiler()
        self._entries: dict[tuple[str, str], tuple[WorkflowIR, dict[str, Any]]] = {}
        for item in workflows:
            self.register(item)

    def __len__(self) -> int:
        return len(self._entries)

    def register(self, workflow: Workflow | WorkflowIR) -> WorkflowIR:
        """Compile (if Workflow), extract Metadata, and publish the shared WorkflowIR."""
        if isinstance(workflow, Workflow):
            if (
                isinstance(workflow.id, str)
                and type(workflow.version) is str
                and (_key_str(workflow.id), workflow.version) in self._entries
            ):
                raise WorkflowAlreadyRegisteredError(
                    _key_str(workflow.id), workflow.version
                )
            ir = self._compiler.compile(workflow)
        elif isinstance(workflow, WorkflowIR):
            if (
                not isinstance(workflow.workflow_id, str)
                or not workflow.workflow_id.strip()
            ):
                raise ValueError("Workflow ID must be a non-empty string.")
            if type(workflow.version) is not str or not workflow.version.strip():
                raise ValueError("Workflow version must be a non-empty string.")
            key = (_key_str(workflow.workflow_id), workflow.version)
            if key in self._entries:
                raise WorkflowAlreadyRegisteredError(key[0], key[1])
            ir = workflow
        else:
            raise TypeError("Expected Workflow or WorkflowIR.")

        metadata = extract_workflow_metadata(ir)
        key = (metadata["workflow_id"], metadata["version"])
        if key in self._entries:
            raise WorkflowAlreadyRegisteredError(key[0], key[1])
        self._entries[key] = (ir, metadata)
        return ir

    def get_ir(self, workflow_id: str, version: str) -> WorkflowIR:
        """Return the shared executable WorkflowIR for (workflow_id, version)."""
        return self._require(workflow_id, version)[0]

    def list_registered(self) -> list[dict[str, Any]]:
        """Return summaries of all currently registered workflows in registration order."""
        return [
            workflow_summary(meta, runnable=True) for _, meta in self._entries.values()
        ]

    def get_metadata(self, workflow_id: str, version: str) -> dict[str, Any]:
        """Return detached static Workflow Metadata for (workflow_id, version)."""
        return copy.deepcopy(self._require(workflow_id, version)[1])

    def get_summary(self, workflow_id: str, version: str) -> dict[str, Any]:
        """Return Workflow summary for (workflow_id, version)."""
        return workflow_summary(self._require(workflow_id, version)[1], runnable=True)

    def get_graph(self, workflow_id: str, version: str) -> dict[str, Any]:
        """Return lightweight Graph projection for (workflow_id, version)."""
        return workflow_graph(self._require(workflow_id, version)[1], runnable=True)

    def get_definition(
        self,
        workflow_id: str,
        version: str,
        kind: DefinitionKind,
        item_id: str | None = None,
    ) -> dict[str, Any]:
        """Return workflow, node, edge, or group definition from the single Metadata source."""
        return get_definition(self._require(workflow_id, version)[1], kind, item_id)

    def get_entry_input(
        self,
        workflow_id: str,
        version: str,
        entry_node_id: str | None = None,
    ) -> dict[str, Any]:
        """Return Entry Input Schema for a selected or unique structural entry node."""
        return get_entry_input(self._require(workflow_id, version)[1], entry_node_id)

    def get_entry_inputs(self, workflow_id: str, version: str) -> list[dict[str, Any]]:
        """Return Entry Input Schema for all structural entry nodes."""
        return get_entry_inputs(self._require(workflow_id, version)[1])

    def _require(
        self, workflow_id: str, version: str
    ) -> tuple[WorkflowIR, dict[str, Any]]:
        if not isinstance(workflow_id, str) or type(version) is not str:
            raise TypeError("workflow_id and version must be strings.")
        key = (_key_str(workflow_id), version)
        entry = self._entries.get(key)
        if entry is None:
            raise WorkflowNotFoundError(key[0], key[1])
        return entry


def _key_str(value: str) -> str:
    return value if type(value) is str else str.__str__(value)
