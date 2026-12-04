# AutoAgent Core — Phase 3.1: Suspend & Resumable Execution

## 1. Purpose and scope

Phase 3.1 extends the accepted Phase 1 + 2 execution kernel with resumable Operator execution. A running Attempt can voluntarily suspend, relinquish all live execution resources and later continue through an explicitly declared continuation. This is a Runtime primitive available to ordinary Operators, not a special Workflow Node, Wait Operator or System Command.

This is the functional requirements document, not an implementation plan. Refactoring existing Core code is permitted and expected where necessary. Preserve existing execution semantics unless explicitly changed here. This document supersedes conflicting Phase 2 requirements for lifecycle, public observation/results, pause granularity and their interactions with execution policies.

Read [AGENTS.md](AGENTS.md), [PHASE2.md](PHASE2.md), [Core Roadmap](packages/autoagent-core/ROADMAP.md), and the current Core source.

Baseline: core branch `c68593dd4f417a8d4809659f4200af120fbc0f6a`, with accepted Phase 2 implementation at `18567ffd8d5e88ac9a8f6870ee826eb17cef3da7`. Phase 2's verification report records 308 passing tests. This document defines new requirements, not implemented or verified features.

Phase 3.1 delivers the entire in-memory suspension, continuation, batch resumption, fine-grained pause and result-observation model. State must be suitable for future unload/load without preserving Python stacks, but actual durable checkpoints, event history, storage and process migration are Phase 4 work.

## 2. Execution model and terminology

- An Invocation is one logical execution of a Workflow with a stable identity. Core owns only that Invocation's execution semantics, not a registry or manager of other invocations.
- An Occurrence is a logical execution of a Node in its execution scope. Its workflow inputs, output, routing and loop semantics are unchanged.
- A Unit is the logical execution subject to Retry, including an individual Map item. A non-Map Node has one Unit.
- An Attempt is one attempt to execute a Unit, starting at the Operator's entry. An Attempt may contain multiple successive execution segments.
- A segment is the execution of the entry handler or one continuation handler until it returns a normal result, returns a suspension, fails or is cancelled. A stream-producing final segment includes stream consumption and reduction.
- Suspension ends a segment but does not end the Attempt, Unit or Occurrence. Resumption continues that same Attempt; it is not a Retry or a new Node occurrence.
- Distinguish logical execution state from live tasks, coroutines, worker slots, timers and other transient resources. A logical unfinished execution can exist without a live Python task.
- These are semantic concepts, not a requirement for separate classes, per-segment history or a new generic state-machine framework.

## 3. Operator and Continuation

An Operator declares one entry handler and zero or more named continuation handlers. The continuations belong to that Operator, not separate graph nodes. Conceptual public declaration:

```python
Operator(
    id="write_file",
    handler=execute,
    continuations={"after_approval": execute_next},
)
```

- Entry retains the existing zero/one business-input parameter contract. A continuation takes exactly two business parameters: the preceding segment's output and the external response, in that order.
- Entry and continuations are ordinary synchronous or asynchronous methods, with the terminal streaming case defined below. They may use Runtime API and may return a suspension or a normal result.
- Every continuation has a stable identity within the Operator definition, so logical suspended state refers to a declared method and can later resolve it without serializing a callable, closure, coroutine or function stack. No arbitrary unregistered continuation is permitted.
- A continuation may suspend again, select another declared continuation or select itself. No implicit progression based on declaration order. Repeated suspensions belong to the same Attempt.
- Existing Operators without continuations remain valid; ordinary execution must not require suspension-aware user code.

## 4. Runtime API and suspension contract

Provide a unified, restricted Runtime API accessible from the current Operator execution context, without injecting additional business parameters into entry or continuation methods. Illustrative usage:

```python
def execute(input):
    runtime = RuntimeAPI.current()
    return runtime.suspend(request=request, output=prepared_output)


def execute_next(output, response):
    return final_result
```

The exact public access spelling may be chosen consistently during implementation.

