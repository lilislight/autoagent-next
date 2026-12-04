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
| 1 | Basic execution kernel | Substantially complete |
| 2 | Invocation Control | Next: design discussion |
| 3 | System Command & Interaction | Planned |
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

- Runtime and invocation relationship, stable invocation identity and control handle.
- Explicit invocation lifecycle and status transitions.
- External status, cancellation, pause and resume.
- Suspend and waiting semantics that do not depend on a permanently live coroutine.

Design questions: distinguish pause, suspension, external waiting and resumption; define safe execution boundaries, cancellation behavior and the minimal public control interface. Do not introduce a global invocation registry.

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

Start Phase 2: Runtime versus Invocation, lifecycle states, external control handle, and the distinction between Pause, Suspend, Wait and Resume. Consider Phase 3 interaction semantics at the same time. Do not treat undecided API names or architectural suggestions in this roadmap as approved implementation contracts.
