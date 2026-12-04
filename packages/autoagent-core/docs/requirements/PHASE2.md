# AutoAgent Core — Phase 2: Invocation Control

## 1. Purpose and scope

Phase 2 makes an individual Workflow Invocation independently executable, observable and controllable. Core remains an AI-agnostic execution kernel, not an execution management platform.

This is the complete functional requirements document for Phase 2. It defines public behavior, execution semantics, result contracts and acceptance requirements, not an internal implementation design. Refactoring existing Core code is permitted where necessary to meet these requirements. Preserve the established Phase 1 execution semantics except for the explicit changes below.

Read [AGENTS.md](AGENTS.md), the [Core Roadmap](packages/autoagent-core/ROADMAP.md), the current Core source and [Failure Policy report](packages/autoagent-core/REPORT-FAILURE-POLICY.md). This document supersedes provisional Phase 2 decisions in the Roadmap and outdated public API descriptions in the README.

### Baseline

Reviewed core branch revision: `3b364979373e8b6e76ab4e685bf1c55bf37d2140` (failure-policy implementation reported at `76df19a`).

Phase 1 already supports compiled WorkflowIR, DAG/Route/Join/Loop scheduling, Map, Stream, Retry, Timeout, synchronous hooks, Context and business-value contracts, occurrence-level failure/cancellation and the three failure policies.

The current public Runtime.run owns invocation state within a single call and exposes no independent control entity. Its result supports only completed/failed, uses different single- and multiple-exit output shapes, retains the first error, and discards exit outputs when failure occurs. Phase 2 changes these behaviors.

The existing repository report records 251 passing tests. Additional local experiments supplied by the project owner report 28 passing failure-policy behavior cases and comparisons of error retention, memory and performance; those external experiments are not committed to the repository.

## 2. Invocation and ownership

- Invocation is the public entity representing exactly one logical execution of a Workflow. Multiple drive segments belong to the same Invocation and retain the same identity.
- An Invocation has a stable ID. The caller may supply it, or Core generates it. Global uniqueness, registration and lookup across execution environments are external responsibilities.
- Accept a Workflow definition or compiled WorkflowIR, invocation input, initial Context and structural entry selection with the existing validation and value-contract semantics. Preserve explicit entry selection for multiple structural entries and distinguish omitted input from explicit None where applicable.
- Creation initializes an Invocation in created state without running Operators or starting background execution. Invalid creation/submission arguments are API errors, not fabricated workflow results.
- Multiple invocations can share a compiled definition while keeping their execution state, Context, inputs, controls, results and errors independent.
- Runtime remains an internal execution concept; Invocation replaces Runtime as the primary public execution and control abstraction. No separate public Runtime manager or compatibility layer is required. Update affected public usages, documentation, examples, tests and benchmarks.
- The caller owns the driving execution environment. Core does not launch an invocation-level background task or manage a collection of invocations.
- Each live Invocation is owned by one execution environment/event loop at a time. Direct cross-thread or cross-loop control is not required. Independent invocations can execute on independent workers. The external caller is responsible for transferring control requests into the owning environment.
- Do not imply that a live Python object, coroutine or running task is portable across processes or machines. Migration/recovery is outside this phase.

## 3. Public control surface

The Phase 2 control surface consists of:

| Member | Behavior | Return |
| --- | --- | --- |
| id | Read stable invocation identity | Invocation ID |
| status | Read current lifecycle state | InvocationStatus |
| run() | Drive the invocation to its next stable execution boundary | InvocationResult |
| pause() | Request a safe pause and wait for its actual outcome | InvocationStatus at the resulting stable boundary |
| cancel() | Request termination and wait for cleanup and the actual outcome | Terminal InvocationResult |

Run, pause and cancel are asynchronous operations. Status is a lightweight read-only synchronous property, available at all lifecycle states. ID and status remain queryable after termination.

No additional public start, submit, resume, join, observe, registry, wait-response or signal API is required for Phase 2. Resume is another call to run() on the same paused Invocation.

Pause and cancel are blocking in the asynchronous sense: an accepted call waits for its actual outcome, not merely acknowledgement. Other invocations and asynchronous caller work remain free to proceed subject to the existing event-loop/operator semantics.