- Runtime API is bound to the currently executing segment/Attempt and cannot expose mutable RuntimeState. Independent invocations and parallel attempts have isolated execution capabilities.
- Ordinary nested methods may obtain the current API or receive it from their caller, including across normal awaits within the segment's asyncio Task. A separate Task does not inherit the capability. An API retained after its segment ends cannot operate, and each continuation obtains its own active capability.
- Suspend takes a request, the current segment's output, and a declared continuation target. When exactly one continuation is registered, the target may be omitted; with multiple continuations a target is mandatory; with none, suspension is invalid. An unknown target is invalid. Static declarations must be checked at compilation; target choice and actual values from handler execution must be validated at runtime.
- Suspend uses an explicit returned control result, not a control-flow exception or an awaitable retaining the original function stack. Constructing that result alone does not register a suspension. The handler must return it to the Executor; nested helpers must propagate it as a return value. Normal Python cleanup executes normally.
- The request is the externally visible waiting message. The output is the data passed automatically to the next handler, not an Invocation or Node output. The external response is supplied by Resume. No additional business concept called continuation state is required.
- Only once the returned suspension is valid and accepted does Runtime register it and relinquish that segment's execution resources. It does not publish final Operator output, apply OutputBinding, evaluate outgoing conditions or activate successors.
- Each accepted suspension has a unique stable ID identifying that particular occurrence of suspension, including repeated suspensions within an Attempt. A consumed, cancelled or otherwise invalidated ID is never a valid target again. Multiple suspensions within one Map or Invocation are independent.
- No in-Core retained-coroutine alternative, automatic restart of entry to simulate resumption, or implicit reconstruction of local variables.

### Data contracts

Reuse the existing business-value validation, ownership, isolation and serialization rules.

| Data | Contract |
| --- | --- |
| Entry input | Existing Operator input contract |
| Segment output | First parameter of the selected continuation |
| External request | `JsonValue`, following the existing untyped record contract |
| Resume response | Second parameter of the selected continuation |
| Normal terminal output | Operator's declared/inferred final output contract |
| Stream chunks and reduced output | Existing Stream and Node output contracts |

The compiler must validate declared handler signatures and static contract compatibility. Normal return annotations of handlers that can finish must agree with the Operator's final contract; a handler that only suspends need not produce a final business result. A suspension-capable return type can express a control result separately from its business result (for example a union). The control result must not be treated as a serializable business output. Inference and explicit contracts must support the case where entry only suspends and a continuation provides the final output or stream. Do not require static proof of dynamic suspension target selection or branch termination. Validate dynamic outputs and requests at suspension acceptance, and responses before resumption acceptance. Invalid handler-generated control results are execution/contract errors, not valid waiting records; external invalid responses are API errors and do not trigger Workflow Failure Policy.

An explicit final Contract can accept narrower compatible terminal annotations. Without an explicit contract, the compiler infers a common final contract only when terminal business annotations agree. A returned suspension with an invalid target, request or segment output fails at the suspension contract boundary without retry. An unused suspension value has no execution effect.

## 5. Attempt, Unit and Occurrence progress

- A new Attempt is ready, then running on admission of its entry segment. A valid suspension transitions the Attempt to suspended; acceptance of its response transitions it to ready for continuation. Continuation admission transitions it to running. Normal final output, unrecoverable attempt error or cancellation settles the Attempt as completed, failed or cancelled respectively.
- Repeated ready/running/suspended transitions do not change Attempt identity or Retry count. Retry creates a new Attempt, not another continuation of a failed Attempt.
- A suspended or response-ready Attempt is still unfinished. Occurrence and scope accounting must not mistake absence of live tasks for completion. A Map may simultaneously contain pending, running, suspended, retry-delayed and completed units. Its logical progress must be preserved.
- Preserve scheduling, dependency, Join, Route and Loop semantics. A suspended occurrence remains active logical work for its loop scope, and cannot prematurely close an iteration, resolve its outgoing edges or finalize a dependent Join.
- Finalization of an eligible completed Node (aggregation when needed, output validation, binding, conditions and scheduler publication) follows existing semantics. Do not invent new suspension boundaries inside synchronous hooks. A pause does not abandon already completed work awaiting normal finalization.
- Preserve established error classification, including invocation-level LoopControlError and genuine scheduler stalls. A valid unresolved suspension is not a stall or a missing-output error; nor may unrelated invalid scheduling state be silently concealed by calling it suspension.

## 6. State, Status and observation

Use distinct names and responsibilities:

- RuntimeState: internal authoritative logical execution state, including lifecycle status, dependencies, Context, current execution progress, suspension data, committed exit outputs and errors.
- InvocationStatus: lifecycle enumeration shared by internal state and public observations.
- InvocationState: read-only external projection of lifecycle status and current valid unresolved suspension information.
- InvocationResult: complete observable results of the Invocation at an observation or committed boundary, not a history or delta.

Rename existing internal InvocationState to RuntimeState and reconcile lifecycle ownership accordingly. Do not maintain independent competing lifecycle authorities. Conceptual public shape:

```text
InvocationState
    status: InvocationStatus
    suspensions: Mapping[SuspensionID, SuspensionInfo]

InvocationResult
    invocation_id
    state: InvocationState
    outputs
    errors
```

SuspensionInfo exposes its identity and request for external response. It must not expose internal segment output, mutable RuntimeState, or unnecessary internal execution data. The currently available requests are maintained by Runtime as execution changes, not reconstructed by scanning all Nodes on every observation.

The unified read-only public query is `invocation.result`; it is available in every lifecycle status and does not drive execution. The old status-only observation is replaced by this result projection; `invocation.id` remains available. All accepted controls return InvocationResult at their actual boundary.

- Observation represents the current coherent committed state, including already committed outputs and confirmed errors during execution, not just at termination.
- Lifecycle read and access to the maintained suspension mapping must be O(1); keyed suspension access is expected to be average O(1). Obtaining the result observation must not traverse the whole workflow, copy the whole RuntimeState or eagerly rematerialize all large payloads on each read. Enumerating or serializing data naturally costs time proportional to data visited.
- Public observations must not permit modification of internal state. Results returned by control calls describe their own committed boundary and must not change as future execution progresses. Preserve existing business value isolation and typed value semantics. Choose an appropriate read-only/snapshot representation without duplicate large payload ownership or unnecessary copying. A live view, if used for lightweight current observation, must not be mistaken for an immutable boundary result.
- Any public type changes, including the role of the old InvocationResultStatus type, should be reconciled with this model; no compatibility abstraction is required solely to preserve the previous status-only API.

## 7. Invocation lifecycle and admission

InvocationStatus values:

| Status | Meaning |
| --- | --- |
| created | Constructed and validated; no execution yet |
| running | Drive accepted and owns execution, even if no handler is physically running yet |
| pausing | Pause accepted, new execution admission stopped, active segments settling |
| paused | Explicit pause reached a safe boundary with legal work remaining |
| suspended | Natural quiescence with unresolved valid suspensions and no other legal executable or internally scheduled work |
| cancelling | Cancel accepted, unfinished work and resources settling |
| completed | Naturally settled successfully |
| failed | Naturally settled with confirmed failure, or execution closed by a genuine internal defect |
| cancelled | Cancellation settled |

Lifecycle updates occur when the relevant logical transition is accepted/committed, not when a physical worker happens to begin execution. For async APIs, merely constructing a coroutine is not acceptance. Run or Resume starting a drive immediately publishes running after successful admission and validation, before dispatch; Pause publishes pausing; Cancel publishes cancelling. For non-running cancellation or suspension-to-pause transitions a stable boundary may be reached immediately. Terminal/paused/suspended statuses are published only after their actual settlement conditions hold.

Exactly one active drive per Invocation. The caller owns it; Core does not start a detached invocation-level background task. Preserve Phase 2 owning event-loop constraints and independent invocation isolation. Preserve accepted control ordering, no implicit duplicate drive, no hidden failure lifecycle status.

### Public control surface

| Member | Behavior |
| --- | --- |
| Invocation(...) | Construct using existing Workflow/IR, input, initial Context, entry and optional ID |
| id | Stable identity |
| result | Current read-only observable result |
| run() | Start created invocation or continue paused invocation, to next stable boundary |
| pause() | Request safe pause and wait for actual boundary |
| cancel() | Terminate unfinished work and wait for cleanup |
| resume(responses) | Atomically accept a batch of external responses and continue to next stable boundary |

All four control methods are asynchronous and return InvocationResult on normal completion. No new start API, no standalone response API, no ready InvocationStatus. Preserve existing input on construction and argument-free run.

### Strict control matrix

