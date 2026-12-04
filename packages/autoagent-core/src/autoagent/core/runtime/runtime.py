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
    InvocationControlError,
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

InvocationStatus = Literal[
    "created",
    "running",
    "pausing",
    "paused",
    "cancelling",
    "completed",
    "failed",
    "cancelled",
]
InvocationResultStatus = Literal["paused", "completed", "failed", "cancelled"]


@dataclass(frozen=True, slots=True)
class InvocationResult:
    invocation_id: str
    status: InvocationResultStatus
    outputs: dict[str, Any]
    errors: tuple[ErrorInfo, ...]


class Invocation:
    """One workflow execution driven by its caller."""

    def __init__(
        self,
        workflow: Workflow | WorkflowIR,
        *,
        invocation_id: str | None = None,
        input: Any = UNSET,
        context: Mapping[str, Any] | None = None,
        entry: str | None = None,
    ) -> None:
        if invocation_id is not None and (
            not isinstance(invocation_id, str) or not invocation_id.strip()
        ):
            raise ValueError("Invocation ID must be a non-empty string.")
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
        self._id = uuid4().hex if invocation_id is None else invocation_id
        self._status: InvocationStatus = "created"
        self._execution: tuple[WorkflowIR, InvocationState] | None = (ir, state)
        self._owner: asyncio.AbstractEventLoop | None = None
        self._completions: asyncio.Queue[asyncio.Task[Any] | None] | None = None
        self._pause_waiter: asyncio.Future[InvocationStatus] | None = None
        self._cancel_waiter: asyncio.Future[InvocationResult] | None = None

    @property
    def id(self) -> str:
        return self._id

    @property
    def status(self) -> InvocationStatus:
        return self._status

    async def run(self) -> InvocationResult:
        """Drive an invocation to its next stable boundary."""
        owner = self._admit("run", ("created", "paused"))
        first_drive = self._status == "created"
        self._owner = owner
        self._status = "running"
        assert self._execution is not None
        ir, state = self._execution
        completions: asyncio.Queue[asyncio.Task[Any] | None] = asyncio.Queue()
        self._completions = completions
        running: dict[asyncio.Task[Any], OccurrenceKey] = {}
        try:
            try:
                if first_drive:
                    scheduler = loop if ir.loop_regions else dag
                    state.apply(scheduler.initialize(ir, state))
                    _logger.debug(
                        "Started workflow %s invocation %s", ir.workflow_id, self.id
                    )
                boundary = await self._drive(ir, state, completions, running)
            except BaseException as exc:
                if isinstance(exc, asyncio.CancelledError):
                    self._begin_cancellation()
                try:
                    await self._cleanup(state, running)
                except asyncio.CancelledError:
                    # Preserve the error that stopped the drive after cleanup.
                    pass
                raise
            if boundary != "paused":
                await self._cleanup(state, running)
            if self._status == "cancelling":
                boundary = "cancelled"
            return self._finish(boundary)
        except asyncio.CancelledError:
            try:
                if self._cancel_waiter is None:
                    self._publish("cancelled")
                else:
                    self._finish("cancelled")
            except BaseException as exc:
                self._publish_defect(exc)
                raise
            raise
        except BaseException as exc:
            self._publish_defect(exc)
            raise

    async def pause(self) -> InvocationStatus:
        """Stop admitting nodes and wait for the boundary reached by the drive."""
        owner = self._admit("pause", ("running",))
        self._status = "pausing"
        waiter = owner.create_future()
        self._pause_waiter = waiter
        self._wake_drive()
        return await asyncio.shield(waiter)

    async def cancel(self) -> InvocationResult:
        """Terminate execution, preserving previously committed outcomes."""
        owner = self._admit("cancel", ("created", "running", "pausing", "paused"))
        if self._status in ("created", "paused"):
            self._begin_cancellation()
            assert self._execution is not None
            try:
                self._execution[1].cancel_ready()
                return self._finish("cancelled")
            except BaseException as exc:
                self._publish_defect(exc)
                raise
        self._begin_cancellation()
        waiter = owner.create_future()
        self._cancel_waiter = waiter
        self._wake_drive()
        return await asyncio.shield(waiter)

    def _admit(
        self, operation: str, allowed: tuple[InvocationStatus, ...]
    ) -> asyncio.AbstractEventLoop:
        if self._status not in allowed:
            raise InvocationControlError(
                f"Cannot {operation} an invocation in state {self._status!r}."
            )
        owner = asyncio.get_running_loop()
        if self._owner is not None and self._owner is not owner:
            raise InvocationControlError(
                f"Cannot {operation} outside the owning event loop."
            )
        return owner

    def _wake_drive(self) -> None:
        assert self._completions is not None
        self._completions.put_nowait(None)

    def _begin_cancellation(self) -> None:
        self._status = "cancelling"

    async def _cleanup(
        self,
        state: InvocationState,
        running: dict[asyncio.Task[Any], OccurrenceKey],
    ) -> None:
        try:
            state.cancel_ready()
            for key in running.values():
                state.cancel(state.occurrences[key])
        finally:
            try:
                await cancel_tasks(running, on_cancel=self._begin_cancellation)
            finally:
                for task in running:
                    if not task.cancelled():
                        error = task.exception()
                        if error is not None and not isinstance(
                            error, ExecutionFailure
                        ):
                            raise error

    def _finish(self, status: InvocationResultStatus) -> InvocationResult:
        if status == "paused":
            result = InvocationResult(self.id, status, {}, ())
        else:
            assert self._execution is not None
            ir, state = self._execution
            outputs = {
                key: materialize(state.exit_outputs[key])
                for key in ir.exit_node_ids
                if key in state.exit_outputs
            }
            result = InvocationResult(self.id, status, outputs, tuple(state.errors))
        self._publish(status, result)
        return result

    def _detach_drive(
        self, status: InvocationResultStatus
    ) -> tuple[
        asyncio.Future[InvocationStatus] | None, asyncio.Future[InvocationResult] | None
    ]:
        self._status = status
        self._completions = None
        pause, cancel = self._pause_waiter, self._cancel_waiter
        self._pause_waiter = self._cancel_waiter = None
        if status != "paused":
            self._execution = None
            self._owner = None
        return pause, cancel

    def _publish(
        self, status: InvocationResultStatus, result: InvocationResult | None = None
    ) -> None:
        pause, cancel = self._detach_drive(status)
        if pause is not None:
            pause.set_result(status)
        if cancel is not None:
            assert result is not None
            cancel.set_result(result)

    def _publish_defect(self, error: BaseException) -> None:
        for waiter in self._detach_drive("failed"):
            if waiter is not None:
                waiter.set_exception(error)
                # The accepted control caller may have stopped waiting.
                waiter.exception()

    async def _drive(
        self,
        ir: WorkflowIR,
        state: InvocationState,
        completions: asyncio.Queue[asyncio.Task[Any] | None],
        running: dict[asyncio.Task[Any], OccurrenceKey],
    ) -> InvocationResultStatus:
        scheduler = loop if ir.loop_regions else dag
        fail_fast = ir.failure_policy == "fail_fast"
        continue_branch = ir.failure_policy == "continue_running_branch"
        errors = state.errors
        key: OccurrenceKey | None = None
        try:
            while self._status != "cancelling" and not (errors and fail_fast):
                while self._status == "running" and state.ready:
                    key = state.ready.popleft()
                    node = ir.node(key[0])
                    try:
                        task = asyncio.create_task(
                            execute_node(
                                node,
                                *_prepare_node(ir, node, state.occurrences[key], state),
                            )
                        )
                    except ExecutionFailure as exc:
                        _node_failed(ir, state, key, exc, running.values())
                        if not continue_branch:
                            break
                        continue
                    running[task] = key
                    task.add_done_callback(completions.put_nowait)
                if not running or (errors and fail_fast):
                    break

                task = await completions.get()
                while task is not None and self._status != "cancelling":
                    key = running.pop(task)
                    node = ir.node(key[0])
                    output = None
                    try:
                        output = task.result()
                        selected = _finalize(
                            node, output, ir, state, route=not errors or continue_branch
                        )
                    except ExecutionFailure as exc:
                        _node_failed(ir, state, key, exc, running.values())
                    else:
                        delta = (
                            scheduler.complete(ir, state, key, selected)
                            if selected is not None
                            else None
                        )
                        state.complete(state.occurrences[key], output, delta)
                    finally:
                        del task, output
                    if (errors and fail_fast) or completions.empty():
                        break
                    task = completions.get_nowait()

            if self._status == "cancelling":
                return "cancelled"
            if state.ready:
                return "paused"
            if not errors or continue_branch:
                _check_quiescence(state)
            if not errors and not state.exit_outputs:
                raise WorkflowNoOutput("No structural exit completed.")
        except (LoopControlError, WorkflowNoOutput, WorkflowStalled) as exc:
            errors.append(_failure_info(exc, key))
        return "failed" if errors else "completed"


