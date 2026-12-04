"""Async entry point and serialized workflow finalization."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import uuid4

from ..compiler import WorkflowCompiler, WorkflowIR
from ..compiler.ir import NodeIR
from ..contract import UNSET
from ..errors import (
    ContractError,
    ErrorInfo,
    LoopControlError,
    WorkflowNoOutput,
    WorkflowStalled,
)
from ..executor.hooks import call_hook
from ..executor.node import execute_node, prepare_input, prepare_map
from ..executor.unit import (
    ExecutionFailure,
    cancel_tasks,
)
from ..scheduler import dag, loop
from ..scheduler.models import OccurrenceKey
from ..values import (
    EMPTY_CONTEXT,
    commit_context,
    edit_context,
    freeze,
    materialize,
    prepare_context,
)
from ..workflow import ConditionContext, OutputBindingContext, Workflow
from .state import InvocationState, Occurrence

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class InvocationResult:
    invocation_id: str
    status: Literal["completed", "failed"]
    output: Any = None
    error: ErrorInfo | None = None


class Runtime:
    """Execute independent invocations on the caller's asyncio event loop."""

    async def run(
        self,
        workflow: Workflow | WorkflowIR,
        *,
        input: Any = UNSET,
        context: Mapping[str, Any] | None = None,
        entry: str | None = None,
    ) -> InvocationResult:
        ir = (
            workflow
            if isinstance(workflow, WorkflowIR)
            else WorkflowCompiler().compile(workflow)
        )
        entry_id = _entry(ir, entry)
        state = InvocationState(
            ir,
            entry_id,
            _entry_input(ir.node(entry_id), input),
            prepare_context(context),
        )
        input = UNSET
        context = None
        scheduler = loop if ir.loop_regions else dag
        invocation_id = uuid4().hex
        state.apply(scheduler.initialize(ir, state))
        _logger.debug(
            "Started workflow %s invocation %s", ir.workflow_id, invocation_id
        )
        completions: asyncio.Queue[asyncio.Task[Any]] = asyncio.Queue()
        running: dict[asyncio.Task[Any], OccurrenceKey] = {}
        failure: ErrorInfo | None = None
        fail_fast = ir.failure_policy == "fail_fast"
        continue_branch = ir.failure_policy == "continue_running_branch"
        node_id = None
        try:
            while (state.ready or running) and (failure is None or not fail_fast):
                while state.ready:
                    key = state.ready.popleft()
                    node_id = key[0]
                    node = ir.node(node_id)
                    try:
                        task = asyncio.create_task(
                            execute_node(
                                node,
                                *_prepare_node(ir, node, state.occurrences[key], state),
                            )
                        )
                    except ExecutionFailure as exc:
                        failure = _node_failed(
                            ir, state, key, exc, failure, running.values()
                        )
                        if not continue_branch:
                            break
                        continue
                    running[task] = key
                    task.add_done_callback(completions.put_nowait)
                if not running or (failure is not None and fail_fast):
                    break

                task = await completions.get()
                while True:
                    key = running.pop(task)
                    node_id = key[0]
                    node = ir.node(node_id)
                    output = None
                    try:
                        output = task.result()
                        selected = _finalize(
                            node,
                            output,
                            ir,
                            state,
                            route=failure is None or continue_branch,
                        )
                    except ExecutionFailure as exc:
                        failure = _node_failed(
                            ir, state, key, exc, failure, running.values()
                        )
                    else:
                        delta = (
                            scheduler.complete(ir, state, key, selected)
                            if selected is not None
                            else None
                        )
                        state.complete(
                            state.occurrences[key],
                            output,
                            delta,
                            record_exit=failure is None,
                        )
                    finally:
                        del task, output
                    if (failure is not None and fail_fast) or completions.empty():
                        break
                    task = completions.get_nowait()

            if failure is None or continue_branch:
                _check_quiescence(state)
            if failure is not None:
                return _failed_result(ir, invocation_id, failure)
            if not state.exit_outputs:
                raise WorkflowNoOutput("No structural exit completed.")
            if len(ir.exit_node_ids) == 1:
                result = materialize(state.exit_outputs[ir.exit_node_ids[0]])
            else:
                result = {
                    key: materialize(state.exit_outputs[key])
                    for key in ir.exit_node_ids
                    if key in state.exit_outputs
                }
            return InvocationResult(invocation_id, "completed", result)
        except (
            LoopControlError,
            WorkflowNoOutput,
            WorkflowStalled,
        ) as exc:
            return _failed_result(ir, invocation_id, _failure_info(exc, node_id))
        finally:
            try:
                state.cancel_ready()
                for key in running.values():
                    state.cancel(state.occurrences[key])
            finally:
                del state
                await cancel_tasks(running)