| Current status | run | pause | cancel | resume |
| --- | --- | --- | --- | --- |
| created | Accept | Reject | Accept | Reject |
| running | Reject | Accept | Accept | Accept |
| pausing | Reject | Reject | Override | Reject |
| paused | Accept | Reject | Accept | Accept |
| suspended | Reject | Accept | Accept | Accept |
| cancelling | Reject | Reject | Reject | Reject |
| completed | Reject | Reject | Reject | Reject |
| failed | Reject | Reject | Reject | Reject |
| cancelled | Reject | Reject | Reject | Reject |

Accept indicates lifecycle admission only, not guaranteed operation success. Validate arguments, target identity, ownership and conflicts separately. Invalid controls raise distinguishable API/control errors, without changing RuntimeState or adding business errors. Reject duplicate/invalid operations, not silent no-ops. Cancel is the only override of an accepted unfinished Pause. Previously confirmed Node errors do not themselves change control admission.

## 8. Batch Resume and drive ownership

Conceptual usage:

```python
result = await invocation.resume(
    {
        "suspension_a": response_a,
        "suspension_c": response_c,
    }
)
```

- A non-empty mapping from Suspension ID to response may satisfy any subset of the current valid suspensions. No implicit response for omitted IDs. Explicit None is a valid response only if the target contract permits it; omission is not a response.
- Validate the complete batch against current valid unresolved suspensions, ownership, target identity, duplicates/conflicts and each response contract before accepting any. Commit all accepted responses and readiness transitions together, or reject the whole batch without changing state or admitting execution. Actual acceptance is serialized in the owning execution environment. Competing calls cannot consume one suspension twice.
- Atomicity covers response acceptance, not subsequent business execution. No rollback of accepted responses or external effects when a continuation later fails.
- Consume the resolved requests from the publicly visible unresolved set as part of acceptance; preserve their necessary outputs and responses until scheduled. Resume does not invoke handlers bypassing normal scheduling, concurrency or failure policy.
- In suspended or paused, Resume accepts the batch, clears any explicit pause and starts the single drive. In running, Resume accepts the batch and makes those Attempts available to the existing drive, waking it when needed. It must not start a second drive.
- Resume waits for that drive's next actual stable boundary, even if unrelated legal work continues or other unresolved suspensions remain. A running invocation can accept multiple nonconflicting Resume calls; each distinct batch is a real operation on distinct suspension targets, not a duplicate Run or merged request. Accepted observers of the same drive boundary receive the same logical outcome without redundant execution or unnecessary payload duplication.
- A later Pause or Cancel may affect the boundary reached by the active drive. An accepted Resume must not be stranded by another control or a failure. Cancelling a caller merely waiting for a boundary after its batch was accepted does not withdraw the batch or cancel a different caller's drive. Preserve native cancellation propagation for a caller owning the drive itself.
- Resume may return suspended again, paused, completed, failed or cancelled as dictated by actual execution. With five unresolved suspensions, resuming two may complete those two while leaving the other three pending. Newly registered suspensions may also appear. No guarantee of terminal completion.
- A paused Run clears pause without supplying responses. If all remaining work is suspended, it returns suspended. A naturally suspended Invocation must use a valid Resume, not empty Run or response-only mutation.

## 9. Pause, stable boundaries and cancellation

Upgrade Phase 2 Node-level pause to the segment boundary within the Attempt.