def _node_failed(
    workflow: WorkflowIR,
    state: InvocationState,
    key: OccurrenceKey,
    error: ExecutionFailure,
    running: Iterable[OccurrenceKey],
) -> None:
    first_failure = not state.errors
    state.errors.append(_failure_info(error, key))
    if workflow.failure_policy == "continue_running_branch":
        scheduler = loop if state.uses_loops else dag
        state.fail(state.occurrences[key], scheduler.fail(workflow, state, key))
    else:
        state.fail(state.occurrences[key], None)
        if first_failure:
            state.stop_scheduling(running)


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


def _failure_info(exc: Exception, key: OccurrenceKey | None) -> ErrorInfo:
    phase = "scheduler"
    if isinstance(exc, WorkflowNoOutput):
        key = None
        phase = "invocation"
    elif isinstance(exc, WorkflowStalled):
        key = None
    node_id, scope = key if key is not None else (None, None)
    location = (
        None
        if scope is None
        else tuple((frame.loop_region_id, frame.iteration) for frame in scope)
    )
    if isinstance(exc, ExecutionFailure):
        exc.detach()
        return ErrorInfo(
            exc.error_type,
            str(exc),
            node_id,
            exc.phase,
            exc.unit_index,
            exc.error_code,
            location,
        )
    return ErrorInfo(
        type(exc).__name__,
        str(exc),
        node_id,
        phase,
        code=getattr(exc, "code", None),
        scope=location,
    )
