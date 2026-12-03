# Core consolidation and stabilization

## Changes

- Fixed two shared-Header cases. A skipped sibling previously waited for a Header decision that belonged to the active sibling, so an external Join could stall. The scheduler now publishes that sibling's skipped inputs once the family exits. A sibling switch also leaves external Join inputs pending while a later iteration can still deliver them. Both regressions verify the Join's actual inputs and result. The quiescence guard still reports genuine unresolved work.
- Removed the Inline executor, its batching and self-cancellation handling. Runtime dispatches nodes through one task path. The executor calls sync operators directly, awaits async operators and uses native iterator loops. Timeout, retry, external cancellation and iterator cleanup remain on that path.
- Defined a JSON business value model with detached records and explicit typed restoration. Context and reducer state hold plain JSON-compatible values. DTOs use a trusted `ValueContract` for encoding and restoration. Untyped records carry no model class identity. Normal execution uses owned snapshots and Python values.
- Preserved consumer-based release, the bounded Map worker pool, per-unit input release, exact-contract sharing, lazy Context edits, cached operator contracts, and the DAG and loop scheduling indices.
- Moved stage-specific tests to functional test files and removed assertions specific to Inline and self-cancellation.

Production Python source grew from 3,564 to 3,645 lines. Runtime and executor code shrank by 121 lines, while typed record validation and loop edge ownership accounted for the net addition.

## Data boundary

Supported values are null, booleans, integers, finite floats, strings, lists and string-keyed dictionaries, plus nested `TypedDict` and Pydantic DTOs under a typed contract. Unions require distinct container shapes. Existing DTO instances are checked against their declared fields before Core captures them, and materialization uses Pydantic's public construction API on captured canonical fields. Extras are limited to unique JSON fields. Round-trip coverage includes aliases, defaults, nested DTOs, frozen Hook views, Context records and a Map of streams.

Tuple, set, binary, date/time, enum, opaque and cyclic values are outside the supported format. DTOs use validated defaults and distinct string aliases. Custom validators and serializers, initialization hooks, private attributes, computed fields, excluded fields and root models are outside the DTO contract. The records preserve field data and supported nominal types through the contract. Mutable reference identity and Pydantic's field-presence metadata are local properties.

## Verification

All 77 tests passed in the workspace and the isolated package environment. Ruff lint and format checks passed, the wheel and source distribution built, and the queue workflow returned 8. Existing and added loop tests cover nested loops, ancestor back edges, dormant siblings, switching away from a sibling and back, and Join input ownership.

Both benchmark suites ran on Python 3.12.16 and Pydantic 2.14.4 on the same Linux x86-64 environment as the preceding comparison. The runtime comparison uses one warmup and three measured runs against the prior measured revision `f3309cc`. The stabilized implementation was measured at `decd810`. [Prior samples](benchmarks/phase11/core-gpt-optimized.json) · [Current comparison samples](benchmarks/stabilization/core.json) · [Lifecycle samples](benchmarks/stabilization/retention.json)

| Workload | Before | After |
| --- | ---: | ---: |
| Compile 10,000 nodes | 76.820 ms | 79.156 ms |
| Execute 10,000 sync nodes | 169.214 ms | 288.053 ms |
| Execute 10,000 async nodes | 321.100 ms | 311.910 ms |
| DAG Join with 10,000 predecessors | 245.714 ms | 234.153 ms |
| Fixed Context loop, 100,000 rounds | 7,014.522 ms | 8,296.469 ms |
| Parallel loop, 256 branches and 24 rounds | 292.756 ms | 295.573 ms |
| Sync Map, 100,000 units | 270.276 ms | 254.181 ms |
| Async suspending Map, 100,000 units | 372.209 ms | 389.470 ms |
| DTO chain, 1,000 nodes | 36.125 ms | 49.917 ms |
| Event-loop scheduling gap p95, eight concurrent invocations | 0.553 ms | 0.149 ms |

The sync-chain cost reflects the removal of Inline dispatch. The 100,000-round run peaked at two live occurrences, one scope and one retained output. The 100,000-unit async Map held at most 32 active operators. A 100 MB upstream output was collected before the downstream operator returned. In the same-workload Map comparison, live allocations while the final unit ran were 14,170 bytes before and 16,381 bytes after. Peak allocation remained near 100 MB because submission prepares Map inputs before dispatch.

Synchronous handlers still run on the event loop, so a blocking call can only be checked once it returns or, for a stream, yields. Reducer state is checked and detached after each update, so copying cost grows with the size of retained reducer state. Workflow state remains process-local.