- When Pause is accepted, immediately stop admission of new Nodes, Map Units, Retry Attempts and ready continuation segments. Allow already admitted segments to finish, fail or voluntarily suspend under the applicable failure policy. Do not cancel a segment merely to pause.
- Do not interrupt an arbitrary synchronous function, stream generator or reducer at an arbitrary line/chunk. Normal finalization of completed work and necessary scheduler decisions/failure propagation may settle while pausing, without starting new segments.
- Preserve pending work, already committed outputs/errors, Context and every still-valid suspension. Wait for active execution segments and necessary settlement, not for external responses or future retry deadlines. Pending retry delays do not require a live timer at a paused boundary.
- Explicit pause has priority over natural suspension: when safe and legal remaining work exists, an accepted Pause returns paused, including when all remaining work is suspended. This applies to mixed multi-branch/Map work. A naturally suspended Invocation can be paused directly, preserving its suspensions. If no legal work remains, settle completed/failed normally instead of inventing a pause. Cancel can override unfinished Pause.
- Without explicit pause, continue all legal executable work and internal retry scheduling; when no live segment, legal ready work or pending internal scheduling can advance execution and a valid unresolved suspension remains, settle suspended. Do not prematurely stop other independent work merely because one Attempt suspends.
- At paused and suspended boundaries, no live drive, running Node/Map/Stream tasks, coroutine frames, timers or other execution resources requiring the previous drive may remain. Reconstruct temporary scheduling resources on subsequent driving. A stable boundary is a logical safe stopping point, not durable persistence in this phase.
- Cancel invalidates all unfinished suspensions and discards abandoned pending continuation responses, retry work, and other unfinished work, including when invoked directly from paused or suspended. Wait for required cooperative cleanup and preserve committed results. No normal publication from work abandoned by accepted cancellation.
- Preserve Phase 2 explicit/native cancellation, accepted control-waiter cancellation and internal-defect semantics. Driver cancellation propagates CancelledError after settlement. Defects propagate rather than being disguised as business failures or silent success; close execution and retain only genuinely committed observable results. Do not promise force interruption or reversal of external effects.

## 10. Interaction with execution policies

### Map

Suspension is at Attempt level, including within each Map Unit. An accepted suspension releases its execution concurrency slot; pending units and other branches continue under normal admission. Multiple units can suspend simultaneously, including more suspensions than max_concurrency. Resumed segments reacquire capacity through ordinary scheduling. Preserve unit identity, original ordering, completed results and pending inputs. Only aggregate when all required units have successfully completed. No repeated InputMapping or completed-unit execution just to resume a suspended sibling. Existing Map failure and cancellation semantics remain applicable to unfinished and suspended units.

### Retry

An Attempt may fail in its entry or any continuation. Apply existing retry eligibility, maximum attempts, failure classification and backoff policy. A Retry begins a new Attempt from entry, not the failed continuation. Old suspensions from the failed Attempt are invalid; a resumed Attempt does not increment retry count. Preserve original Unit input as long as retry remains possible. Future dynamic Operator resolution may build on this boundary; selection semantics are not part of this phase.

Backoff measures the real elapsed interval between attempts, not accumulated execution time. Time spent paused or otherwise not driving counts toward that interval. If a delay has expired by the time execution is permitted again, the retry is immediately eligible, subject to ordinary admission and concurrency. If not expired, wait only the remaining interval. Preserve sufficient timing information without retaining live timer resources at safe boundaries. Later durable restoration must not depend on a process-local timer handle or incompatible monotonic clock origin.

### Attempt Timeout

Keep the existing TimeoutPolicy attached to the Attempt. Its budget is the sum of elapsed execution time of all admitted segments of that Attempt. This is elapsed time including ordinary asynchronous I/O waits, not CPU time.

| Interval | Consumes Attempt Timeout |
| --- | --- |
| Waiting for scheduler/Map concurrency before segment admission | No |
| Entry or continuation execution | Yes |
| Ordinary await, stream consumption and reducer execution | Yes |
| Active segment settling during pausing | Yes |
| Between segments awaiting external response | No |
| Response accepted but awaiting continuation admission | No |
| Paused boundary | No |
| Retry Backoff | No |

- Preserve existing Timeout execution scope (including stream reduction, existing validation boundaries and cooperative interruption constraints). An execution budget exhausted before a valid suspension/result can be accepted is a timeout, not a successful suspend/complete. No budget reset on Resume. The next segment receives the remaining budget; a new Retry Attempt receives a fresh full budget. Use elapsed time accounting that can eventually be restored without depending on a prior live task or timer.
- Suspension request and segment-output validation consume the segment budget. Ordinary final output validation keeps its existing position after the execution deadline check.
- pausing does not freeze a still-running segment's timeout; when a segment ends or suspends it no longer consumes time. A paused invocation retains the budget necessary for continuation. Do not keep timing unused policies or retain full timing histories merely to enforce a budget.
- Preserve existing timeout error and Retry semantics. A timeout is not an Invocation cancellation, and synchronous Python cannot be preempted arbitrarily.

Suspension waiting deadlines/default responses are separate from Attempt Timeout. Core does not implement automatic wakeups, business-specific timeout/default-response interpretation, timers for external waiting, or a message queue. An external Host can observe a request, track its deadline even while unloaded, then load as needed and Resume with a contract-valid response. Competing user/timeout responses use ordinary suspension conflict semantics.

