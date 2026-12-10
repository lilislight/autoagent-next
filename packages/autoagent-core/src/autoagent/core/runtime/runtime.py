"""Drive one invocation and commit graph transitions on its owning event loop."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Mapping
from dataclasses import asdict, dataclass, field
from functools import partial
from heapq import heapify, heappush
from time import monotonic_ns
from typing import Any
from uuid import uuid4

from .._event_recording import (
    CallTrace,
    EventRecorder,
    NodeTrace,
    RoutingTrace,
    call_identity,
    event_data,
    event_error,
    event_exception,
    seconds_ns,
)
from .._user_event_recording import UserEventCall, UserEventRecorder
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
from ..events import (
    _NO_DATA,
    EventSink,
    RuntimeEventTiming,
    RuntimeEventType,
    _sink_configuration,
)
from ..executor.hooks import call_hook
from ..executor.node import finish_map, prepare_input, prepare_map
from ..executor.unit import (
    ExecutionFailure,
    SegmentSuspension,
    cancel_tasks,
    execute_segment,
    retry_delay,
)
from ..scheduler import dag, loop
from ..scheduler.models import OccurrenceKey
from ..scheduler.quiescence import check_quiescence
from ..suspension import _current, _SlotAccess
from ..values import (
    EMPTY_CONTEXT,
    _FrozenList,
    commit_context,
    context_changes,
    edit_context,
    freeze,
    prepare_context,
)
from ..workflow import ConditionContext, OutputBinding, OutputBindingContext, Workflow
from ._recovery import (
    RecoveryRecorder,
    RecoveryWriteError,
    _key,
    _load_error,
    _restore_failure,
)
from .result import (
    InvocationResult,
    InvocationState,
    InvocationStatus,
    ObservationChanges,
    SuspensionID,
    SuspensionInfo,
)
from .state import NodeExecution, Occurrence, RuntimeState, Unit, WaitingSegment

_logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _Drive:
    boundary: asyncio.Future[InvocationResult]
    completions: asyncio.Queue[asyncio.Task[Any] | None] = field(
        default_factory=asyncio.Queue
    )
    tasks: dict[asyncio.Task[Any], OccurrenceKey] = field(default_factory=dict)
    maps: defaultdict[OccurrenceKey, set[asyncio.Task[Any]]] = field(
        default_factory=lambda: defaultdict(set)
    )
    cancelled: set[asyncio.Task[Any]] = field(default_factory=set)

    def wake(self) -> None:
        self.completions.put_nowait(None)

    def submit(
        self,
        state: RuntimeState,
        node: NodeIR,
        key: OccurrenceKey,
        execution: NodeExecution,
        unit: int | Unit,
    ) -> None:
        if state.recovery is not None:
            timeout = node.definition.timeout
            state.recovery.claim(
                key, unit, None if timeout is None else timeout.seconds
            )
        task = asyncio.create_task(_run_slot(state, self, key, node, execution, unit))
        self.tasks[task] = key
        if node.definition.map is not None:
            self.maps[key].add(task)
        execution.active += 1
        task.add_done_callback(self.completions.put_nowait)

    def take(self, task: asyncio.Task[Any]) -> OccurrenceKey:
        key = self.tasks.pop(task)
        self.cancelled.discard(task)
        if key in self.maps:
            workers = self.maps[key]
            workers.remove(task)
            if not workers:
                del self.maps[key]
        return key

    def cancel_map(self, key: OccurrenceKey) -> None:
        current = asyncio.current_task()
        for task in self.maps[key]:
            if task is not current:
                task.cancel()
                self.cancelled.add(task)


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
        event_sink: EventSink | None = None,
        _recovery: RecoveryRecorder | None = None,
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
        self._id = uuid4().hex if invocation_id is None else invocation_id
        self._ir: WorkflowIR | None = ir
        captured_input = _entry_input(ir.node(entry_id), input)
        captured_context = prepare_context(context)
        self._state: RuntimeState | None = RuntimeState(
            ir,
            entry_id,
            captured_input,
            captured_context,
        )
        self._terminal: InvocationResult | None = None
        self._owner: asyncio.AbstractEventLoop | None = None
        self._active: _Drive | None = None
        events = self._configure_events(self._state, event_sink)
        if _recovery is not None:
            _recovery.attach(self._state, ir, self.id)
            _recovery.commit("created")
        if events is not None:
            started = monotonic_ns()
            data = _NO_DATA
            if events.full:
                values = {"context": captured_context}
                if captured_input is not UNSET:
                    values["input"] = (
                        _FrozenList(captured_input, typed=True)
                        if type(captured_input) is list
                        else captured_input
                    )
                data = event_data(values)
            events.emit(
                "InvocationCreated",
                {"workflow_id": ir.workflow_id, "entry_node_id": entry_id},
                data=data,
                started=started,
            )

    def _configure_events(
        self, state: RuntimeState, sink: EventSink | None
    ) -> EventRecorder | None:
        if sink is not None:
            level, user_enabled = _sink_configuration(sink)
            if user_enabled:
                state.user_events = UserEventRecorder(self.id, sink)
            if level is not None:
                state.events = EventRecorder(self.id, sink, level)
        return state.events

    @property
    def id(self) -> str:
        return self._id

    @property
    def result(self) -> InvocationResult:
        """Read the current live observation or the final settled result."""
        if self._terminal is not None:
            return self._terminal
        return InvocationResult(self._id, InvocationState(self._state.observation))

    async def watch(self) -> AsyncIterator[InvocationResult]:
        """Yield the latest observation on public changes, then the final result."""
        if self._terminal is not None:
            yield self._terminal
            return

        owner = asyncio.get_running_loop()
        self._check_owner("watch", owner)
        observation = self._state.observation
        if observation.changes is None:
            observation.changes = ObservationChanges()
        changes = observation.changes
        while self._terminal is None:
            revision = changes.revision
            yield self.result
            if asyncio.get_running_loop() is not owner:
                raise InvocationControlError(
                    "Cannot continue watching on a different event loop."
                )
            self._check_owner("watch", owner)
            await changes.wait(revision)
        yield self._terminal

    async def run(self) -> InvocationResult:
        """Drive a created, paused, or suspended invocation to a stable boundary."""
        owner, state = self._admit("run", ("created", "paused", "suspended"))
        return await self._drive(owner, state)

    async def pause(self) -> InvocationResult:
        """Stop admitting segments and wait for a safe boundary."""
        _, state = self._admit("pause", ("running", "suspended"))
        if state.observation.status == "suspended":
            return _publish_boundary(state, self._finish(state, "paused"))
        state.observation.set_status("pausing")
        drive = self._active
        drive.wake()
        return await asyncio.shield(drive.boundary)

    async def cancel(self) -> InvocationResult:
        """Terminate execution and preserve previously committed products."""
        _, state = self._admit(
            "cancel", ("created", "running", "pausing", "paused", "suspended")
        )
        self._begin_cancellation(state)
        drive = self._active
        if state.recovery is not None:
            try:
                state.recovery.commit("cancel_requested")
            except RecoveryWriteError:
                if drive is None:
                    state.discard_execution()
                    self._finish(state, "failed")
                else:
                    drive.wake()
                raise
        if drive is None:
            try:
                state.discard_execution()
            except BaseException as exc:
                _publish_boundary(
                    state, self._finish(state, "failed", error=exc), error=exc
                )
                raise
            return _publish_boundary(state, self._finish(state, "cancelled"))
        drive.wake()
        return await asyncio.shield(drive.boundary)

    async def resume(self, responses: Mapping[SuspensionID, Any]) -> InvocationResult:
        """Atomically accept responses and wait for the resulting drive boundary."""
        owner, state = self._accept_responses(
            "resume", ("running", "paused", "suspended"), responses
        )
        del responses
        if self._terminal is not None:
            return self._terminal
        drive = self._active
        if drive is None:
            return await self._drive(owner, state)
        return await asyncio.shield(drive.boundary)

    def respond(self, responses: Mapping[SuspensionID, Any]) -> None:
        """Atomically stage responses without driving or waiting for execution."""
        self._accept_responses(
            "respond", ("running", "pausing", "paused", "suspended"), responses
        )

    def _accept_responses(
        self,
        operation: str,
        allowed: tuple[InvocationStatus, ...],
        responses: Mapping[SuspensionID, Any],
    ) -> tuple[asyncio.AbstractEventLoop, RuntimeState]:
        owner, state = self._admit(operation, allowed)
        if not isinstance(responses, Mapping):
            raise InvocationControlError(
                f"{operation.capitalize()} requires a non-empty response mapping."
            )

        ir = self._ir
        batch: dict[SuspensionID, Any] = {}
        for suspension_id, response in responses.items():
            if not isinstance(suspension_id, str) or suspension_id in batch:
                raise InvocationControlError(
                    f"{operation.capitalize()} requires distinct suspension IDs."
                )
            waiting = state.suspensions.get(suspension_id)
            if waiting is None:
                raise InvocationControlError(
                    f"Unknown suspension ID {suspension_id!r}."
                )
            handler = ir.node(waiting.occurrence[0]).continuations[waiting.continuation]
            try:
                batch[suspension_id] = handler.inputs[1].capture(response)
            except ContractError as exc:
                raise InvocationControlError(
                    f"Invalid response to suspension {suspension_id!r}: {exc}"
                ) from exc

        if not batch:
            raise InvocationControlError(
                f"{operation.capitalize()} requires a non-empty response mapping."
            )

        # Mapping iteration and contract validation can call user code.
        # Check that targets and admission still hold before committing anything.
        self._admit(operation, allowed)
        for suspension_id in batch:
            if suspension_id not in state.suspensions:
                raise InvocationControlError(
                    f"Unknown suspension ID {suspension_id!r}."
                )
        events = state.events
        ready_ns = monotonic_ns() if events is not None and events.standard else None
        user_responses = None
        for suspension_id, response in batch.items():
            waiting = state.suspensions.pop(suspension_id)
            del state.observation.suspensions[suspension_id]
            execution = state.executions[waiting.occurrence]
            execution.suspensions.remove(suspension_id)
            waiting.unit.continuation = waiting.continuation, waiting.output, response
            execution.enqueue(waiting.unit)
            state.runnable[waiting.occurrence] = None
            if state.recovery is not None:
                state.recovery.set_work(waiting.occurrence, waiting.unit, "pending")
            if ready_ns is not None:
                events.nodes[waiting.occurrence].accept_response(
                    waiting.unit.index, ready_ns
                )
            if waiting.user_call is not None and state.user_events is not None:
                if user_responses is None:
                    user_responses = []
                user_responses.append(
                    (
                        suspension_id,
                        waiting.occurrence,
                        waiting.continuation,
                        waiting.user_call,
                    )
                )
        del waiting
        if state.observation.status == "running":
            # Accepted continuations can run even if event delivery is interrupted.
            self._active.wake()
        if state.recovery is not None:
            try:
                state.recovery.commit("responses")
            except RecoveryWriteError:
                if self._active is None:
                    state.discard_execution()
                    self._finish(state, "failed")
                raise
        state.observation.publish()
        if events is not None:
            started = monotonic_ns()
            events.emit(
                "SuspensionResponded",
                {"suspension_ids": tuple(batch)},
                data=event_data(batch) if events.full else _NO_DATA,
                started=started,
            )
        if user_responses is not None:
            for suspension_id, key, continuation, user_call in user_responses:
                state.user_events.map(
                    ir.node(key[0]).user_events.responded,
                    "responded",
                    key,
                    batch[suspension_id],
                    call=user_call,
                    suspension_id=suspension_id,
                    continuation_name=continuation,
                )
        return owner, state

    def _admit(
        self, operation: str, allowed: tuple[InvocationStatus, ...]
    ) -> tuple[asyncio.AbstractEventLoop, RuntimeState]:
        state = self._state
        status = (
            state.observation.status
            if state is not None
            else self._terminal.state.status
        )
        if status not in allowed:
            raise InvocationControlError(
                f"Cannot {operation} an invocation in state {status!r}."
            )
        if state.recovery is not None and state.recovery.delivering:
            raise InvocationControlError(
                "The recovery storage callback cannot drive this invocation."
            )
        owner = asyncio.get_running_loop()
        self._check_owner(operation, owner)
        return owner, state

    def _check_owner(self, operation: str, loop: asyncio.AbstractEventLoop) -> None:
        if self._owner is not None and self._owner is not loop:
            raise InvocationControlError(
                f"Cannot {operation} outside the owning event loop."
            )

    def _begin_cancellation(self, state: RuntimeState) -> None:
        state.invalidate_suspensions()
        state.observation.set_status("cancelling")

    def _finish(
        self,
        state: RuntimeState,
        status: InvocationStatus,
        *,
        error: BaseException | None = None,
    ) -> InvocationResult:
        observation = state.observation
        observation.status = status
        if state.recovery is not None and state.recovery.failure is None:
            try:
                state.recovery.commit("boundary")
            except RecoveryWriteError as exc:
                # No physical slots are left at a stable boundary.
                state.discard_execution()
                state.context = EMPTY_CONTEXT
                failed = self._finish(state, "failed", error=exc)
                _publish_boundary(state, failed, error=exc)
                raise
        if status in ("paused", "suspended"):
            result = InvocationResult(self.id, InvocationState(observation.boundary()))
        else:
            observation.exit_ids = tuple(
                key for key in observation.exit_ids if key in observation.outputs
            )
            result = InvocationResult(self.id, InvocationState(observation))
            self._terminal = result
            self._ir = self._state = self._owner = None
        drive, self._active = self._active, None
        if drive is not None:
            if error is None:
                drive.boundary.set_result(result)
            else:
                drive.boundary.set_exception(error)
                drive.boundary.exception()
        observation.publish()
        if self._terminal is not None:
            observation.changes = None
        return result

    async def _drive(
        self, owner: asyncio.AbstractEventLoop, state: RuntimeState
    ) -> InvocationResult:
        ir = self._ir
        previous = state.observation.status
        first = previous == "created"
        self._owner = owner
        drive = self._active = _Drive(owner.create_future())
        scheduler = loop if state.uses_loops else dag
        try:
            try:
                state.observation.set_status("running")
                if (events := state.events) is not None:
                    if first:
                        events.emit("InvocationStarted")
                    else:
                        events.emit("InvocationResumed", {"previous_status": previous})
                if first:
                    state.apply(scheduler.initialize(ir, state))
                    _logger.debug(
                        "Started workflow %s invocation %s", ir.workflow_id, self.id
                    )
                status = await _drive_segments(ir, state, drive)
            except BaseException as exc:
                if isinstance(exc, asyncio.CancelledError):
                    self._begin_cancellation(state)
                try:
                    await _cleanup(state, drive)
                except asyncio.CancelledError:
                    # The original defect or driver cancellation takes precedence.
                    pass
                raise
            if status not in ("paused", "suspended"):
                await _cleanup(state, drive)
                if state.observation.status == "cancelling":
                    status = "cancelled"
            result = self._finish(state, status)
        except asyncio.CancelledError:
            _publish_boundary(state, self._finish(state, "cancelled"), native=True)
            raise
        except BaseException as exc:
            if self._terminal is None:
                _publish_boundary(
                    state, self._finish(state, "failed", error=exc), error=exc
                )
            raise
        return _publish_boundary(state, result)


_BOUNDARY_EVENTS: dict[InvocationStatus, RuntimeEventType] = {
    "paused": "InvocationPaused",
    "suspended": "InvocationSuspended",
    "completed": "InvocationCompleted",
    "failed": "InvocationFailed",
    "cancelled": "InvocationCancelled",
}


def _publish_boundary(
    state: RuntimeState,
    result: InvocationResult,
    *,
    error: BaseException | None = None,
    native: bool = False,
) -> InvocationResult:
    events = state.events
    if events is None:
        return result
    status = result.state.status
    if status in ("paused", "suspended"):
        events.emit(_BOUNDARY_EVENTS[status])
        return result
    reason = None
    payload = None
    if status == "failed":
        reason = "invocation_failed" if error is None else "runtime_error"
        payload = {"errors": tuple(event_error(error) for error in result.errors)}
        if error is not None:
            payload["terminal_error"] = event_exception(error)
    elif status == "cancelled":
        payload = {"reason": "native_cancellation" if native else "cancel"}
        reason = "invocation_cancelled"
    for key in tuple(events.nodes):
        events.end_node(key, "NodeCancelled", {"reason": reason} if reason else None)
    started = monotonic_ns()
    timing = RuntimeEventTiming(
        elapsed_ns=started - events.created_ns,
        event_overhead_ns=events.overhead_ns,
    )
    data = (
        event_data({key: state.observation.outputs[key] for key in result.outputs})
        if events.full
        else _NO_DATA
    )
    events.emit(
        _BOUNDARY_EVENTS[status], payload, timing=timing, data=data, started=started
    )
    return result


async def _cleanup(state: RuntimeState, drive: _Drive) -> None:
    def native_cancel() -> None:
        state.observation.set_status("cancelling")

    try:
        state.discard_execution()
        state.context = EMPTY_CONTEXT
        if (events := state.events) is not None:
            reason = (
                "invocation_cancelled"
                if state.observation.status == "cancelling"
                else "invocation_abandoned"
            )
            events.begin_cancelling_nodes(reason)
    finally:
        try:
            await cancel_tasks(
                drive.tasks, already_cancelled=drive.cancelled, on_cancel=native_cancel
            )
        finally:
            drive.tasks.clear()
            drive.maps.clear()
            drive.cancelled.clear()
            while not drive.completions.empty():
                drive.completions.get_nowait()


async def _drive_segments(
    ir: WorkflowIR, state: RuntimeState, drive: _Drive
) -> InvocationStatus:
    errors = state.observation.errors
    fail_fast = ir.failure_policy == "fail_fast"
    clock = asyncio.get_running_loop().time
    key: OccurrenceKey | None = None
    try:
        if state.recovery is not None and state.recovery.restoring:
            outcome = _resume_checkpoint(ir, state, drive)
            if outcome is not None:
                return outcome
        while state.observation.status != "cancelling" and not (errors and fail_fast):
            if state.recovery is not None:
                state.recovery.check()
            if state.observation.status == "running":
                if state.retries:
                    state.activate_due_retries(clock())
                # An empty Map can finalize during admission and ready new nodes.
                for _ in range(len(state.ready)):
                    if not state.ready or (errors and fail_fast):
                        break
                    key = state.ready.popleft()
                    _start_node(ir, state, key)
                if not (errors and fail_fast):
                    _admit_segments(ir, state, drive)
            if errors and fail_fast:
                break

            if state.observation.status == "pausing" and not drive.tasks:
                break

            if state.ready and state.observation.status == "running":
                await asyncio.sleep(0)
                if drive.completions.empty():
                    continue
            if not drive.completions.empty():
                task = drive.completions.get_nowait()
            elif state.retries and state.observation.status == "running":
                try:
                    async with asyncio.timeout_at(state.retries[0][0]):
                        task = await drive.completions.get()
                except TimeoutError:
                    continue
            elif drive.tasks:
                task = await drive.completions.get()
            else:
                break

            while True:
                if state.observation.status == "cancelling":
                    break
                if task is not None:
                    key = drive.tasks[task]
                    _settle_slot(ir, state, drive, task)
                    del task
                if (errors and fail_fast) or drive.completions.empty():
                    break
                task = drive.completions.get_nowait()

        if state.recovery is not None:
            state.recovery.check()
        if state.observation.status == "cancelling":
            return "cancelled"
        pausing = state.observation.status == "pausing"
        if (
            pausing
            and not (errors and fail_fast)
            and (state.ready or state.runnable or state.retries)
        ):
            return "paused"
        if not errors or ir.failure_policy == "continue_running_branch":
            check_quiescence(ir, state)
        if not (errors and fail_fast):
            if any(
                execution.remaining != len(execution.suspensions or ())
                for execution in state.executions.values()
            ):
                raise WorkflowStalled(
                    "An unfinished node has work without a runnable or suspended segment."
                )
            if state.suspensions:
                return "paused" if pausing else "suspended"
        if not errors and not state.observation.outputs:
            raise WorkflowNoOutput("No structural exit completed.")
    except (LoopControlError, WorkflowNoOutput, WorkflowStalled) as exc:
        if key is None and state.recovery is not None:
            key = state.recovery.resume_key
        info = _failure_info(exc, key)
        errors.append(info)
        state.invalidate_suspensions()
        if state.recovery is not None:
            state.recovery.terminal_failure = True
            state.recovery.clear_frame()
            state.recovery.commit("scheduler_failed")
        if state.events is not None and not isinstance(exc, WorkflowNoOutput):
            state.events.emit(
                "SchedulerFailed",
                {
                    "node_id": info.node_id,
                    "scope": key[1] if info.node_id is not None else None,
                    "error": event_error(info),
                },
            )
        state.observation.publish()
    return "failed" if errors else "completed"


def _resume_checkpoint(
    ir: WorkflowIR, state: RuntimeState, drive: _Drive
) -> InvocationStatus | None:
    recovery = state.recovery
    recovery.restoring = False
    if recovery.cancel_on_drive:
        state.observation.set_status("cancelling")
        return "cancelled"
    if recovery.terminal_failure:
        return "failed"
    if state.retries:
        now = asyncio.get_running_loop().time()
        wall = recovery.wall_clock()
        state.retries = [
            (now + max(0, deadline - wall), sequence, key, unit)
            for deadline, sequence, key, unit in state.retries
        ]
        heapify(state.retries)
    if recovery.frame is not None:
        stage, identity, args = recovery.frame
        key = _key(identity)
        recovery.resume_key = key
        if stage in ("start", "prepared", "prepare_failed"):
            _start_node(ir, state, key, restored=(stage, args))
        elif stage == "failure":
            _fail_route(ir, state, state.occurrences[key], _load_error(args[0]))
            _record_node_settlement(state, key)
        elif stage == "finish_failed":
            _node_failed(ir, state, key, _restore_failure(args[0]))
        else:
            _complete_node(
                ir,
                state,
                key,
                ir.node(key[0]),
                args[0] if args else UNSET,
                recovery.frame_execution,
                restored=(stage, args),
            )
    for key in tuple(recovery.finished):
        if state.observation.errors and ir.failure_policy == "fail_fast":
            break
        recovery.resume_key = key
        execution = state.executions.pop(key)
        state.runnable.pop(key, None)
        if execution.failure is not None:
            _node_failed(ir, state, key, execution.failure)
        else:
            _complete_node(ir, state, key, ir.node(key[0]), execution.output, execution)
    if not (state.observation.errors and ir.failure_policy == "fail_fast"):
        for key, unit in recovery.claimed:
            execution = state.executions.get(key)
            if execution is not None and not execution.abandoned:
                drive.submit(state, ir.node(key[0]), key, execution, unit)
    recovery.claimed.clear()
    recovery.resume_key = None
    return None


def _start_node(
    ir: WorkflowIR,
    state: RuntimeState,
    key: OccurrenceKey,
    *,
    restored: tuple | None = None,
) -> None:
    node = ir.node(key[0])
    occurrence = state.occurrences[key]
    occurrence.status = "running"
    recovery = state.recovery
    if recovery is not None and restored is None:
        recovery.mark_frame("start", key)
    events = state.events
    trace = None
    if events is not None:
        if restored is None:
            events.start_node(key, occurrence.activations)
        if events.standard:
            trace = events.nodes[key]
    try:
        if restored is not None and restored[0] == "prepared":
            stored, context = restored[1]
            prepared = stored[0] if stored else UNSET
            state.consume_inputs(occurrence)
        elif restored is not None and restored[0] == "prepare_failed":
            raise _restore_failure(restored[1][0])
        else:
            prepared, context = _prepare_node(ir, node, occurrence, state, trace)
    except ExecutionFailure as exc:
        _node_failed(ir, state, key, exc)
        return

    if node.definition.map is None:
        execution = NodeExecution(prepared, context, 1)
    elif prepared:
        execution = NodeExecution(
            prepared, context, len(prepared), [None] * len(prepared)
        )
    else:
        _complete_node(
            ir, state, key, node, None, NodeExecution(prepared, context, 0, [])
        )
        return
    state.executions[key] = execution
    state.runnable[key] = None
    if recovery is not None:
        recovery.clear_frame()
        recovery.start_execution(key, execution)
    if trace is not None:
        trace.units_ready_ns = monotonic_ns()
        events.charge(trace.units_ready_ns, trace)


def _take_unit(execution: NodeExecution) -> int | Unit | None:
    """Claim a pending record or the index of a fresh unit."""
    if execution.pending:
        return execution.pending.popleft()
    size = len(execution.outputs) if execution.outputs is not None else 1
    index = execution.next_index
    if index == size:
        return None
    execution.next_index += 1
    return index


def _admit_segments(ir: WorkflowIR, state: RuntimeState, drive: _Drive) -> None:
    while state.runnable:
        key, _ = state.runnable.popitem(last=False)
        node, execution = ir.node(key[0]), state.executions[key]
        options = node.definition.map
        limit = options.max_concurrency if options is not None else 1
        while (
            not execution.abandoned
            and execution.active < limit
            and (unit := _take_unit(execution)) is not None
        ):
            drive.submit(state, node, key, execution, unit)


async def _run_slot(
    state: RuntimeState,
    drive: _Drive,
    key: OccurrenceKey,
    node: NodeIR,
    execution: NodeExecution,
    unit: int | Unit,
) -> None:
    options = node.definition.map
    timeout = node.definition.timeout
    initial_budget = None if timeout is None else timeout.seconds
    steps = 0
    events = state.events
    recovery = state.recovery
    user_events = state.user_events
    mappers = node.user_events if user_events is not None else None
    chunk_mapper = call_mapper = suspend_mapper = response_mapper = None
    if mappers is not None:
        chunk_mapper = mappers.chunk
        call_mapper = mappers.call_output
        suspend_mapper = mappers.suspended
        response_mapper = mappers.responded
    track_segments = (
        any(
            mapper is not None
            for mapper in (chunk_mapper, call_mapper, suspend_mapper, response_mapper)
        )
        if mappers is not None
        else False
    )
    trace = events.nodes[key] if events is not None else None
    call = None
    if trace is not None:
        trace.active_slots += 1
        if events.standard:
            bookkeeping = monotonic_ns()
            call = CallTrace(trace)
            events.charge(bookkeeping, trace)
    access = _SlotAccess(asyncio.current_task())
    token = _current.set(access)
    try:
        while not execution.abandoned and state.observation.status != "cancelling":
            fresh = type(unit) is int
            if fresh:
                index, budget, continuation = unit, initial_budget, None
            else:
                index, budget, continuation = unit.index, unit.budget, unit.continuation
                unit.continuation = None
            segment_index = 1
            handler_name = None
            if call is not None or (trace is not None and continuation is not None):
                bookkeeping = monotonic_ns()
                if fresh:
                    queued = trace.units_ready_ns
                else:
                    segment_index, queued = trace.take_progress(index)
                handler_name = None if continuation is None else continuation[0]
                if call is not None:
                    call.prepare(
                        index,
                        1 if fresh else unit.attempt,
                        segment_index,
                        handler_name,
                        queued,
                    )
                events.charge(bookkeeping, trace)
            user_call = on_chunk = None
            if track_segments or recovery is not None:
                segment_index = 1 if fresh else unit.user_segment
                handler_name = None if continuation is None else continuation[0]
                if chunk_mapper is not None:
                    handler = (
                        node.entry
                        if handler_name is None
                        else node.continuations[handler_name]
                    )
                    if handler.stream_kind is not None:
                        user_call = UserEventCall(
                            index,
                            1 if fresh else unit.attempt,
                            segment_index,
                            handler_name,
                        )
                        on_chunk = partial(
                            user_events.map, chunk_mapper, "chunk", key, call=user_call
                        )
            segment = execute_segment(
                node,
                execution.inputs[index] if options is not None else execution.inputs,
                execution.context,
                budget,
                continuation,
                access,
                call,
                on_chunk,
            )
            del continuation
            try:
                output = await segment
            except ExecutionFailure as exc:
                stopped = monotonic_ns() if call is not None else None
                exc.detach()
                if (
                    execution.abandoned
                    or state.observation.status == "cancelling"
                    or asyncio.current_task().cancelling()
                ):
                    if call is not None:
                        _cancelled_call(call, state, execution, stopped)
                    return
                attempt = 1 if fresh else unit.attempt
                delay = retry_delay(node, attempt, exc)
                if delay is None:
                    if options is not None:
                        exc.unit_index = index
                    execution.failure = exc
                    state.abandon_units(key, execution)
                    if options is not None:
                        drive.cancel_map(key)
                    if recovery is not None:
                        recovery.commit("segment_failed")
                    if call is not None:
                        call.end(
                            "OperatorCallFailed",
                            error=exc.info(key, unit_index=index),
                            stopped_ns=stopped,
                        )
                    return
                if fresh:
                    unit = Unit(index, attempt=attempt + 1, budget=initial_budget)
                else:
                    unit.attempt += 1
                    unit.budget = initial_budget
                    if track_segments or recovery is not None:
                        unit.user_segment = 1
                deadline = None
                if delay:
                    state.retry_order += 1
                    execution.delayed += 1
                    deadline = asyncio.get_running_loop().time() + delay
                    heappush(
                        state.retries,
                        (
                            deadline,
                            state.retry_order,
                            key,
                            unit,
                        ),
                    )
                    drive.wake()
                else:
                    execution.enqueue(unit)
                if recovery is not None:
                    if deadline is None:
                        recovery.set_work(key, unit, "pending")
                    else:
                        recovery.set_work(
                            key,
                            unit,
                            "retry",
                            recovery.wall_clock() + delay,
                            state.retry_order,
                        )
                    recovery.commit("segment_retry")
                if call is not None:
                    bookkeeping = monotonic_ns()
                    backoff = seconds_ns(delay)
                    trace.save_progress(
                        index, 1, bookkeeping if deadline is None else float(deadline)
                    )
                    events.charge(bookkeeping, trace)
                    call.end(
                        "OperatorCallFailed",
                        error=exc.info(key, unit_index=index),
                        will_retry=True,
                        backoff_ns=backoff,
                        stopped_ns=stopped,
                    )
            except asyncio.CancelledError:
                if call is not None:
                    _cancelled_call(call, state, execution)
                raise
            except BaseException as exc:
                if call is not None and call.started_ns is not None:
                    call.end(
                        "OperatorCallFailed",
                        error=event_exception(exc, key, index),
                    )
                raise
            else:
                stopped = monotonic_ns() if call is not None else None
                if execution.abandoned or state.observation.status == "cancelling":
                    if call is not None:
                        _cancelled_call(call, state, execution, stopped)
                    return
                if isinstance(output, SegmentSuspension):
                    if fresh:
                        unit = Unit(index)
                    if track_segments or recovery is not None:
                        unit.user_segment = segment_index + 1
                    response_enabled = response_mapper is not None or (
                        recovery is not None
                        and node.user_events is not None
                        and node.user_events.responded is not None
                    )
                    if suspend_mapper is not None or response_enabled:
                        user_call = UserEventCall(
                            index, unit.attempt, segment_index, handler_name
                        )
                    suspension_id = _suspend(
                        state,
                        key,
                        node,
                        execution,
                        unit,
                        output,
                        user_call if response_enabled else None,
                    )
                    if trace is not None:
                        _record_suspension(
                            trace,
                            unit,
                            output,
                            suspension_id,
                            segment_index,
                            handler_name,
                            call,
                            stopped,
                        )
                    if suspend_mapper is not None:
                        user_events.map(
                            suspend_mapper,
                            "suspended",
                            key,
                            output.output,
                            call=user_call,
                            suspension_id=suspension_id,
                            continuation_name=output.continuation,
                            request=output.request,
                        )
                else:
                    execution.remaining -= 1
                    if options is None:
                        execution.output = output
                        execution.inputs = UNSET
                        execution.context = EMPTY_CONTEXT
                    else:
                        execution.outputs[index] = output
                        if options.aggregate is None:
                            execution.inputs[index] = UNSET
                    if recovery is not None:
                        recovery.remove_work(key, index)
                        if options is not None:
                            recovery.map_cell("output", key, index, output)
                            if options.aggregate is None:
                                recovery.map_cell("input", key, index, UNSET)
                        if not execution.remaining:
                            recovery.finished[key] = None
                        recovery.commit("segment_output")
                    if call is not None:
                        call.end(
                            "OperatorCallCompleted",
                            data=output if trace.full else _NO_DATA,
                            stopped_ns=stopped,
                        )
                    if call_mapper is not None:
                        if user_call is None:
                            user_call = UserEventCall(
                                index,
                                1 if fresh else unit.attempt,
                                segment_index,
                                handler_name,
                            )
                        user_events.map(
                            call_mapper, "call_output", key, output, call=user_call
                        )
                del output
            finally:
                del segment

            steps += 1
            if steps % 64 == 0:
                await asyncio.sleep(0)
            if state.observation.status != "running" or execution.abandoned:
                return
            unit = _take_unit(execution)
            if unit is None:
                return
            if recovery is not None:
                recovery.claim(key, unit, initial_budget)
    finally:
        access.owner = None
        _current.reset(token)
        if trace is not None:
            trace.close_slot(
                invocation_cancelled=state.observation.status == "cancelling"
            )


def _cancelled_call(
    call: CallTrace,
    state: RuntimeState,
    execution: NodeExecution,
    stopped: int | None = None,
) -> None:
    reason = None
    if execution.failure is not None:
        reason = "map_sibling_failure"
    elif state.observation.status == "cancelling":
        reason = "invocation_cancelled"
    elif execution.abandoned:
        reason = "invocation_abandoned"
    call.end("OperatorCallCancelled", reason=reason, stopped_ns=stopped)


def _settle_slot(
    ir: WorkflowIR, state: RuntimeState, drive: _Drive, task: asyncio.Task[Any]
) -> None:
    key = drive.take(task)
    execution = state.executions[key]
    execution.active -= 1
    if task.cancelled():
        if execution.failure is None:
            raise RuntimeError(
                "Execution segment was cancelled before the invocation settled."
            )
    else:
        task.result()
    if execution.failure is not None:
        if not execution.active:
            del state.executions[key]
            if state.recovery is not None:
                state.recovery.finished.pop(key, None)
            _node_failed(ir, state, key, execution.failure)
    else:
        node = ir.node(key[0])
        if not execution.remaining and not execution.active:
            del state.executions[key]
            state.runnable.pop(key, None)
            _complete_node(ir, state, key, node, execution.output, execution)
        elif execution.pending or (
            node.definition.map is not None
            and execution.next_index < len(execution.inputs)
        ):
            state.runnable[key] = None


def _suspend(
    state: RuntimeState,
    key: OccurrenceKey,
    node: NodeIR,
    execution: NodeExecution,
    unit: Unit,
    suspended: SegmentSuspension,
    user_call: UserEventCall | None,
) -> str:
    suspension_id = uuid4().hex
    unit.budget = suspended.budget
    state.suspensions[suspension_id] = WaitingSegment(
        key, unit, suspended.continuation, suspended.output, user_call
    )
    state.observation.suspensions[suspension_id] = SuspensionInfo(
        suspension_id, suspended.request
    )
    if execution.suspensions is None:
        execution.suspensions = set()
    execution.suspensions.add(suspension_id)
    definition = node.definition
    options = definition.map
    if not (
        (definition.retry is not None and unit.attempt < definition.retry.max_attempts)
        or definition.stream is not None
        or (options is not None and options.aggregate is not None)
    ):
        if options is None:
            execution.inputs = UNSET
        else:
            execution.inputs[unit.index] = UNSET
            if state.recovery is not None:
                state.recovery.map_cell("input", key, unit.index, UNSET)
    if state.recovery is not None:
        state.recovery.wait(
            key,
            unit,
            suspension_id,
            suspended.continuation,
            suspended.request,
            suspended.output,
            user_call,
        )
        state.recovery.commit("segment_suspended")
    state.observation.publish()
    return suspension_id


def _record_suspension(
    trace: NodeTrace,
    unit: Unit,
    suspended: SegmentSuspension,
    suspension_id: str,
    segment_index: int,
    handler: str | None,
    call: CallTrace | None,
    stopped: int | None,
) -> None:
    started = monotonic_ns()
    trace.save_progress(unit.index, segment_index + 1)
    payload = {
        "suspension_id": suspension_id,
        "continuation_name": suspended.continuation,
    }
    data = (
        event_data({"request": suspended.request, "output": suspended.output})
        if trace.full
        else _NO_DATA
    )
    if call is None:
        trace.emit(
            "OperatorCallSuspended",
            {
                **call_identity(unit.index, unit.attempt, segment_index, handler),
                **payload,
            },
            started=started,
        )
    else:
        trace.recorder.charge(started, trace)
        call.end(
            "OperatorCallSuspended", data=data, suspended=payload, stopped_ns=stopped
        )


def _complete_node(
    ir: WorkflowIR,
    state: RuntimeState,
    key: OccurrenceKey,
    node: NodeIR,
    output: Any,
    execution: NodeExecution,
    *,
    restored: tuple | None = None,
) -> None:
    events = state.events
    occurrence = state.occurrences[key]
    recovery = state.recovery
    stage = "aggregate" if restored is None else restored[0]
    if stage != "route":
        trace = events.nodes[key] if events is not None and events.standard else None
        if recovery is not None:
            if not execution.remaining and execution.outputs == []:
                recovery.start_execution(key, execution)
            recovery.finished.pop(key, None)
            recovery.touch("executions", key)
            if node.definition.map is None:
                recovery.mark_frame("finish", key, output, execution=execution)
            elif stage == "aggregate":
                recovery.mark_frame("aggregate", key, execution=execution)

        try:
            if stage == "aggregate" and node.definition.map is not None:
                output = finish_map(
                    node,
                    execution.inputs,
                    execution.outputs,
                    execution.context,
                    trace,
                    partial(recovery.aggregated, key, execution)
                    if recovery is not None
                    else None,
                )
            if (
                stage != "complete"
                and (binding := node.definition.output_binding) is not None
            ):
                if recovery is not None:
                    recovery.mark_frame("finish", key, output, execution=execution)
                _commit_binding(binding, output, state, trace)
        except ExecutionFailure as exc:
            _node_failed(ir, state, key, exc)
            return

        # A completed Node still contributes to its Scope until routing settles.
        occurrence.status = "completed"
        if recovery is not None:
            recovery.touch("occurrences", key)
            recovery.mark_frame(
                "route", key, output, 0, (), (), None, execution=execution
            )
        if events is not None:
            events.end_node(
                key, "NodeCompleted", data=output if events.full else _NO_DATA
            )
        if (
            state.user_events is not None
            and node.user_events is not None
            and (mapper := node.user_events.node_output) is not None
        ):
            state.user_events.map(mapper, "node_output", key, output)
    if state.observation.errors and ir.failure_policy != "continue_running_branch":
        state.settle_completed_route(occurrence, output, None)
        if recovery is not None:
            _record_node_settlement(state, key)
        return
    if events is None or not ir.outgoing(node.id):
        _settle_outgoing(ir, state, key, occurrence, output)
        if recovery is not None:
            _record_node_settlement(state, key)
    else:
        routing = RoutingTrace(events, key)
        try:
            _settle_outgoing(ir, state, key, occurrence, output, routing)
        except BaseException:
            # An interrupted route ends the drive before it can admit responses.
            state.invalidate_suspensions()
            if recovery is not None:
                recovery.clear_frame()
            raise
        else:
            if recovery is not None:
                _record_node_settlement(state, key)
        finally:
            routing.finish()


def _record_node_settlement(state: RuntimeState, key: OccurrenceKey) -> None:
    if (recovery := state.recovery) is not None:
        if recovery.frame_execution is not None:
            recovery.end_execution(key, recovery.frame_execution)
        recovery.finished.pop(key, None)
        recovery.clear_frame()
        recovery.scheduler()
        recovery.commit("node_settled")


def _node_failed(
    workflow: WorkflowIR,
    state: RuntimeState,
    key: OccurrenceKey,
    error: ExecutionFailure,
) -> None:
    occurrence = state.occurrences[key]
    state.consume_inputs(occurrence)
    occurrence.status = "failed"
    info = _failure_info(error, key)
    fail_fast = workflow.failure_policy == "fail_fast"
    if fail_fast:
        _fail_route(workflow, state, occurrence, info)
        if state.recovery is not None:
            _record_node_settlement(state, key)
    elif state.recovery is not None:
        state.recovery.mark_frame(
            "failure", key, asdict(info), execution=state.recovery.frame_execution
        )
    if state.events is not None:
        state.events.end_node(key, "NodeFailed", {"error": event_error(info)})
    if not fail_fast:
        _fail_route(workflow, state, occurrence, info)
        if state.recovery is not None:
            _record_node_settlement(state, key)
    if state.user_events is not None:
        mappers = workflow.node(key[0]).user_events
        if mappers is not None and (mapper := mappers.error) is not None:
            state.user_events.map(mapper, "error", key, event_error(info))


def _fail_route(
    workflow: WorkflowIR,
    state: RuntimeState,
    occurrence: Occurrence,
    error: ErrorInfo,
) -> None:
    errors = state.observation.errors
    first_failure = not errors
    errors.append(error)
    if workflow.failure_policy == "continue_running_branch":
        scheduler = loop if state.uses_loops else dag
        delta = scheduler.fail(workflow, state, occurrence.id)
        state.settle_failed_route(occurrence, delta)
    else:
        state.settle_failed_route(occurrence, None)
        if first_failure:
            if workflow.failure_policy == "fail_fast":
                state.invalidate_suspensions()
            state.stop_scheduling()
    state.observation.publish()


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
    workflow: WorkflowIR,
    node: NodeIR,
    occurrence: Occurrence,
    state: RuntimeState,
    trace: NodeTrace | None = None,
) -> tuple[Any, Mapping[str, Any]]:
    context = state.context
    definition = node.definition
    needs_snapshot = definition.stream is not None or (
        definition.map is not None and definition.map.aggregate is not None
    )
    execution_context = context if needs_snapshot else EMPTY_CONTEXT
    if node.contract.input is None:
        prepared = UNSET
    elif len(occurrence.activations) == 1 and workflow.shares_validated_input(
        occurrence.activations[0].edge_id
    ):
        snapshot = state.outputs[occurrence.activations[0].source_occurrence_id]
        # A Map owns its input slots and releases them as each unit finishes.
        prepared = snapshot if node.definition.map is None else list(snapshot)
    else:
        prepared = prepare_input(
            node,
            context,
            state.incoming(occurrence),
            state.input if occurrence.node_id == state.entry else UNSET,
            trace,
            partial(state.recovery.prepared, occurrence.id, execution_context)
            if state.recovery is not None
            else None,
        )
    state.consume_inputs(occurrence)
    return prepared, execution_context


def _commit_binding(
    binding: OutputBinding,
    output: Any,
    state: RuntimeState,
    trace: NodeTrace | None = None,
) -> None:
    edit = edit_context(state.context)
    started = monotonic_ns() if trace is not None else None
    try:
        result = call_hook(binding, OutputBindingContext(edit, output))
        if result is not None:
            raise ContractError("OutputBinding must return None.")
        state.context = commit_context(edit)
    except Exception as exc:
        failure = ExecutionFailure("output_binding", exc)
        if state.recovery is not None:
            recovery = state.recovery
            key = _key(recovery.frame[1])
            recovery.mark_frame(
                "finish_failed",
                key,
                asdict(failure.info(key)),
                execution=recovery.frame_execution,
            )
        if trace is not None:
            trace.hook(
                "OutputBound", monotonic_ns() - started, error=failure.info(trace.key)
            )
        raise failure from exc
    if state.recovery is not None:
        recovery = state.recovery
        recovery.context(context_changes(edit, state.context))
        recovery.mark_frame(
            "complete",
            _key(recovery.frame[1]),
            output,
            execution=recovery.frame_execution,
        )
    if trace is not None:
        stopped = monotonic_ns()
        data = context_changes(edit, state.context) if trace.full else _NO_DATA
        trace.hook("OutputBound", stopped - started, data=data, started=stopped)


def _settle_outgoing(
    workflow: WorkflowIR,
    state: RuntimeState,
    key: OccurrenceKey,
    occurrence: Occurrence,
    output: Any,
    routing: RoutingTrace | None = None,
) -> None:
    recovery = state.recovery
    cursor, selected, failed, pending = 0, set(), None, None
    edges = workflow.outgoing(occurrence.node_id)
    if recovery is not None:
        _, cursor, selected_ids, failed_ids, pending = recovery.frame[2]
        selected = set(selected_ids)
        failed = set(failed_ids) if failed_ids else None
        if routing is not None:
            routing.evaluations.update(
                (edge.id, edge.id in selected)
                for edge in edges[:cursor]
                if failed is None or edge.id not in failed
            )
        if pending is not None:
            error = _load_error(pending)
            if workflow.failure_policy == "continue_running_node":
                _fail_route(workflow, state, occurrence, error)
                return
            state.observation.errors.append(error)
            recovery.route(key, output, cursor, selected, failed)
    ctx = None
    timed = routing is not None and routing.recorder.standard
    node_id = occurrence.node_id
    for index, edge in enumerate(edges[cursor:], cursor + 1):
        if edge.condition is None:
            selected.add(edge.id)
            if routing is not None:
                routing.evaluations[edge.id] = True
            if recovery is not None:
                recovery.route(key, output, index, selected, failed)
            continue
        if ctx is None:
            ctx = ConditionContext(state.context, node_id, output)
        started = monotonic_ns() if timed else None
        try:
            decision = call_hook(edge.condition, ctx)
            if type(decision) is not bool:
                raise ContractError("Condition must return bool.")
        except Exception as exc:  # noqa: BLE001 - Condition is user code.
            timing = (
                routing.condition(edge.id, started) if routing is not None else None
            )
            error = _failure_info(
                ExecutionFailure("condition", exc, edge_id=edge.id), key
            )
            policy = workflow.failure_policy
            if policy == "fail_fast":
                _fail_route(workflow, state, occurrence, error)
            else:
                if failed is None:
                    failed = set()
                failed.add(edge.id)
                if recovery is not None:
                    recovery.route(key, output, index, selected, failed, asdict(error))
            if routing is not None:
                routing.edge_failed(edge.id, error, timing)
            if policy == "fail_fast":
                return
            if policy == "continue_running_node":
                _fail_route(workflow, state, occurrence, error)
                return
            state.observation.errors.append(error)
            if recovery is not None:
                recovery.route(key, output, index, selected, failed)
        else:
            if routing is not None:
                routing.condition(edge.id, started)
                routing.evaluations[edge.id] = decision
            if decision:
                selected.add(edge.id)
            if recovery is not None:
                recovery.route(key, output, index, selected, failed)
    scheduler = loop if state.uses_loops else dag
    if failed is None:
        delta = scheduler.complete(workflow, state, key, selected)
    else:
        delta = scheduler.complete(workflow, state, key, selected, failed)
    if routing is not None:
        routing.prepare(delta, state.failed_scopes)
    state.settle_completed_route(occurrence, output, delta)
    if routing is not None:
        routing.committed = True
    if failed is not None:
        state.observation.publish()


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
        return exc.info(key)
    return ErrorInfo(
        type(exc).__name__,
        str(exc),
        node_id,
        phase,
        code=getattr(exc, "code", None),
        scope=location,
    )