**Return-contract clarification:** cancel returns a terminal InvocationResult even when no run call is active. In particular, cancelling a created or paused Invocation must not lose its final result, committed exit outputs or recorded errors. A status-only cancel contract would leave no consumer for that result at a paused boundary. When an active run is explicitly cancelled, the run caller and cancel caller both receive the same logical terminal outcome; no duplicate execution, cleanup or unnecessary payload copy is required. Pause continues to return the actual boundary status, including when overridden by cancel. This clarification does not add another control operation or result cache.

## 4. Invocation lifecycle

### 4.1 Status

InvocationStatus has the following values:

| Status | Meaning |
| --- | --- |
| created | Initialized, not yet driven |
| running | Execution is being driven |
| pausing | A pause is accepted; new Node admission stops while active work reaches its boundary |
| paused | Safely stopped with legal remaining work; no live drive or active node tasks required |
| cancelling | An accepted cancellation is terminating unfinished work and settling resources |
| completed | Naturally finished successfully |
| failed | Naturally finished unsuccessfully according to execution semantics |
| cancelled | Terminated through cancellation |

Completed, failed and cancelled are terminal. Created and paused are valid non-running states. Do not add waiting, suspended, settling, failing, recovering or unloaded states in this phase. Failure policy does not introduce a separate lifecycle or control-admission phase.

Status reports lifecycle, not progress, business data, full execution state or diagnostic history. Reading it must be O(1), without copying payloads or traversing the workflow.

### 4.2 Run and stable execution boundaries

- Run starts a created Invocation or continues a paused Invocation.
- Exactly one active drive is allowed for each Invocation. Concurrent/repeated invalid drives must be rejected without affecting the accepted drive.
- Run returns only at a stable boundary: paused, completed, failed or cancelled. It does not return merely because a pause or cancel request has been received.
- A paused result ends the current drive segment, not the logical Invocation. A later run continues its existing state and does not start from the entry again, reset Context, repeat completed Nodes or discard failure history.
- Paused and terminal boundaries have no running Node/Map/Stream tasks or unclosed execution resources that require the previous drive to remain alive.
- A normal execution with no legal continuation ends according to the existing completion/failure/quiescence semantics. Do not turn a scheduler stall or a workflow without a required successful exit into a successful completion or a meaningless pause.
- Terminal invocations cannot be driven again. Re-running a Workflow requires a new Invocation. Recovery and fork are later capabilities.

## 5. Pause

- Pause is accepted only while running. Once accepted, stop admitting new Node Occurrences for execution.
- The pause boundary is the entire Node Occurrence, including its retry attempts, Map units and aggregation, stream consumption/reduction and required normal finalization. No partial Node, Map-unit, attempt or stream-chunk pause is required.
- Allow already-running work to finish according to the selected failure policy and normal publication semantics. Preserve completed work, Context writes, scheduler decisions, ready work, necessary dependencies and committed outputs/errors.
- Do not cancel a Node merely to pause it. Failure policy may independently require cancellation.
- Pause must not cause an eligible but not yet admitted Node to execute. Legitimate scheduler decisions and failure propagation may still be resolved while pausing.
- At the stable boundary, return paused only if valid subsequent execution remains possible. If the invocation has naturally completed or failed, return that terminal outcome instead. Whether a particular exit has completed is not sufficient to decide if further work remains.
- Pause duration depends on active Node execution. No bounded latency or forced interruption of synchronous Operators is required.
- A paused invocation may be driven again or cancelled directly, including when it already contains recorded failures and successful exit outputs.

## 6. Cancel

- Cancel is a permanent termination request for this logical Invocation, not a pause or a mechanism for retrying work.
- It is legal for created, running, pausing and paused invocations. It can override an accepted but unfinished pause.
- Stop admission of new Nodes, cancel unfinished work and wait for necessary cleanup. No new normal output or downstream routing may be committed from work abandoned by the accepted cancellation.
- Mark relevant unfinished ready/running occurrences cancelled; preserve previously committed completed, failed and normally skipped outcomes. A task that returned but whose Node result was not committed is not automatically a completed Node.
- Retain already committed exit outputs and recorded real errors, even if another branch previously failed. An accepted cancellation that terminates the invocation produces cancelled, not failed solely because earlier Node failures exist.
- An invocation that has already reached a terminal outcome rejects further cancellation. Resolve races using actual accepted operations and committed execution progress, not request send time.
- A created invocation can be cancelled without invoking its entry. A paused invocation can be cancelled without another drive. Both produce terminal results.
- Cancellation cleanup covers pending/running work, Map units, streams, retries and relevant resource lifetimes. Completion of the cancel operation must not precede required cleanup.
- Cancellation is cooperative. It is not a force-kill operation, cannot safely preempt arbitrary synchronous Python code, and does not promise to reverse external effects or previously published Context changes.
- A genuine final Node failure that has already been confirmed remains a failure. Cancellation-induced errors or exceptions during cleanup must not masquerade as ordinary successful work or silently change a cancelled invocation into a failed one. Internal programming defects must not be hidden as ordinary workflow results.

