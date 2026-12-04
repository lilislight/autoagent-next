# Resumable execution verification

Implementation starts from `d50d3b0` on `core`. Performance comparisons use the accepted Phase 2 implementation at `18567ff`.

## Execution and public API

- Operators declare named continuations with their own output and response parameter contracts. Returning `Suspension` ends the current segment after Core validates its JSON request and continuation input. Runtime API access is restricted to the active segment's task. A continuation can suspend again within the same Attempt.
- `RuntimeState` owns logical execution progress. The driver admits segments from one ready path. A bounded Map slot can execute successive segments and exits at a safe boundary. The old whole-node executor, Map worker coordinator and coroutine-owned retry loop were removed. Map aggregation and DAG and Loop publication still occur in the driver.
- `resume()` validates the whole response batch before changing logical state. Running controls wait on the active drive's shared boundary. Pause stops new segment admission, and cancellation clears abandoned work before awaiting cooperative cleanup. `LoopControlError` remains invocation-level. The quiescence check distinguishes dependencies that suspended work can still resolve from independently missing dependency and loop boundary decisions.
- `invocation.result` supersedes status-only observation. Control results use `result.state.status` and retain their boundary's requests, committed exits and errors. Observations share owned snapshots and materialize output and request values on access. The terminal Invocation releases execution state and keeps its final result.
- Backoff retains elapsed-time deadlines within the owning event loop. Attempt Timeout charges active execution and suspension validation. A timed-out continuation can retry from entry with the original input and a fresh budget. A terminal streaming continuation receives the original Unit input and Context snapshot.

The old control shape and whole-node pause tests were replaced. New coverage includes atomic and competing Resume calls, legal suspension after a Node failure, ready responses surviving Pause, nested loop iterations and genuine stalls, late Map returns, defects during cooperative cleanup, and retention of typed outputs. The Core Python source grew from 4,424 to 5,121 lines across 22 to 25 files.

## Verification

Full workspace pytest and isolated Core pytest each passed **329 tests** with runtime warnings and unraisable exceptions promoted to errors. Ruff lint and formatting passed. The Core wheel and source distribution built successfully. The queue example produced `8`. The existing Core, data processing, scheduler and invocation control benchmarks were exercised.

## Measurements

The full [Core benchmark](benchmarks/run_phase11.py) ran three timed samples per case on Python 3.12.16 and Pydantic 2.14.4. The median relative change across its 30 cases was **+13.28%**.

| Workload | Phase 2 median | Resumable median |
| --- | ---: | ---: |
| Synchronous chain, 10,000 nodes | 294.67 ms | 347.29 ms |
| Async chain, 10,000 nodes | 315.77 ms | 370.91 ms |
| Wide Join, 10,000 branches | 238.52 ms | 260.76 ms |
| Fixed loop, 100,000 iterations | 8,398.01 ms | 8,999.96 ms |
| Synchronous Map, 100,000 units | 277.72 ms | 365.58 ms |
| Yielding Map, 100,000 units | 416.90 ms | 500.68 ms |

The per-segment Task prototype took 709.69 ms for the synchronous Map. Reusing the bounded slots brought this to 365.58 ms on the same workload. The remaining short-operator overhead includes segment bookkeeping and scoped Runtime API access. Single-node and Map execution use the same segment runner.

The [control benchmark](benchmarks/run_invocation_control.py) measured 166.41 ms median across seven samples to suspend 10,000 Map units, suspend half of them again, pause and restart the drive, and resume all outstanding units to completion. It recorded 6,162,917 B peak and 656 B retained traced allocations after releasing the invocation. A 32-invocation control stress run took 17.51 ms median. A separate four-run recheck of 10,000 independent branch failures recorded 2,216–3,781 B live after release and only the benchmark task remaining on the loop.

A partially completed Map retained two 100 MB payloads at its paused boundary, one completed output and one pending input. Traced allocations were 200,013,658 B paused and 11,576 B after cancellation while the Invocation and results remained reachable. In a separate partial-exit scenario, the terminal Invocation intentionally retained its committed 100 MB output and confirmed error. Traced allocations dropped from 100,007,425 B to 6,252 B after releasing the Invocation. These are Python allocation measurements for the specified scenarios.

Deferred work includes storage, checkpointing, cross-loop migration and inter-invocation interactions. Timing depends on the event loop and workload. Long synchronous handlers can delay control admission.