### Stream

A suspendable Operator may use ordinary non-streaming entry and intermediate continuation handlers, followed by a final streaming continuation. A streaming handler is a terminal segment: it produces chunks for the existing reducer, not another suspension. No suspend inside a generator/async generator, no partial-stream continuation, no persistence of generator or reducer stack. Preserve ordinary streaming Operators without suspension.

Compilation and execution must accommodate the final stream being a continuation rather than entry, with the same chunk, reducer and final output contracts. Intermediate segment outputs are ordinary business values. For a Node configured with Stream, the successful final segment must satisfy its stream contract. Preserve existing StreamContext input/context semantics: a potential terminal streaming continuation may require original Unit input and the applicable context snapshot for reducer use. Those data remain live consumers until no longer required. Do not substitute segment output for original Unit input implicitly. Stream time belongs to the same Attempt budget.

### Failure Policy

Preserve the three Phase 2 failure modes and their distinction between logical legal work and active tasks.

| Policy | Behavior after confirmed final Node failure |
| --- | --- |
| fail_fast | Stop admission, cancel all unfinished work including suspended/response-ready Attempts, settle failed after cleanup unless accepted cancellation governs the outcome |
| continue_running_node | Stop admission of new Node Occurrences; already started, otherwise legal Nodes (including partially executed/suspended Nodes) may complete their remaining Units, retries and continuations, respecting Pause; preserve successful binding and committed exit outputs; do not route successors after the failure |
| continue_running_branch | Propagate failed dependencies and affected scope restrictions; independent eligible work, including its suspensions and continuations, may continue |

For the two continue policies, a healthy permitted suspension can keep an Invocation nonterminal despite recorded errors. Natural quiescence with such suspensions produces suspended; accepted Pause can produce paused if legal work remains. When all legal work settles, recorded confirmed errors determine failed unless cancellation governs the outcome. Never discard a permitted waiting Node just because its live task has ended. Do not allow illegal work to survive simply because it is suspended. A failure within a Map is still governed by existing whole-Node failure/cleanup semantics, not a new partial-success policy.

Preserve loop failure boundaries, no downstream execution from failed dependencies, existing Context publication ordering, and the distinction between genuine errors, retry intermediates, cancellation and derived failure propagation. Do not introduce a special failure-state control matrix.

## 11. Data residency and ownership

Maintain the minimum logical state needed for correct execution, continuation and future serialization; detailed historical traces are not required.

- RuntimeState owns necessary current execution progress and payload references. Physical execution resources are temporary. Do not require a live coroutine to own the only copy of progress needed at a boundary.
- Preserve enough state for partially executed Nodes/Map Units: necessary mapped inputs, completed unit outputs, unit identity/order, pending retry progress, current Attempt/continuation, remaining timeout budget, unresolved requests and accepted but not consumed responses. Do not repeat successful work or lose committed data at safe boundaries.
- Only retain data with a remaining consumer. Preserve Phase 1 early release of upstream input ownership after prepared input capture. Retain original Unit input when needed for Retry, Aggregation, StreamContext or another real consumer. Without such consumers it may be released at suspension; once a Unit completes its input can be released unless required by another consumer. Do not keep raw input merely to provide historical debugging.
- Segment output is consumed by its continuation; previous suspension output, request and response may be released after consumption/transfer or invalidation. Subsequent suspension retains only its own necessary data, not a chain of prior frames. Local variables, closure captures, task references and raw traceback history must not become persisted continuation state.
- Retain Map outputs until aggregation or final output construction needs them, then release obsolete intermediates. Normal Node output is retained by existing actual downstream/exit consumers, not all past occurrences.
- Invocation outputs (committed structural exits) and confirmed errors are different from intermediate execution data: they are Invocation-level products with an external consumer and survive all nonterminal boundaries and termination. Do not erase or return deltas of them.
- Avoid unnecessary state objects per pending or completed Unit/Attempt, retaining full call histories, repeated payload copies, unnecessary validation/serialization and cost for policies an Operator does not use. Preserve lightweight ordinary execution. The detailed internal state representation and scheduling implementation are left to implementation.

