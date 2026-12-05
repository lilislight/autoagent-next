# Phase 3.1 热路径微优化实验报告

- **实验分支**：`perf/phase3.1-hotpath`（独立实验分支，暂未合并到 `core`）
- **对照基线**：`core` 分支 `71cba5c76d69d24188261f97394bbce0218f7c82`
- **测试环境**：CPython 3.12.16 / Pydantic 2.14.4 / Linux x86_64
- **原始数据**：
  - 基线 30 项核心矩阵：[hotpath-core-71cba5c.json](../../benchmarks/phase3.1-resumable-execution/hotpath-core-71cba5c.json)
  - 优化后 30 项核心矩阵：[hotpath-core-opt.json](../../benchmarks/phase3.1-resumable-execution/hotpath-core-opt.json)
  - 优化后控制与驻存矩阵：[hotpath-control-opt.json](../../benchmarks/phase3.1-resumable-execution/hotpath-control-opt.json)

## 优化改动（不破坏 DEC-004 / DEC-017）

本次仅修改 2 个核心文件（`+119 / -49` 行），未拆分双 Executor，未削弱 `RuntimeAPI` 隔离或挂起/取消/暂停语义：

1. **减少无超时路径的协程帧嵌套**（`packages/autoagent-core/src/autoagent/core/executor/unit.py`）：`budget is None` 时将 `_invoke` 内联到 `execute_segment` 中，并对常规标量与基础容器返回值跳过 3 次 `inspect.*` 调用。
2. **懒构造 `Unit` 对象**（`packages/autoagent-core/src/autoagent/core/runtime/runtime.py`）：正常推进的新 Unit 直接以局部整数 `index` 执行，仅在真正挂起或进入重试时构造 `Unit` 实例。
3. **节点启动直接准入**（`packages/autoagent-core/src/autoagent/core/runtime/runtime.py`）：`_start_node` 启动后直接提交首段，省去每个新节点在 `state.runnable` 上的无意义插入与弹出。

## 基准对比（同机 `run_phase11.py --repeats 3`）

30 项工作负载全部提速（0 项回退），中位耗时变化 **-8.08%**，均值变化 **-11.22%**（区间 `-26.51%` 至 `-0.40%`）：

| 工作负载 | `71cba5c` (ms) | `perf/phase3.1-hotpath` (ms) | 变化 |
| --- | ---: | ---: | ---: |
| `map_sync/100000` | 346.95 | 261.55 | -24.61% |
| `map_async_immediate/100000` | 353.66 | 264.76 | -25.14% |
| `map_async_suspended/100000` | 508.58 | 408.40 | -19.70% |
| `payload_conversion/typed_dict` | 8.01 | 6.01 | -24.89% |
| `dag_join/1000` | 25.94 | 21.99 | -15.21% |
| `chain_async/10000` | 432.19 | 393.64 | -8.92% |
| `chain_sync/10000` | 401.30 | 367.22 | -8.49% |
| `parallel_invocations/8x1000` | 254.77 | 234.22 | -8.07% |
| `fixed_loop/100000` | 10,877.49 | 10,711.92 | -1.52% |

控制与大载荷驻存（`run_invocation_control.py`）无退化：100 MB 非零 Backoff Map 提交后残留 `12,534 B`（输入/输出弱引用均已释放），10,000 Unit 可恢复 Map 峰值 `6,162,917 B`、终态残留 `656 B`，100 MB 部分完成 Map 取消后残留 `10,552 B`。

## 局限说明

- `fixed_loop` 仅改善 `1.5%–3.2%`，因为其主要耗时在 `scheduler/loop.py` 的边界结算，不在 segment 执行热路径。
- 本次核心矩阵采用 `--repeats 3`（同机顺序对照），如需进入正式里程碑对比建议按既有 `--repeats 5` 复测。

## 验证与复现

对抗性边界用例已整理为正式测试文件 `packages/autoagent-core/tests/test_phase31_adversarial.py`，覆盖显式契约纯挂起、流式续体无注解与非法挂起不重试、同 Map 槽过期 API/伪造 Suspension/`asyncio.to_thread` 隔离、用户 `ContractError` 重试、同步超时异常分类、嵌套与共享 Header 循环挂起、竞争控制取消以及终态 GC 释放。

```bash
uv run pytest -W error::RuntimeWarning packages/autoagent-core/tests
uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest -W error::RuntimeWarning packages/autoagent-core/tests
uv run ruff check .
uv run python packages/autoagent-core/benchmarks/phase3.1-resumable-execution/run_phase11.py --revision perf-hotpath --repeats 3 --output packages/autoagent-core/benchmarks/phase3.1-resumable-execution/hotpath-core-opt.json
uv run python packages/autoagent-core/benchmarks/phase3.1-resumable-execution/run_invocation_control.py --output packages/autoagent-core/benchmarks/phase3.1-resumable-execution/hotpath-control-opt.json
```