### 6.1 Driving-task cancellation versus control-waiter cancellation

Explicit Invocation cancellation and cancellation of the active Python driving task share one cancellation/cleanup behavior.

- Explicit cancel() terminates the Invocation through its public control contract. An active run returns the cancelled result normally.
- Native asyncio cancellation of a drive that has started requires the same safe termination and cleanup of unfinished execution, with the resulting lifecycle reflecting the execution outcome. Preserve propagation of CancelledError to the driving task's caller rather than swallowing it as a normal run result. A caller cannot expect a normal InvocationResult from a task that propagates CancelledError.
- If an externally scheduled run task is cancelled before entering Core, the Invocation may remain created; a cancellation that was never delivered to Core cannot change its state.
- Cancelling a caller that is merely waiting for an already accepted pause or cancel operation must not withdraw the request, cancel the invocation drive, or interrupt required cleanup. If the request was never accepted, it need not take effect.
- Do not conflate Node timeout/retry, policy-driven Node cancellation, explicit Invocation cancellation and cancellation of a caller waiting for a control outcome. Preserve the applicable semantics and prevent leaked tasks or resources under repeated native cancellation.

## 7. Strict control admission and competing operations

Only three admission outcomes exist:

- Accept: begin a legal operation.
- Reject: raise a control/API error without mutating execution or changing an accepted operation.
- Override: replace an accepted, unfinished control operation with another legal operation.

There is no Merge or No-op behavior. Invalid duplicate operations, invalid state transitions and operations against terminal invocations must be rejected, not silently treated as success.

| Current status | run | pause | cancel |
| --- | --- | --- | --- |
| created | Accept | Reject | Accept |
| running | Reject | Accept | Accept |
| pausing | Reject | Reject | Override |
| paused | Accept | Reject | Accept |
| cancelling | Reject | Reject | Reject |
| completed | Reject | Reject | Reject |
| failed | Reject | Reject | Reject |
| cancelled | Reject | Reject | Reject |

Status and ID remain readable in every state. Use a distinguishable public control error for illegal operations; a control error is not a Node error, does not become an InvocationResult error, and does not trigger Workflow Failure Policy.

The matrix applies regardless of previously confirmed Node failures. In particular, a running Invocation is still controllable after a branch failure. Do not introduce a failure-specific admission guard, hidden failure phase, control queue or generic state-machine framework.

Cancel is the only override of an accepted pause. The accepted pause returns cancelled if cancellation wins; it is not retroactively rejected. Return outcomes describe the boundary of the accepted operation, not an unrelated later lifecycle transition.

Admission, failure confirmation, result commitment and lifecycle transitions must have consistent ordering within the owning execution environment. The caller must never observe two active drives, contradictory terminal outcomes or an accepted operation that becomes stranded. It is not necessary to prescribe every interleaving in this document: derive and verify concurrency behavior from these rules and the failure-policy requirements.

## 8. Failure Policy and Node execution

Preserve the three existing Workflow failure modes, selected through the compiled definition:

| Failure policy | Required behavior |
| --- | --- |
| fail_fast (default) | On a final Node failure, stop further scheduling and cancel unfinished work. Wait for cleanup. |
| continue_running_node | On a final Node failure, stop admitting new Nodes. Already-running work can finish and publish successful results, including OutputBinding; do not evaluate downstream routes or schedule successors after the failure. |
| continue_running_branch | Propagate failed dependencies, block affected paths and allow independent eligible branches to continue. |

A final Node failure occurs when the runtime confirms a failure that is not going to be retried. Retry attempts that later succeed do not make the Node or invocation failed.

