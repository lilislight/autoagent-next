"""Async entry point and serialized workflow finalization."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import uuid4

from ..compiler import WorkflowCompiler, WorkflowIR
from ..compiler.ir import NodeIR
from ..contract import UNSET
from ..errors import ContractError, ErrorInfo, LoopControlError, WorkflowNoOutput
from ..executor.hooks import call_hook
from ..executor.node import execute_node, prepare_input, prepare_map
from ..executor.unit import ExecutionFailure, raise_user_cancelled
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
        node_id = None
        try:
            while state.ready or running:
                while state.ready:
                    key = state.ready.popleft()
                    node_id = key[0]
                    task = _start_node(ir.node(node_id), state.occurrences[key], state)
                    running[task] = key
                    task.add_done_callback(completions.put_nowait)
                if not running:
                    break

                task = await completions.get()
                while True:
                    key = running.pop(task)
                    node_id = key[0]
                    node = ir.node(node_id)
                    output = _task_output(task)
                    selected = _finalize(node, output, ir, state)
                    delta = scheduler.complete(ir, state, key, selected)
                    state.complete(state.occurrences[key], output, delta)
                    del output, task, delta
                    if completions.empty():
                        break
                    task = completions.get_nowait()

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
        except (ExecutionFailure, LoopControlError, WorkflowNoOutput) as exc:
            info = _failure_info(exc, node_id)
            _logger.debug(
                "Workflow %s invocation %s failed in %s: %s",
                ir.workflow_id,
                invocation_id,
                info.phase,
                info.message,
            )
            return InvocationResult(invocation_id, "failed", error=info)
        finally:
            await _stop_tasks(running)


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


def _start_node(
    node: NodeIR, occurrence: Occurrence, state: InvocationState
) -> asyncio.Task[Any]:
    occurrence.status = "running"
    context = state.context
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
    return asyncio.create_task(execute_node(node, prepared, execution_context))


def _task_output(task: asyncio.Task[Any]) -> Any:
    if task.cancelled():
        raise ExecutionFailure(
            "operator", RuntimeError("Operator task cancelled itself.")
        )
    return task.result()


def _finalize(
    node: NodeIR, output: Any, workflow: WorkflowIR, state: InvocationState
) -> set[str]:
    if (binding := node.definition.output_binding) is not None:
        edit = edit_context(state.context)
        try:
            result = call_hook(binding, OutputBindingContext(edit, output))
            if result is not None:
                raise ContractError("OutputBinding must return None.")
            state.context = commit_context(edit)
        except asyncio.CancelledError as exc:
            raise_user_cancelled("output_binding", exc)
        except Exception as exc:
            raise ExecutionFailure("output_binding", exc) from exc

    selected = set()
    ctx = ConditionContext(state.context, node.id, output)
    for edge in workflow.outgoing(node.id):
        if edge.condition is None:
            selected.add(edge.id)
            continue
        try:
            decision = call_hook(edge.condition, ctx)
            if type(decision) is not bool:
                raise ContractError("Condition must return bool.")
        except asyncio.CancelledError as exc:
            raise_user_cancelled("condition", exc)
        except Exception as exc:
            raise ExecutionFailure("condition", exc) from exc
        if decision:
            selected.add(edge.id)
    return selected


def _failure_info(exc: Exception, node_id: str | None) -> ErrorInfo:
    phase = "scheduler"
    index = None
    if isinstance(exc, ExecutionFailure):
        phase = exc.phase
        index = exc.unit_index
        exc = exc.cause
    if isinstance(exc, WorkflowNoOutput):
        node_id = None
        phase = "invocation"
    return ErrorInfo(
        type(exc).__name__, str(exc), node_id, phase, index, getattr(exc, "code", None)
    )


async def _stop_tasks(running: dict[asyncio.Task[Any], OccurrenceKey]) -> None:
    for task in running:
        task.cancel()
    if running:
        await asyncio.gather(*running, return_exceptions=True)