## 12. InvocationResult and terminal ownership

The latest observable result and every stable-boundary result include all committed structural exit outputs and all genuine confirmed errors as of that observation/boundary. This replaces the empty paused result rule from Phase 2.

| Status | Suspensions | Outputs | Errors |
| --- | --- | --- | --- |
| created | Empty | Empty | Empty |
| running / pausing / cancelling | Current valid unresolved requests | Cumulative committed exits | Cumulative confirmed errors |
| paused / suspended | Current valid unresolved requests | Cumulative committed exits | Cumulative confirmed errors |
| completed | Empty | Final committed exits | Empty |
| failed / cancelled | Empty | All committed exits | All confirmed errors |

Preserve declaration-order exit mapping, absent vs explicit None output, and execution-order genuine errors. Do not include intermediate unit/node outputs merely because they finished, tentative errors, retries that have not exhausted, derived dependency failures, or cancellation cleanup artifacts. Preserve all real confirmed errors and previously committed exit outputs across drives. A nonterminal observation with errors is not necessarily a failed Invocation.

An Invocation has an execution lifecycle and a separate object/result lifetime. At terminal settlement:
- Release RuntimeState, unnecessary Workflow/IR and Context references, scheduler, intermediates, suspension data, live execution resources and ownership references.
- Keep the final InvocationResult available through the Invocation object. All controls are rejected, identity and final result remain readable. No new execution after terminal settlement.
- Retain the final products, not the full execution graph. Do not keep a collection of historical Results inside Core. Returned results may survive independently as long as callers retain them. Avoid materializing duplicate final payloads for multiple callers observing the same outcome.
- Core does not own a global Invocation registry, ID lookup service, final-result database or eviction policy. Host may keep the Invocation, store its final result under its ID, or release it. Removing the last references releases their data subject to ordinary Python ownership.
- Preserve committed data in the observable terminal result even when a driver propagates native cancellation or an internal defect rather than returning normally. This does not turn a defect into a business ErrorInfo.

## 13. Acceptance and delivery

Deliver a coherent end-to-end implementation of Phase 3.1, not isolated special-case Wait support.

Verify the public behavior and invariants above against the Phase 2 baseline: ordinary sync/async and streaming execution, single/multiple continuations and repeated suspension, batch response acceptance/rejection, parallel Map/branch and loop behavior, strict control admission, actual settlement, pause/cancel/failure policy interactions, timeout/backoff accounting, data isolation, cumulative observation and terminal ownership. Cover meaningful competing controls and resource cleanup based on the agreed semantic rules rather than adding speculative lifecycle states.

Measure representative normal execution and resumable workloads using existing benchmarks and meaningful large-payload/parallel workloads. Assess throughput, elapsed time, peak and retained memory, repeated suspension/resume/pause and cancellation, including partial Map completion and retained invocation products. Explain regressions and distinguish intended retention of final products from accidental retention. No arbitrary numeric target or claim of universal absence of bugs is imposed.

Keep project conventions, public typing, package independence and existing supported business-value contracts. Update README, examples, affected tests and benchmark callers for deliberate API changes. Run isolated Core tests, full workspace tests, lint, formatting, package build and relevant benchmarks per AGENTS.md. Report actual results, baseline/revision, deviations and limitations. Update Roadmap implementation status only after verification.

## 14. Explicitly deferred

- Further Phase 3 interaction design: inter-invocation calls, Spawn/Await/Handle/CheckStatus and external orchestration contracts. Do not implement old V2 System Commands or inline command framework as a prerequisite.
- Signal endpoints/mailbox, message routing, Timer/Select and suspension expiration orchestration are not part of this Core primitive; external systems can satisfy requests via Resume. Any future Core-level need requires a separate design decision.
- Phase 4: durable state representation, events/state operations, historical trace, timing history, checkpoint, replay, recovery, fork, load/unload and worker migration. Phase 3.1 must leave stable logical state sufficient for continuation without retaining live stacks; no actual storage service or checkpoint format is required.
- Phase 5: dynamic Operator resolver and SubWorkflow expansion.
- Registry, external invocation management, remote transport, workers, database and HTTP/Web/UI, application/agent-specific permissions and business policies.

The goal is one minimal, reliable resumable execution model and a coherent public control/observation contract for a single Invocation.