### 8.1 Interaction with Control

Failure Policy governs what work remains legal; it does not determine whether the public Invocation accepts controls. Control may limit or terminate execution, but must not alter the meaning of the selected policy.

If a failure occurs before or during an accepted pause, apply its policy to the remaining work:

- fail_fast cancels unfinished work; no resumable work remains and the invocation naturally fails unless a legal cancellation determines the terminal outcome.
- continue_running_node lets already-running nodes finish as specified, without admitting new ones; no meaningful pause remains once they settle.
- continue_running_branch allows healthy work to settle to the pause boundary, preserves recorded failures and permits pause only when healthy legal work remains. A later run continues such work and retains the prior failure. If it naturally ends with recorded failures, it returns failed.

A running invocation with prior failures can accept a new pause or cancel. A paused invocation with prior failures can accept cancel. Do not treat a recorded failure as a distinct stage that disables controls.

An accepted cancel may stop remaining work even when a previous failure would otherwise permit it to finish. Do not rewrite the states of previously committed failed or completed Nodes. If no further control intervenes, natural failure-policy settlement leads to failed, with all committed exit outputs and recorded genuine errors retained.

### 8.2 Preserve Phase 1 semantics

- Preserve distinct occurrence statuses: ready, running, completed, skipped, failed, cancelled. Pause is invocation-level and does not add per-Node pause states. Waiting is deferred.
- Completed means the Node result has been committed under its execution contract, not just that its Operator returned.
- Dependency-induced failure and normal route rejection are different. A Join with a failed required dependency fails without executing its Operator.
- Continue to allow healthy independent branches after failure under continue_running_branch.
- An affected Loop Scope finishes independent eligible work within its current iteration but cannot start a later iteration or switch to a sibling Loop through its failed boundary. Failure propagates to enclosing scopes; unaffected independent scopes may continue.
- Preserve existing Context publication semantics, including successful OutputBinding writes remaining visible if subsequent Condition evaluation fails. No transaction/rollback feature is requested.
- Preserve the existing Map, Stream, Retry, Timeout, hooks, compiler validation, business-value isolation and reference-retention behavior. Do not add error edges, change the workflow graph model or introduce generic internal transition checks merely for Control.

## 9. InvocationResult

### 9.1 Standard contract

| Field | Contract |
| --- | --- |
| invocation_id | Stable ID of the logical Invocation |
| status | InvocationResultStatus: paused, completed, failed or cancelled |
| outputs | dict[str, Any], keyed by structural exit Node ID |
| errors | tuple[ErrorInfo, ...], containing detached diagnostic values |

InvocationResult describes a stable execution boundary. Its status is not a live reference to Invocation.status and must not change when an invocation is subsequently driven.

Replace the old singular output/error contract. Do not maintain duplicate singular convenience fields in Core. Single-exit convenience access can be supplied externally.

### 9.2 Outputs

Use the same exit-keyed structure for every Workflow, regardless of the number of structural exits or the type of their return values. Preserve structural exit declaration order.

Examples:

| Reached exits | outputs |
| --- | --- |
| Single exit returns 2 | {"exit_a": 2} |
| Single exit returns a dictionary | {"exit_a": {"a": 1}} |
| Single exit returns None | {"exit_a": None} |
| No successfully committed exits | {} |
| Multiple successful exits | {"exit_a": 1, "exit_b": 2} |
| Only exit_b successfully committed | {"exit_b": 2} |

Include every successfully committed structural exit in the final result, including exits committed before another Node failed, and eligible exits committed after failure under continue_running_node or continue_running_branch. This applies to all failure policies and explicit cancellation. A skipped, failed, cancelled or never-committed exit has no output entry. Do not include arbitrary intermediate Node outputs.

An exit Node allowed to complete under continue_running_node still contributes its output even when downstream edge evaluation is disabled. Do not change that policy to obtain the output.

Do not clear already committed exit results on the first failure or during stop-scheduling/cleanup. The current implementation discards such results; this is a known gap to correct.

Each output must respect its existing exit ValueContract and business-value isolation. Do not require automatic JSON serialization in memory; external components can use the existing contract-based conversion for transport. Do not introduce avoidable copies, particularly for large payloads.

### 9.3 Errors

