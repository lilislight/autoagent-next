# Core data processing simplification

## Contracts and ownership

- Pydantic selects and restores field-discriminated Union branches, including nested variants. Typed records carry canonical field names, and the caller supplies the `ValueContract` on restore. V2's `LLMContent`, `LLMItem` and `LLMOutputItem` use this discriminator pattern. DTO equivalents can model messages, tool calls and tool results. Direct reuse of the V2 types still requires adapting their tuple fields and custom validators. Ambiguous container unions and callable discriminators are rejected.
- Invocation data and operator outputs cross an ownership boundary. Core validates and captures them as immutable snapshots. Caller- or operator-supplied Pydantic instances are revalidated, including nested models. The validation adapter preserves native list and dictionary containers whose children need no adaptation.
- Direct edges with matching contracts share owned snapshots. Matching list-valued Map edges allocate separate worker slots without validating or freezing each item again. Completed units release those slots as soon as possible. Map retains inputs through aggregation when configured, then releases the buffers before capturing the result.
- Operators get fresh mutable inputs per attempt, including retries and parallel Map units. Hooks read immutable snapshots. Context reuses already-owned JSON subtrees, keeps edits local to a binding and commits them only on success. Condition views are allocated on demand. Final invocation results are detached business values. Encoding and decoding are explicit.
- Each stream attempt calls `initial()` for fresh reducer state. The reducer can mutate or replace its lists, dictionaries, TypedDict values or DTOs directly. Chunk snapshots and the final contract still enforce isolation and validation. Intermediate state passes directly between callbacks, and an explicit contract can validate it at a storage boundary. Regression tests cover Retry state and input isolation, chunk reuse by a producer and release of unretained chunks before the next async read.

## Verification

Full pytest and the isolated Core suite each passed 85 tests. Repository Ruff lint, format and Git whitespace checks passed. The Core wheel and source distribution built successfully. The existing benchmark's quick mode completed its graph, loop, Map, Context, concurrent invocation and retention cases.

## Performance and source size

The same script ran against `9ea658a` and `b4ac68a` on Linux with Python 3.12.16 and Pydantic 2.14.4. It verified each result, warmed up each case once and took the median of three timed invocations. A separate `tracemalloc` run recorded peak Python allocations. [Benchmark script](benchmarks/run_data_processing.py) · [Baseline samples](benchmarks/data-processing/baseline.json) · [Updated samples](benchmarks/data-processing/current.json)

| Workload | Median before | Median after | Peak before | Peak after |
| --- | ---: | ---: | ---: | ---: |
| Growing reducer, 1,000 chunks | 232.095 ms | 1.236 ms | 60.1 KiB | 41.5 KiB |
| Growing reducer, 2,000 chunks | 922.208 ms | 2.384 ms | 113.3 KiB | 79.8 KiB |
| Growing reducer, 4,000 chunks | 3,645.617 ms | 4.718 ms | 224.3 KiB | 158.6 KiB |
| Direct typed Map, 1,000 items | 58.136 ms | 36.667 ms | 2,213.8 KiB | 2,213.3 KiB |
| Direct typed Map, 4,000 items | 242.684 ms | 154.367 ms | 8,875.7 KiB | 8,879.9 KiB |

Doubling the growing reducer workload now takes about twice as long in this fixture. The typed Map spends less time validating and rebuilding its units, with essentially flat peak memory and a 4.1 KiB increase at 4,000 items.

Production Python grew from 3,645 to 3,698 lines across the same 22 modules. The executor shrank by nine lines and dropped the per-chunk state conversion. Most of the added code handles field discriminators and avoids rebuilding containers when validation can use their existing children. Node execution still uses the unified task path.
