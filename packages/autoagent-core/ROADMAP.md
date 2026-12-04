# AutoAgent Core Roadmap

## Purpose and maintenance

This document is the canonical long-term development roadmap for AutoAgent Core on the `core` branch. Read it before starting a new Core design discussion or implementation phase. Phase numbers describe development milestones only; they are not production concepts, API names, or functional test categories.

Update this document when a design decision or milestone is explicitly agreed upon, not for every discussion or speculative implementation idea. Keep completed milestones and their original purpose visible. Detailed designs may be recorded separately when needed. README describes currently available behavior, while this roadmap describes intended development.

## Core boundary

Core is an independent, AI-agnostic, controllable, observable and recoverable workflow execution kernel. It defines workflow execution semantics and owns the execution state of an individual invocation. It must not depend on Agent, Host, Server, storage backends, or distributed infrastructure.

Core should enable local and remote execution with the same semantics, without knowing which worker, transport, database or deployment environment is used. Prefer independent invocation execution and cross-worker workflow calls before distributed node scheduling.

Keep the implementation simple: one consistent execution path, synchronous hooks, direct synchronous operator calls and awaited asynchronous operator calls. Avoid unnecessary copies, repeated validation, speculative abstractions and costs for features that do not yet exist. Business values must have safe and correct serialization and deserialization semantics; normal execution need not encode or decode records unnecessarily. Release references when no actual consumer needs them.

## Milestones

| Phase | Name | Status |
| --- | --- | --- |
| 1 | Basic execution kernel | Complete |
| 2 | Invocation Control | Complete (accepted baseline `18567ff`) |
| 3 | System Command & Interaction | Design in progress |
| 4 | Event & State Recovery | Planned |
| 5 | Execution Extensibility | Planned |

### Phase 1 — Basic execution kernel

**Goal:** Define, compile and correctly execute one workflow invocation in memory.

- Workflow, Node, Edge, Operator, Compiler and WorkflowIR.
- DAG, Route, Join, reducible nested Loop.
- Map, Stream, Retry, Timeout and synchronous hooks.
- Contract, Values, Context, data isolation, serialization and deserialization.
- Invocation state, scheduling, execution and consumer-based data retention.
- Unified asyncio task dispatch, with no dedicated Inline execution or self-cancellation compatibility mechanism.

Status: substantially complete at baseline `5452688d8c6a39b6d8bb517945c682e3574f2d86`. The implementation report records 85 passing tests. This is not an assertion that all bugs have been eliminated.

The failure policy follow-up adds terminal failed and cancelled node occurrences and defines how invocations settle after a node fails. A failed loop settles its current iteration before propagating failure across its boundary. Context binding and edge evaluation remain separate publication steps.

### Phase 2 — Invocation Control

**Goal:** Make a single invocation independently observable and controllable while it executes.

#### Agreed execution model

- Invocation is the independent public execution entity. Runtime is an internal execution mechanism, not a public multi-invocation manager. An Invocation has a stable identity (caller-supplied or generated) and owns its own execution state.
- The initial public control surface is `run()`, `pause()`, `cancel()` and the lightweight read-only `status` property. Resume is another call to `run()`, not a separate operation.
- The caller drives the invocation. Run returns at a stable boundary; no Core-owned invocation-level background task, global registry, submit API, thread management or worker routing. One owning event loop and one active drive per invocation. External managers can implement submit, result retention and cross-thread/process/remote dispatch.
- Lifecycle states: created, running, pausing, paused, cancelling, completed, failed, cancelled. Waiting is deferred to Phase 3. No settling or failing state. Fail-fast cleanup does not require a public intermediate failure state.
- Pause and cancel wait for their actual outcome. Pause stops new Node admission and lets running Node Occurrences finish their normal execution and publication (including Map, Stream, Retry and aggregation). Pause granularity is the entire Node Occurrence; finer boundaries are deferred.
- Keep resumable execution state across pause boundaries. Release unnecessary live tasks and terminal execution state; the caller owns the returned result. Status remains O(1) and does not materialize a full state snapshot.
- Node Occurrence adds failed and cancelled; waiting is deferred to Phase 3. Preserve the edge-resolution approach and existing data retention mechanisms. No generic internal transition validation framework.
- Use one shared cancellation/cleanup implementation for explicit cancellation and cancellation of the driving asyncio task. Preserve native asyncio cancellation propagation at the task boundary.

#### Failure policy and control

Workflow failure modes are `fail_fast` (default), `continue_running_node`, and `continue_running_branch`. Failure is a final Node failure confirmed by Runtime (not an attempt that can still retry). Do not confuse failed, cancelled and normally skipped work.

Control must not change the semantics of the failure policy or invent a resumable boundary when no legal work remains. If a failure is confirmed while processing an accepted pause:

| Failure mode | Remaining work | Boundary |
| --- | --- | --- |
| fail_fast | Cancel unfinished work according to the policy | failed |
| continue_running_node | Finish already-running nodes; do not dispatch more | failed |
| continue_running_branch | Finish already-running nodes, propagate failed dependencies, retain healthy eligible work without dispatching it | paused only if legal resumable work remains; otherwise failed |

A normal completion with no work left returns completed rather than paused. For continue_running_branch, an eligible continuation, not merely the presence or absence of a completed exit, determines whether pause is meaningful. Join depending on a failed path fails without executing its Operator. An affected Loop Scope finishes healthy work in its current iteration but cannot start another iteration or switch to a sibling Loop via the failed boundary. Propagate failure to enclosing scopes; independent scopes may continue.

