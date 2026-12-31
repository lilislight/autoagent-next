"""Internal in-process Workflow Registry backing Host."""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from autoagent.core import Workflow, WorkflowCompiler, WorkflowIR

from .errors import (
    AmbiguousWorkflowVersionError,
    WorkflowAlreadyRegisteredError,
    WorkflowNotFoundError,
)
from .metadata import extract_workflow_metadata, workflow_summary
from .records import WorkflowSummary
from .storage import _clone_data


@dataclass(frozen=True, slots=True)
class WorkflowInfo:
    """Lightweight summary of a Workflow visible through Host."""

    workflow_id: str
    version: str
    failure_policy: str
    entry_node_ids: tuple[str, ...]
    exit_node_ids: tuple[str, ...]
    node_count: int
    edge_count: int
    loop_count: int
    group_count: int
    runnable: bool


def _metadata_to_workflow_info(
    metadata: dict[str, Any], *, runnable: bool
) -> WorkflowInfo:
    projected = workflow_summary(metadata, runnable=runnable)
    return WorkflowInfo(
        workflow_id=projected["workflow_id"],
        version=projected["version"],
        failure_policy=projected["failure_policy"],
        entry_node_ids=tuple(projected["entry_node_ids"]),
        exit_node_ids=tuple(projected["exit_node_ids"]),
        node_count=projected["node_count"],
        edge_count=projected["edge_count"],
        loop_count=projected["loop_count"],
        group_count=projected["group_count"],
        runnable=projected["runnable"],
    )


def _summary_to_workflow_info(
    summary: WorkflowSummary, *, runnable: bool = False
) -> WorkflowInfo:
    return WorkflowInfo(
        workflow_id=summary.workflow_id,
        version=summary.version,
        failure_policy=summary.failure_policy,
        entry_node_ids=tuple(summary.entry_node_ids),
        exit_node_ids=tuple(summary.exit_node_ids),
        node_count=summary.node_count,
        edge_count=summary.edge_count,
        loop_count=summary.loop_count,
        group_count=summary.group_count,
        runnable=runnable,
    )


def _key_str(value: str) -> str:
    return value if type(value) is str else str.__str__(value)


class _WorkflowRegistry:
    """Internal in-memory registry of executable WorkflowIRs and static Metadata."""

    def __init__(self) -> None:
        self._compiler = WorkflowCompiler()
        self._entries: dict[
            tuple[str, str], tuple[WorkflowIR, dict[str, Any], WorkflowInfo]
        ] = {}
        self._sorted_keys: list[tuple[str, str]] = []
        self._pending: set[tuple[str, str]] = set()

    def _is_taken(
        self,
        key: tuple[str, str],
        staged: set[tuple[str, str]] | None,
    ) -> bool:
        return (
            key in self._entries
            or key in self._pending
            or (staged is not None and key in staged)
        )

    def prepare(
        self,
        workflow: Workflow | WorkflowIR,
        *,
        staged: set[tuple[str, str]] | None = None,
    ) -> tuple[tuple[str, str], WorkflowIR, dict[str, Any]]:
        """Compile (if Workflow) and extract static Metadata once without publishing."""
        if isinstance(workflow, Workflow):
            if isinstance(workflow.id, str) and type(workflow.version) is str:
                pre_key = (_key_str(workflow.id), workflow.version)
                if self._is_taken(pre_key, staged):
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
            if self._is_taken(key, staged):
                raise WorkflowAlreadyRegisteredError(key[0], key[1])
            ir = workflow
        else:
            raise TypeError("Expected Workflow or WorkflowIR.")

        metadata = extract_workflow_metadata(ir)
        key = (metadata["workflow_id"], metadata["version"])
        if self._is_taken(key, staged):
            raise WorkflowAlreadyRegisteredError(key[0], key[1])
        return key, ir, metadata

    def reserve_pending(self, key: tuple[str, str]) -> None:
        if key in self._entries or key in self._pending:
            raise WorkflowAlreadyRegisteredError(key[0], key[1])
        self._pending.add(key)

    def discard_pending(self, key: tuple[str, str]) -> None:
        self._pending.discard(key)

    def publish(
        self, key: tuple[str, str], ir: WorkflowIR, metadata: dict[str, Any]
    ) -> None:
        if key in self._entries:
            raise WorkflowAlreadyRegisteredError(key[0], key[1])
        info = _metadata_to_workflow_info(metadata, runnable=True)
        self._entries[key] = (ir, metadata, info)
        bisect.insort(self._sorted_keys, key)

    def publish_batch(
        self,
        prepared: Sequence[tuple[tuple[str, str], WorkflowIR, dict[str, Any]]],
    ) -> None:
        for key, _, _ in prepared:
            if key in self._entries:
                raise WorkflowAlreadyRegisteredError(key[0], key[1])
        for key, ir, metadata in prepared:
            info = _metadata_to_workflow_info(metadata, runnable=True)
            self._entries[key] = (ir, metadata, info)
            bisect.insort(self._sorted_keys, key)

    def keys_snapshot(self) -> set[tuple[str, str]]:
        return set(self._entries)

    def has_key(self, key: tuple[str, str]) -> bool:
        return key in self._entries

    def get_info(self, key: tuple[str, str]) -> WorkflowInfo | None:
        entry = self._entries.get(key)
        return None if entry is None else entry[2]

    def next_info(
        self,
        *,
        workflow_id: str | None = None,
        after_key: tuple[str, str] | None = None,
    ) -> tuple[tuple[str, str], WorkflowInfo] | None:
        idx = (
            0
            if after_key is None
            else bisect.bisect_right(self._sorted_keys, after_key)
        )
        if workflow_id is not None:
            wf_start = bisect.bisect_left(self._sorted_keys, (workflow_id, ""))
            idx = max(idx, wf_start)
        if idx >= len(self._sorted_keys):
            return None
        key = self._sorted_keys[idx]
        if workflow_id is not None and key[0] != workflow_id:
            return None
        return key, self._entries[key][2]

    def versions_for(self, workflow_id: str) -> list[str]:
        start = bisect.bisect_left(self._sorted_keys, (workflow_id, ""))
        versions: list[str] = []
        for idx in range(start, len(self._sorted_keys)):
            wf_id, ver = self._sorted_keys[idx]
            if wf_id != workflow_id:
                break
            versions.append(ver)
        return versions

    def get_metadata_or_none(
        self, workflow_id: str, version: str
    ) -> dict[str, Any] | None:
        entry = self._entries.get((workflow_id, version))
        if entry is None:
            return None
        return _clone_data(entry[1])

    def resolve_ir(
        self, workflow_id: str, version: str | None
    ) -> tuple[WorkflowIR, str]:
        if not isinstance(workflow_id, str):
            raise TypeError("workflow_id must be a string.")
        wf_id = _key_str(workflow_id)
        if version is not None:
            if type(version) is not str:
                raise TypeError("version must be a string.")
            entry = self._entries.get((wf_id, version))
            if entry is None:
                raise WorkflowNotFoundError(wf_id, version)
            return entry[0], entry[0].version

        versions = self.versions_for(wf_id)
        if not versions:
            raise WorkflowNotFoundError(wf_id)
        if len(versions) > 1:
            raise AmbiguousWorkflowVersionError(wf_id, tuple(versions))
        only_version = versions[0]
        return self._entries[(wf_id, only_version)][0], only_version

    def clear(self) -> None:
        self._entries.clear()
        self._sorted_keys.clear()
        self._pending.clear()