- Retain all genuine confirmed final Node failures, not only the first. Preserve confirmation order; do not impose a global deterministic order on genuinely concurrent tasks beyond actual runtime ordering.
- Preserve useful existing ErrorInfo diagnostics (type, message, node_id, phase, unit_index and code when available). Distinguish failed occurrences, including repeated Node IDs in different Loop scopes, to the extent needed for accurate attribution.
- Include applicable genuine invocation/scheduler execution errors, such as existing no-output or stalled diagnostics, without replacing or concealing recorded original failures.
- Do not add errors for downstream dependency propagation, skipped work, ordinary cancellations, unconfirmed results discarded by cancellation or retry attempts that do not constitute a final Node failure.
- Do not retain raw Exception objects, traceback frames, causes or references to attempt inputs and business payloads. ErrorInfo is detached lightweight diagnostic data.
- No configurable max_errors or error-collection policy is required in this phase. Collect actual final failures only. Preserve the existing Node-level Map failure semantics; do not expand into a new per-unit failure policy.

The local experiments supplied by the project owner measured about 192 bytes per collected ErrorInfo in their synthetic workload; collecting 10,000 real failures added about 40 ms and 1.83 MiB, whereas collecting propagated failures can duplicate thousands of diagnostics from one root cause. These are experimental observations, not production performance guarantees or acceptance thresholds.

### 9.4 Boundary results

| Outcome | outputs | errors |
| --- | --- | --- |
| completed | All successfully committed exits | Empty |
| failed | All successfully committed exits, possibly empty | Genuine confirmed execution errors |
| cancelled | All successfully committed exits, possibly empty | Genuine confirmed errors already recorded |
| paused | Empty dictionary | Empty tuple |

A paused result deliberately does not expose a partial business-data snapshot. Outputs and errors accumulated so far remain in the resumable Invocation and are returned at its terminal boundary. A cancelled paused Invocation must therefore be able to return its full terminal result via cancel().

A failed or cancelled result may contain useful successful outputs. Output presence is not an indicator that the invocation succeeded. A completed result is possible only under the normal successful workflow completion rules.

## 10. State, lifetime and resource requirements

- Retain exactly the execution data needed to continue a paused invocation and report its eventual result, including scheduler/dependency state, Context, required outputs, errors and definition association.
- At a stable pause boundary, do not retain live drive coroutines, running operator tasks or unfinished stream iterators merely to support a later run.
- At terminal boundaries, release execution state and definition/payload references that are no longer needed. An Invocation retained by its caller should not retain its complete execution history or a large cached result indefinitely.
- The returned result is owned by the caller; an external manager may retain or store it. Preserve independent business-value semantics and avoid duplicate retained copies. The active callers of run and cancel must receive the appropriate logical boundary outcome before associated data is discarded.
- Preserve consumer-based intermediate data release. Do not keep completed occurrences, all intermediate outputs or extra runtime history just to implement control.
- Internal defects should remain visible; do not swallow exceptions or add redundant defensive checks contrary to repository conventions.
- Preserve correctness across independent invocations, including where one invocation is paused, failed or cancelled while others continue.

## 11. External execution compatibility

The same Core control behavior must support external synchronous/asynchronous orchestration, background submission and worker-based execution without a Core-specific management platform.

An external caller must be able to create an Invocation, schedule its run in the background, inspect its status, pause, drive it again, cancel and obtain the final result. The external caller may retain the invocation ID and returned result independently.

| Environment | Required Core compatibility |
| --- | --- |
| One process, one event loop | Multiple independently driven invocations and local controls |
| Multiple threads with owning event loops | Independent invocation execution; controls forwarded by external owner |
| Multiple processes | Independent worker-local invocations; external identity, transport and result collection |
| Remote workers | Same local Invocation semantics within the chosen worker; external routing and serialization |

No cross-thread locking of Core objects, shared-process registry, RPC, network protocol, Worker pool or storage is requested. Network retry, duplicate request handling, idempotency, ordering/fencing, worker loss, result availability and persistence belong to the external management layer. A network retry of the same request should be handled by that layer, not by weakening strict Core admission.

Basic remote compatibility here means semantic suitability for external ownership and forwarding, not durable migration or crash recovery.

## 12. Verification and acceptance

