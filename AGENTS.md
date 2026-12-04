# AGENTS.md

## 1. Scope & Workspace

- `autoagent-next` is a Python 3.12+ `uv workspace` monorepo with a `src` layout and PEP 420 namespace packages (`autoagent.*`).
- Follow this file throughout the repository. Before working on a package, read and follow its own `AGENTS.md`, if present. Package-specific rules supplement the global rules.
- Keep package-specific documents in the package, not the repository root.
- Each package declares its own dependencies in `pyproject.toml`. Register new workspace packages in root `[tool.uv.sources]`; do not rely on undeclared workspace imports.
- Never create `src/autoagent/__init__.py`. Use hatchling with `packages = ["src/autoagent"]`; ship `py.typed`.
- Manage the environment and committed `uv.lock` exclusively with uv. Never edit the lockfile manually or use bare pip or system Python.

## 2. Language & Coding

- Write all `AGENTS.md` and `README.md` files in English. Write other Markdown documents under `docs/` in Chinese; retain English technical terms, identifiers, and code examples as appropriate.
- Write source code, identifiers, comments, docstrings, and test names in English. Annotate public APIs.
- Keep code cross-platform: use `pathlib.Path`, avoid platform-specific assumptions, and specify `encoding="utf-8"` for text I/O.
- Trust internal type contracts and let defects fail fast. Avoid speculative guards, redundant validation, unnecessary try/except, and silent fallbacks. Validate untrusted data at the appropriate external or contract boundary.

## 3. Design Semantics Preservation

- Implement the agreed design. Implementation convenience, logical closure, simplicity, performance, and current usage patterns do not justify changing public contracts.
- Do not forbid uncommon, apparently pointless, unused, or difficult but otherwise supported usage. Do not impose artificial termination paths, execution patterns, mandatory declarations, or additional restrictions merely to simplify implementation.
- Distinguish unknown from invalid: inability to prove behavior statically is not proof of invalidity. Enforce established static contracts and validate dynamic behavior at the proper runtime boundary. Preserve required correctness, ownership, isolation, and serialization checks.
- Refactoring and optimization must preserve observable behavior, including accepted inputs, legal operations, results, error and retry semantics, lifecycle transitions, and data ownership. Reduce unused-feature costs without disabling supported capabilities.
- If an agreed semantic change is necessary, explain the concrete issue, affected usage, alternatives, and trade-offs; obtain the project owner's approval first. Do not rewrite requirements to justify divergent implementation. Review suggestions alone do not authorize semantic changes.
- Preserve still-valid behavioral tests. Replace obsolete expectations only when the underlying contract explicitly changes, or equivalent behavioral coverage is retained.

## 4. Package Documentation

Use the following layout where applicable; do not create unused files or directories merely to match it.

| Path (relative to package root) | Purpose | When and how to maintain |
| --- | --- | --- |
| `AGENTS.md` | Package-specific development rules | Update only when authorized rules change |
| `README.md` | Minimal package introduction | No routine maintenance during current development |
| `docs/DESIGN.md` | Current agreed architecture and functional semantics, organized by function rather than phase | Update affected sections when a design is approved, before implementation; replace superseded semantics |
| `docs/DECISIONS.md` | Significant design decisions, rationale, alternatives and consequences | Append important approved decisions; mark superseded entries instead of deleting history |
| `docs/ROADMAP.md` | Development sequence, phase goals, progress and acceptance | Update when plans or verified milestone status change; link supporting documents rather than duplicating them |
| `docs/requirements/` | Incremental requirements and acceptance criteria for a development phase | Create when work is agreed; revise active requirements only for approved clarifications or changes |
| `docs/reviews/` | Review findings, corrections and follow-up requirements | Create or supplement when reviewing work; explicitly identify superseded recommendations |
| `docs/reports/` | Implementation, test, verification and benchmark analysis reports | Record actual work and evidence after implementation or verification |
| `benchmarks/` | Reproducible workloads and raw measurements | Archive formal evaluations per Section 6 |

**Maintenance principles**: DESIGN is the current approved target, not a copy of the implementation; ROADMAP records delivery/acceptance, not functional contracts; DECISIONS records why, not a second design specification. When a significant design is agreed, update DESIGN, add a decision if warranted, and issue the incremental requirement before implementation. Preserve historical requirements, reviews, reports and benchmark evidence; do not rewrite them just to match a later design. Mark unresolved proposals and actual implementation deviations explicitly. Do not invent missing historical rationale or treat an unapproved review suggestion as a decision.

**Agent permissions**

- Plan and Review Agents may maintain design, decisions, roadmap, requirements, and reviews. Document-editing permission is not authority to change agreed semantics.
- Coding Agents may write or update only `docs/reports/` within `docs/`. Requirements, reviews, design, decisions, and roadmap are read-only, including their phase/status fields. Report proposed changes or discrepancies instead of editing those documents.
- Only Plan and Review Agents may update the roadmap. Final acceptance requires the project owner's approval; implementation or passing tests alone does not constitute acceptance.
- Editing any `AGENTS.md` requires explicit project-owner authorization. Keep README files minimal; do not routinely update them during implementation.
- Reports must distinguish confirmed findings, unverified risks, optional improvements, and proposed changes. Record actual verification results and disclose anything not run.

## 5. Tests & Verification

- Run tools via uv from the repository root. Substitute the actual package name for `<pkg>`.

```bash
uv sync --all-packages
uv run pytest packages/<pkg>/tests
uv run --isolated --package <pkg> --with pytest --with pytest-asyncio pytest packages/<pkg>/tests
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --package <pkg>
```

- Package unit tests belong in `packages/<pkg>/tests/`; cross-package integration tests belong in root `tests/`. Isolated package tests verify dependency independence.
- Test public contracts, non-trivial logic, edge cases, bug regressions, and packaging invariants. Avoid trivial pass-through tests, third-party built-in behavior tests, and implementation-detail-heavy mocks. Unit tests must not make real network, LLM, or external service calls.
- **Verification must be proportional to the change.** Use focused tests and relevant lint/format checks for small fixes. Expand coverage for affected packages and integration boundaries. Do not require a full suite, build, or benchmark for every small code change.
- For major phases or architectural changes, run the relevant comprehensive tests (including isolated package and workspace tests), lint, format checks, builds, and performance validation where applicable or required by the phase. Run benchmarks for meaningful performance-sensitive changes, not as a routine requirement for unrelated edits.

## 6. Benchmarks

- Store benchmark code and raw results together under the owning package's `benchmarks/<benchmark-name>/`. Use a precise name identifying the phase, milestone, or evaluation objective (e.g., `phase3.1-resumable-execution/`).
- Create a new named directory for each major phase or architectural change. Small fixes and optimizations within the same benchmark scope may reuse its directory.
- Preserve previous results; give each recorded run a distinct, meaningful name. Keep the exact workload code/configuration associated with the results identifiable.
- For formal measurements, record the tested revision, environment, workload parameters, baseline, and results. Compare like-for-like configurations; disclose limitations.
- Keep raw data and scripts in `benchmarks/`; put Chinese analysis and conclusions in `docs/reports/`. Do not scatter benchmark artifacts across package or repository roots.
