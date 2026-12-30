# AGENTS.md (`autoagent-agent`)

This file supplements the repository root `AGENTS.md` for work inside `packages/autoagent-agent/`.

## 1. Package Scope & Boundaries

- `autoagent-agent` provides reusable Agent infrastructure built alongside `autoagent-core`.
- Its only workspace dependency is `autoagent-core`. Heavy third-party provider or protocol SDKs must remain optional (`[project.optional-dependencies]`) and be imported lazily when used.
- Current planned scope covers five functional areas:
  1. Unified LLM & multimodal data contracts (`models`)
  2. Provider adapters (`providers`)
  3. Tool definitions, execution boundaries, and permission policies (`tools`)
  4. `autoagent-core` integration and Agent orchestration (exact scope TBD as `autoagent-core` stabilizes)
  5. Long-conversation history and context engineering (exact scope TBD)
- **Out of scope (owned by host applications or platforms, never this package)**:
  - Session lifecycle management, listing, renaming, pagination, and forking
  - Database or storage schemas and persistence implementations
  - Host-managed FIFO message queues and turn scheduling
  - HTTP/WebSocket/SSE server routes and UI-specific formatting endpoints
  - Multi-tenant governance, credential vaults, and platform-specific workspace/resource administration
  - V2-style host-coupled runtime inheritance layers

## 2. Module Organization & Dependency Discipline

- Keep distinct functional areas cleanly separated into dedicated subpackages and files. Do not mix unrelated responsibilities (for example, data models, provider transport adapters, tool policy logic, and workflow orchestration) into the same file.
- Maintain clear, sensible dependency direction according to business responsibility:
  - Lower-level contracts (such as `models`) should stay self-contained and avoid depending on `providers`, `tools`, or orchestration modules.
  - `providers` and `tools` should stay focused on their own domains and avoid accidental cross-entanglement.
  - Higher-level integration, orchestration, and context engineering modules compose lower-level modules cleanly without leaking host/application assumptions downward.
- **No rigid mechanical layer-blocking rules**: Do not introduce artificial L1/L2/L3 hard-coded import bans or AST enforcement tests. Clean boundaries are maintained through thoughtful file/module organization and code review. If a genuine special case requires a non-obvious dependency between modules, keep it minimal, isolated, and explicitly documented.
- Keep `src/autoagent/agent/__init__.py` minimal. Do not star-import heavy submodules or trigger optional SDK imports at package import time.

## 3. Parallel Development with `autoagent-core`

- Phase 1 (`models`), Phase 2 (`providers`), and Phase 3 (`tools`) are developed in parallel with `autoagent-core` and must remain independent of unfinished `autoagent-core` features.
- Do not invent private workflow schedulers, persistence engines, or recovery protocols inside `autoagent-agent` that duplicate or conflict with `autoagent-core`.
- Do not silently copy V2 `autoagent/agent` internals that depend on removed V2 `core` or `host` concepts (such as `SessionContext`, `ContextPatch`, V2 `Host` extensions, or V2 `System Command` primitives).