Meet the functional requirements above through behavior-oriented tests. Coverage should follow public contracts and meaningful execution races, not assertions about internal implementation structure. Existing valid Phase 1 behavior must remain correct; update expectations where Phase 2 intentionally changes the public API or result contract.

### 12.1 Functional behavior

- Creation, explicit/generated identity, valid inputs and entry selection, isolation, public status and lifecycle transitions.
- Normal run, pause and resume across repeated segments; no repeated committed work, lost Context, missing dependency state or false terminal status.
- Node-granularity pause for ordinary operators, Map, Stream, Retry and aggregation; pause while active work naturally completes or fails; no meaningless pause.
- Cancel from created, running, pausing and paused, including partial failure; proper cleanup and final results without starting another drive.
- Every state/operation in the strict control matrix; repeated and concurrent controls, invalid drives, overrides and terminal rejection. Rejections must leave accepted work unaffected.
- Accepted control waiter cancellation versus native driving-task cancellation, including cancellation before drive starts, repeated cancellation and resource cleanup.
- Failure/control competition for all three policies, including failure before/during pause and cancellation, healthy continuations and no remaining work. Derive race tests from the agreed principles rather than introducing extra lifecycle rules.
- DAG, Route, Join, nested and independent Loop scopes, shared-header loops, Map and Stream failure/cleanup regressions.
- Result shape for single/multiple exits, dictionary and None output, skipped exits, partial success and all failure/cancellation policies. Include committed exits before and after a failure, cancelled paused results, and errors accumulated across multiple drive segments.
- Error collection: several genuine independent failures, retry exhaustion, hook/contract/Map diagnostics, repeated occurrences, no derived error explosion or traceback retention.
- Independent concurrent invocations sharing WorkflowIR. Demonstrate external submit-style orchestration with test-local code; separate loop/thread ownership and worker-like execution can be verified without implementing a production manager or network service.

### 12.2 Performance and resource behavior

Compare against the current Phase 1/failure-policy baseline with the existing benchmark suites and representative workloads. Include serial and wide-parallel DAG, Loop, Map, Stream, normal successful execution, multiple real failures and large downstream failure propagation.

Measure execution time, peak memory, retained memory after settlement and repeated pause/resume/cancel cycles. Exercise multiple invocations, randomized cancellation and realistic concurrency. Include large payloads (100 MB or comparable stress workloads) with retained partial exit outputs. Confirm no unnecessary duplication of payloads or raw exception/traceback retention.

Verify that control support does not impose material unnecessary overhead on ordinary successful execution. Explain measured regressions and their causes; no arbitrary numeric performance target is imposed. Distinguish genuine regressions from measurement noise and synthetic instrumentation. Do not claim absence of all leaks or universal complexity bounds solely from a finite benchmark.

### 12.3 Delivery

- Implement the Phase 2 behavior within Core. Refactoring, including the public Runtime-to-Invocation transition and Result contract changes, is allowed as needed.
- Keep public API typing, package independence and project conventions intact.
- Update Core README, examples, tests and benchmark consumers for intentional API changes. Update Roadmap progress and finalized Phase 2 contracts when implementation is verified.
- Run isolated Core tests, full workspace tests, lint, formatting, package build and relevant benchmark suites according to AGENTS.md.
- Provide a concise implementation/verification report with revision, test outcomes, benchmark comparisons, known limitations and any deviations from this document. Do not treat unexecuted tests as passed.

## 13. Explicitly deferred

- Phase 3: waiting state, WaitExternal/respond, Spawn, AwaitHandle/AwaitWorkflow, CheckStatus, signal endpoints/mailbox, Timer/Select and interaction with other invocations.
- Phase 4: event/state operation protocols, trace history, checkpoints, replay, fork, recovery, load/unload, durable suspension and worker migration.
- Phase 5: dynamic Operator resolution, static SubWorkflow expansion and future execution extensibility.
- External platform features: Submit API, invocation registry, result storage, worker selection, threads/process pools, RPC, remote retry/deduplication, database, monitoring UI and Agent/Harness-specific functionality.
- Fine-grained pause within a Node, transactional rollback of external effects, arbitrary coroutine persistence, distributed node execution, generalized lifecycle/state-machine framework, error aggregation configuration or speculative compatibility abstractions.

The goal is a complete, minimal and reliable single-invocation execution/control contract on top of the established Core, not premature implementation of later phases.