def _node_failed(
    workflow: WorkflowIR,
    state: InvocationState,
    key: OccurrenceKey,
    error: ExecutionFailure,
    first_failure: ErrorInfo | None,
    running: Iterable[OccurrenceKey],
) -> ErrorInfo:
    if first_failure is None:
        failure = _failure_info(error, key[0])
    else:
        error.detach()
        failure = first_failure
    if workflow.failure_policy == "continue_running_branch":
        scheduler = loop if state.uses_loops else dag
        state.fail(state.occurrences[key], scheduler.fail(workflow, state, key))
        if first_failure is None:
            state.exit_outputs.clear()
    else:
        state.fail(state.occurrences[key], None)
        if first_failure is None:
            state.stop_scheduling(running)
    return failure


def _failed_result(
    workflow: WorkflowIR, invocation_id: str, failure: ErrorInfo
) -> InvocationResult:
    _logger.debug(
        "Workflow %s invocation %s failed in %s: %s",
        workflow.workflow_id,
        invocation_id,
        failure.phase,
        failure.message,
    )
    return InvocationResult(invocation_id, "failed", error=failure)


def _entry(workflow: WorkflowIR, entry: str | None) -> str:
    if entry is None:
        if len(workflow.entry_node_ids) != 1:
            raise ValueError(
                "A workflow with multiple entries requires an explicit entry."
            )
        return workflow.entry_node_ids[0]
    if entry not in workflow.entry_node_ids:
        raise ValueError(f"{entry!r} is not a structural entry.")
    return entry


def _entry_input(node: NodeIR, value: Any) -> Any:
    contract = node.contract.input
    if contract is None:
        if value is not UNSET:
            raise ContractError(
                "A zero-argument entry operator does not accept invocation input."
            )
        return UNSET
    if value is UNSET:
        value = None
    if node.definition.input_mapping is not None:
        return freeze(value)
    if node.definition.map is not None:
        return prepare_map(contract, value)
    return contract.capture(value)


def _prepare_node(
    workflow: WorkflowIR, node: NodeIR, occurrence: Occurrence, state: InvocationState
) -> tuple[Any, Mapping[str, Any]]:
    occurrence.status = "running"
    context = state.context
    if node.contract.input is None:
        prepared = UNSET
    elif len(occurrence.activations) == 1 and workflow.shares_validated_input(
        occurrence.activations[0].edge_id
    ):
        snapshot = state.outputs[occurrence.activations[0].source_occurrence_id]
        # Map workers own their slots and clear them as each unit finishes.
        prepared = snapshot if node.definition.map is None else list(snapshot)
    else:
        prepared = prepare_input(
            node,
            context,
            state.incoming(occurrence),
            state.input if occurrence.node_id == state.entry else UNSET,
        )
    state.consume_inputs(occurrence)
    definition = node.definition
    needs_snapshot = definition.stream is not None or (
        definition.map is not None and definition.map.aggregate is not None
    )
    execution_context = context if needs_snapshot else EMPTY_CONTEXT
    return prepared, execution_context


def _check_quiescence(state: InvocationState) -> None:
    # Skipped occurrences and unselected edge records may remain after loop
    # revival. An activation still owns a consumer and has work to deliver.
    if (
        state.dag_failed_inputs
        or state.loop_failed_entries
        or any(item.selected or item.failed for item in state.resolutions.values())
    ):
        raise WorkflowStalled("An edge dependency is still waiting for other inputs.")
    if (
        state.activated_scopes
        or state.failed_scopes
        or any(item.selected for item in state.boundaries.values())
    ):
        raise WorkflowStalled(
            "A loop scope settled with unresolved boundary dependencies."
        )


def _finalize(
    node: NodeIR,
    output: Any,
    workflow: WorkflowIR,
    state: InvocationState,
    *,
    route: bool,
) -> set[str] | None:
    if (binding := node.definition.output_binding) is not None:
        edit = edit_context(state.context)
        try:
            result = call_hook(binding, OutputBindingContext(edit, output))
            if result is not None:
                raise ContractError("OutputBinding must return None.")
            state.context = commit_context(edit)
        except Exception as exc:
            raise ExecutionFailure("output_binding", exc) from exc

    if not route:
        return None

    selected = set()
    ctx = None
    for edge in workflow.outgoing(node.id):
        if edge.condition is None:
            selected.add(edge.id)
            continue
        if ctx is None:
            ctx = ConditionContext(state.context, node.id, output)
        try:
            decision = call_hook(edge.condition, ctx)
            if type(decision) is not bool:
                raise ContractError("Condition must return bool.")
        except Exception as exc:
            raise ExecutionFailure("condition", exc) from exc
        if decision:
            selected.add(edge.id)
    return selected


def _failure_info(exc: Exception, node_id: str | None) -> ErrorInfo:
    phase = "scheduler"
    if isinstance(exc, ExecutionFailure):
        exc.detach()
        return ErrorInfo(
            exc.error_type, str(exc), node_id, exc.phase, exc.unit_index, exc.error_code
        )
    if isinstance(exc, WorkflowNoOutput):
        node_id = None
        phase = "invocation"
    elif isinstance(exc, WorkflowStalled):
        node_id = None
    return ErrorInfo(
        type(exc).__name__, str(exc), node_id, phase, code=getattr(exc, "code", None)
    )