Failure policy governs remaining work, not control admission. Do not introduce a distinct failure-handling or cleanup lifecycle phase, or reject controls merely because a Node has failed. A running Invocation remains controllable, including when healthy branches continue after failure. Pause cannot create a resumable boundary if the policy leaves no legal continuation. Cancel may stop unfinished work and must preserve already committed completed and failed Node outcomes. A paused Invocation with retained failure information can be cancelled directly. Resolve competing events in actual execution order according to these principles and the control matrix; verify with behavioral tests rather than a separate failure/control matrix.

#### Strict control admission

Only three admission outcomes: Accept (begin a legal operation), Reject (raise a control error without mutating execution), Override (replace an in-progress control operation). No Merge or No-op behavior. The matrix applies regardless of previously recorded Node failures.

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

Status can always be read. Duplicate controls and controls against terminal invocations raise `InvocationControlError`. Cancel may override an active pause, whose caller receives the actual boundary status.

Evaluate admission and failure confirmation in the owning execution environment's serialized order, rather than network send time. Strict Core admission is independent of remote request delivery. Request deduplication, idempotency keys, retrying lost acknowledgements, ordering/fencing and result storage belong to external management/transport. Do not implement these in Core now.

#### Result and ownership

- Results describe stable boundaries. Terminal results contain committed structural exit outputs in declaration order and all genuine confirmed errors in execution order. Paused results carry only the boundary status and identity, while the invocation retains outputs and errors for terminal delivery.
- The first drive fixes the owning event loop for subsequent drives and controls, including while paused. A created invocation can be cancelled directly.
- Accepted cancellation preserves committed outputs and recorded errors. Cancelling a control waiter leaves its accepted operation active. Native drive cancellation propagates after shared cleanup.
- Core defects close execution, publish the failed lifecycle state and propagate to the driver and accepted controls. A genuine scheduler stall is recorded alongside earlier failures. A normal run with no successful exit and no earlier error reports `WorkflowNoOutput`.

**Acceptance:** Phase 2 is complete at `18567ffd8d5e88ac9a8f6870ee826eb17cef3da7`, which also establishes the accepted Phase 1 + 2 baseline. The final review addressed Map worker failure propagation, early release of abandoned dependencies, discarded Map results during cancellation, and prevention of retry after cancellation. `LoopControlError` is an invocation-level scheduling error outside node failure policy. The [implementation and verification report](REPORT-INVOCATION-CONTROL.md) records 308 passing tests (both full and isolated suites), successful lint/format/build checks, and a +0.34% median change across 30 quick benchmark cases for the final fix relative to `6fc98c0`. These are reported verification results, not a guarantee of defect-free execution. The existing public API, execution semantics and module boundaries are the baseline for Phase 3; future bug fixes remain permitted.

Waiting and durable suspension are deferred to Phases 3 and 4.

### Phase 3 — System Command & Interaction

**Goal:** Allow a workflow to interact with other invocations and external systems through explicit execution semantics.

- WaitExternal and external responses.
- Spawn, AwaitHandle, AwaitWorkflow and CheckStatus.
- Signal endpoints, mailbox, SendSignal and ReceiveSignal.
- Timer and Select (multi-condition waiting).

Design Core's interaction boundary with the external execution environment so local and remote workflow calls can use consistent semantics. Core defines its own invocation's control and waiting behavior; external components resolve, locate and execute other workflows. Final command contracts, ownership relationships and routing interfaces are not yet decided.

Phases 2 and 3 should be designed together where their lifecycle semantics interact, but may be implemented in sequence.

### Phase 4 — Event & State Recovery

**Goal:** Make execution observable and reconstructable at explicit, correct state boundaries.

Design the following together:

- Runtime Event and User Event.
- State Operation / state transitions and their ordering.
- Execution timing, trace and diagnostic information.
- Checkpoint, Replay, Recovery and Fork.
- State Load / Unload and residency semantics.

Define recovery and fork boundaries, ordered state changes, serialization, external side effects, handling of incomplete work, workflow definition compatibility and data retention. Do not assume arbitrary Python tasks or coroutines can be restored. Core provides state and recovery semantics; external modules provide durable storage and history management.

The relationship between Runtime Event and State Operation, the exact checkpoint representation and recovery protocols remain design questions. Consider their implications during Phases 2 and 3 without implementing this entire phase prematurely.

### Phase 5 — Execution Extensibility

**Goal:** Extend workflow execution without turning Core into an application or infrastructure platform.

- Dynamic Operator resolution / binding.
- Static SubWorkflow compilation and expansion.
- Minimal remote execution extension capability, if justified by concrete requirements.

Prioritize invocation-level remote workflow calls over distributing individual nodes of a single invocation. Distributed node scheduling is a later consideration, not a commitment to implement it inside Core.

## Explicitly outside Core

- Workflow registration, discovery, version management and catalog.
- Managing a collection of invocations, workers, deployment and distributed routing.
- Database, event storage, network transport and HTTP/RPC servers.
- LLM, tools, messages, providers and Agent-specific workflows (Agent SDK).
- Sessions, conversations, user management, permissions and Docker infrastructure.
- Product-level interfaces, Harness and trace visualization.

Core may carry stable identities or references needed for execution and restoration without owning registration, version selection or infrastructure. Other SDK boundaries, including Host and Harness, remain open until concrete needs justify them.

## Next discussion

Phase 3 design is now in progress. Start at the Invocation Control boundary: define the distinction between Operator and System Command, waiting and resumption semantics, and interaction with the external execution environment. Then settle inter-invocation calls, signals and timers/select. The listed capabilities are design scope, not approved concrete APIs or implementation contracts. Record new decisions only after agreement.
