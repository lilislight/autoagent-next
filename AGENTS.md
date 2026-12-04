# AGENTS.md

## 1. Project Overview & Layout

`autoagent-next` is a Python `uv workspace` monorepo using a `src` layout and PEP 420 namespace packages (`autoagent.*`).

```text
.
├── pyproject.toml                  # Virtual workspace root, shared dev deps & tool config
├── uv.lock                         # Committed lockfile (managed by uv)
├── packages/
│   └── autoagent-<name>/           # Independent publishable subpackages
│       ├── pyproject.toml          # Subpackage metadata, runtime deps & hatchling config
│       ├── src/autoagent/<name>/   # Package source (__init__.py, py.typed)
│       └── tests/                  # Subpackage unit tests
└── tests/                          # Cross-package integration tests
```

## 2. Environment & Commands

- **Python**: `>=3.12` (pinned in `.python-version`).
- **Environment**: Managed exclusively by `uv` in the root `.venv/`. Always run tools via `uv run`; never invoke bare `pip` or system `python`.

```bash
# Sync all workspace packages and dev tools into .venv
uv sync --all-packages

# Run isolated tests for a single subpackage (verifies no undeclared workspace imports)
uv run --isolated --package <pkg> --with pytest --with pytest-asyncio pytest packages/<pkg>/tests

# Run full test suite
uv run pytest

# Lint & format
uv run ruff check .
uv run ruff format --check .

# Build wheel & sdist for a subpackage
uv build --package <pkg>
```

## 3. Non-Negotiable Rules

- **PEP 420 namespace**: NEVER create `src/autoagent/__init__.py` in any package.
- **Explicit dependencies**: Register new subpackages in root `pyproject.toml` under `[tool.uv.sources]` and declare dependencies explicitly in each subpackage's `pyproject.toml`.
- **Lockfile integrity**: Keep `uv.lock` committed; never edit it manually.

## 4. Coding Conventions

- **English only**: All source code, identifiers, docstrings, comments, and test names MUST be written in English.
- **Cross-platform**: Do not depend on Linux/macOS/Windows-specific behavior. Use `pathlib.Path`, avoid shell-specific commands or hardcoded separators, and specify `encoding="utf-8"` for text file I/O.
- **No defensive programming**: Trust internal type contracts and let bugs fail fast. Do not add speculative `try/except`, redundant `None`/`isinstance` guards, or silent fallbacks. Validate untrusted data only at external boundaries (e.g., I/O, external APIs, Pydantic models).
- **Typing & packaging**: Type-annotate public APIs (every subpackage ships `py.typed`). New subpackages must use `hatchling` with `packages = ["src/autoagent"]`.
- **Testing (`pytest`)**:
  - **Write tests for**: public API contracts, non-trivial logic and edge cases, regression tests for bug fixes, and packaging/namespace invariants.
  - **Skip tests for**: trivial pass-throughs, framework/Pydantic built-in behavior, or mock-heavy tests that assert implementation details rather than behavior.
  - **Isolation**: Unit tests live in `packages/<pkg>/tests/` and must not make real network or LLM calls; cross-package tests live in root `tests/`.

## 5. Design Semantics Preservation

These rules apply across the project, including Core, higher-level SDKs, bug fixes, refactoring, performance work, and code review.

- **Design before implementation**: Implement the agreed functional semantics. Implementation convenience, internal consistency, simplicity, performance, and current usage patterns are not sufficient reasons to change a public contract.
- **Do not silently narrow supported usage**: Uncommon, seemingly pointless, currently unused, or difficult combinations are not inherently invalid. Do not prohibit them, require artificial termination paths or execution patterns, add mandatory declarations, or remove capabilities merely to simplify the implementation. Preserve supported combinations of existing features.
- **Distinguish invalid from unknown**: Static validation may enforce established definition and type contracts; inability to statically prove a dynamic behavior is not proof of invalidity. When the established contract permits dynamic behavior, validate the actual value or operation at the proper runtime boundary. Do not require static proof of termination or future control flow.
- **Behavior-preserving optimization**: Optimize internal representations, allocation, scheduling and data ownership without changing legal calls, accepted inputs, results, error classification, control admission, lifecycle transitions, or other agreed observable behavior. An unused feature should not impose unnecessary cost, but avoiding that cost must not disable a supported capability.
- **Keep validation proportional**: Enforce established correctness, safety, ownership, serialization, and resource invariants. Do not invent stricter invariants, speculative guards, redundant validations, or restrictions to make the current implementation easier to reason about. This rule does not remove existing mandatory checks or authorize undefined behavior.
- **Preserve behavioral tests**: Refactoring may replace tests of obsolete implementation details or explicitly superseded contracts. Keep coverage of still-valid behavior, including unusual but supported cases. Do not remove or weaken tests merely to make a new implementation pass.
- **Explicit approval for semantic changes**: If supporting an agreed behavior appears impractical, ambiguous, excessively expensive, or inconsistent, explain the concrete issue, affected behavior, alternatives and trade-offs to the project owner. Obtain approval before changing the functional contract. Review suggestions are not automatic authorization to introduce new restrictions.
- **Requirements are not a retrofit**: Do not edit requirements to make a divergent implementation appear compliant. Record approved semantic changes explicitly, distinguish them from implementation decisions, and report deviations or unresolved ambiguities honestly.

The goal is the simplest and most efficient implementation of the agreed design, not a simpler design obtained by silently reducing its capabilities.
