"""In-process Workflow Registry."""

from __future__ import annotations

import copy
from collections.abc import Iterable
from typing import Any

from autoagent.core import Workflow, WorkflowCompiler, WorkflowIR

from .errors import (
    AmbiguousWorkflowVersionError,
    WorkflowAlreadyRegisteredError,
    WorkflowNotFoundError,
)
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
        key, ir, metadata = self._prepare_registration(workflow)
        self._entries[key] = (ir, metadata)
        return ir

    def _prepare_registration(
        self,
        workflow: Workflow | WorkflowIR,
        *,
        staged: dict[tuple[str, str], tuple[WorkflowIR, dict[str, Any]]] | None = None,
    ) -> tuple[tuple[str, str], WorkflowIR, dict[str, Any]]:
        if isinstance(workflow, Workflow):
            if isinstance(workflow.id, str) and type(workflow.version) is str:
                pre_key = (_key_str(workflow.id), workflow.version)
                if pre_key in self._entries or (
                    staged is not None and pre_key in staged
                ):
                    raise WorkflowAlreadyRegisteredError(pre_key[0], pre_key[1])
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
            if key in self._entries or (staged is not None and key in staged):
                raise WorkflowAlreadyRegisteredError(key[0], key[1])
            ir = workflow
        else:
            raise TypeError("Expected Workflow or WorkflowIR.")

        metadata = extract_workflow_metadata(ir)
        key = (metadata["workflow_id"], metadata["version"])
        if key in self._entries or (staged is not None and key in staged):
            raise WorkflowAlreadyRegisteredError(key[0], key[1])
        return key, ir, metadata

    def _register_batch(self, workflows: Iterable[Workflow | WorkflowIR]) -> None:
        staged: dict[tuple[str, str], tuple[WorkflowIR, dict[str, Any]]] = {}
        for workflow in workflows:
            key, ir, metadata = self._prepare_registration(workflow, staged=staged)
            staged[key] = (ir, metadata)
        self._entries.update(staged)

    def _resolve_ir(
        self, workflow_id: str, version: str | None
    ) -> tuple[WorkflowIR, str]:
        if version is not None:
            ir = self.get_ir(workflow_id, version)
            return ir, ir.version
        if not isinstance(workflow_id, str):
            raise TypeError("workflow_id must be a string.")
        wf_id = _key_str(workflow_id)
        matches = [
            (entry_version, ir)
            for (entry_wf_id, entry_version), (ir, _) in self._entries.items()
            if entry_wf_id == wf_id
        ]
        if not matches:
            raise WorkflowNotFoundError(wf_id)
        if len(matches) > 1:
            raise AmbiguousWorkflowVersionError(
                wf_id, tuple(entry_version for entry_version, _ in matches)
            )
        resolved_version, ir = matches[0]
        return ir, resolved_version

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
