# AutoAgent Core — Phase 4.3.2 实现报告（Live Context & Context Patch）

> 本报告记录 Core Simplification 第一阶段 **Phase 4.3.2 — Live Context & Context Patch** 在独立工作分支 `core-phase4.3.2` 上的正式重新实现、代码清理审计、验证结果与 Benchmark 对照。本阶段严格限于 §2 授权范围，未提前实施 Phase 4.3.3–4.3.6，未修改正式设计、决策、路线图及需求文档，也未影响独立进行的 Recovery 原型。

---

## 1. 基线、分支与修改范围

| 项 | 值 |
| --- | --- |
| 仓库 | `lilislight/autoagent-next` |
| 基线分支 / Commit | `core` @ `2c5c3e89be738d14f75ca78f0b6c7ebd048f4e51`（源码树与 Phase 4.3.1 验收基线 `1c573ae44df43a956c94ef61d0cc4348b7de6161` 完全一致，`git diff 1c573ae 2c5c3e8 -- packages/autoagent-core/src/` 为空） |
| 开发分支 | `core-phase4.3.2` |
| 核心源码与测试提交 | `6befee63a7f75e0c54ff1f4f476263bdaa6c5bd0`（`packages/autoagent-core/src` tree: `c240be8e5063839a4cfa79fdbfe4f11dfd6e6926`） |
| 源码变更统计 | 6 files changed, +138 / -238（`src/` 总行数由 7,180 降至 7,080，净减 100 行） |

### 源码改动文件

- [workflow.py](../../src/autoagent/core/workflow.py)：新增不可变 `ContextPatch(set=..., delete=...)`；将 `OutputBindingContext.context` 由 `MutableMapping[str, Any]` 收敛为只读 `InvocationContext`（`Mapping[str, Any]`）；将 `OutputBinding` 类型别名更新为 `Callable[[OutputBindingContext], ContextPatch | None]`。
- [\_\_init\_\_.py](../../src/autoagent/core/__init__.py)：导出 `ContextPatch` 并加入 `__all__`。
- [values.py](../../src/autoagent/core/values.py)：彻底删除 `_MappingEdit`、`_ListEdit`、`_editable`、`_DELETED`、`edit_context`、`commit_context`、`context_changes` 以及 `_freeze()` 中对应的编辑代理分支；重写 `prepare_context()` 返回单 Invocation 独享的顶层 `dict[str, Any]`；新增 `prepare_context_patch(sets, deletes)` 执行提交前的完整原子校验与业务值捕获（暂沿用 `freeze` 捕获边界，待 4.3.3–4.3.5 迁移）。
- [compiler.py](../../src/autoagent/core/compiler/compiler.py)：更新 `OutputBinding` 返回注解检查（`_is_output_binding_return`），接受未注解/`Any`、`None`/`type(None)`、`ContextPatch`、`ContextPatch | None`/`Optional[ContextPatch]` 及对应 `Annotated` 包装，拒绝其余显式返回类型。
- [state.py](../../src/autoagent/core/runtime/state.py)：删除 `NodeExecution.context` 历史快照字段；`RuntimeState` 持有单一可变顶层字典 `_context_data: dict[str, Any]` 与其只读实时视图 `context: MappingProxyType[str, Any]`；新增 `apply_context_patch()`（O(|patch|) 同步原地更新）与 `clear_context()`（终态清理）。
- [runtime.py](../../src/autoagent/core/runtime/runtime.py)：所有 5 类读取 Context 的 Hook（`InputMapping`、`OutputBinding`、`Condition`、`Aggregation`、`StreamContext`）统一读取 `state.context`；删除 `_prepare_node()` 中的 `needs_snapshot` / `execution_context` 快照传递；重写 `_commit_binding()` 按完整 Patch 校验 -> 原子提交 -> `OutputBound` 事件记录执行；在 `InvocationCreated`（`level="full"`）中以 `_OwnedMap(captured_context.copy())` 隔离顶层映射，避免已发布事件受后续原地 Patch 污染。

---

## 2. 公开契约变更与 `ContextPatch` 边界语义（交 Review 确认）

### 2.1 公开 API 形状

```python
@dataclass(frozen=True, slots=True)
class ContextPatch:
    """Top-level context replacements and deletions returned by OutputBinding."""

    set: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_PATCH_SET)
    delete: Iterable[str] = ()
```

- `OutputBindingContext(context: InvocationContext, output: Any)`：`context` 为实时只读 `MappingProxyType`，直接写入会抛出 `TypeError`。
- `OutputBinding = Callable[[OutputBindingContext], ContextPatch | None]`：返回 `None` 或空 `ContextPatch()` 不修改 Context；返回非 `ContextPatch`/`None` 值抛出 `ContractError`（归属 `phase="output_binding"`）。
- `InvocationContext = Mapping[str, Any]` 保持不变。

### 2.2 显式记录的三项 Patch 边界行为（供 Review 确认）

| 边界场景 | 本阶段实现行为 | 理由 |
| --- | --- | --- |
| **同 key 同时出现在 `set` 与 `delete`**（如 `ContextPatch(set={"k": 1}, delete=("k",))`） | 在提交前整体拒绝，抛出 `ContractError("ContextPatch cannot both set and delete key ...")`，`state._context_data` 完全不变 | 声明式 Patch 无执行先后次序，同 key 既写又删存在明确语义冲突，原子拒绝可避免隐式顺序依赖 |
| **删除不存在的 key**（如 `ContextPatch(delete=("missing",))`） | **允许（幂等 no-op）**，不报错；`OutputBound`（`level="full"`）的 `deleted` **仅记录实际存在并被删除的 key** | 符合“避免任意增加限制”；在条件分支或并行路径中清理可选 key 无需先查存在性，同时保持 `OutputBound` 记录实际修改语义 |
| **`delete` 中包含重复 key**（如 `ContextPatch(delete=("a", "a"))`） | **允许并按首次出现顺序去重**；`OutputBound` 的 `deleted` 仅出现一次 `"a"` | 避免任意拒绝推导式/列表生成的重复删除键，同时保持事件与结果整洁确定 |

### 2.3 其他协议校验与原子性保证

- `patch.set` 必须为 `Mapping` 且所有键满足 `type(key) is str`；所有值经现有 `_freeze(value, False, active, memo)` 捕获（保持本阶段 JSON/不可变边界，拒绝 `BaseModel`、非有限浮点、引用环与不支持类型）。
- `patch.delete` 必须为非 `str` / `bytes` / `bytearray` / `Mapping` 的 `Iterable`，且每个元素满足 `type(key) is str`（防止误传 `delete="key"` 拆成单字符删除）。
- **无整表复制事务**：`prepare_context_patch` 仅以 O(|patch|) 空间暂存已校验的新键值与待删键元组，全部通过后才执行 `state.apply_context_patch`；任何校验错误或 Hook 异常均不会造成部分提交。
- **Node/Edge 分离不变**：`OutputBinding` 成功提交后，后续 `Condition` 立即可见新 Context；若 `Condition` 失败，已提交 Patch **不回滚**，Source Node 保持 `completed`。

---

## 3. 代码清理清单与引用审计

### 3.1 已彻底删除的旧符号与路径

| 符号 / 路径 | 原位置 | 删除原因 |
| --- | --- | --- |
| `_MappingEdit` | `values.py` | 旧递归可写 COW 代理，已由 `ContextPatch` 替代 |
| `_ListEdit` | `values.py` | 旧递归列表 COW 代理，已由用户构造新顶层值替代 |
| `_editable` | `values.py` | 仅供 `_MappingEdit` / `_ListEdit` 使用 |
| `_DELETED` | `values.py` | 仅供 `_MappingEdit` 墓碑标记使用 |
| `edit_context` | `values.py` / `runtime.py` | 旧可变编辑入口 |
| `commit_context` | `values.py` / `runtime.py` | 旧整层重建提交入口 |
| `context_changes` | `values.py` / `runtime.py` | 旧 diff 计算逻辑，现由实际应用的 Patch 直接构造 `OutputBound.data` |
| `_freeze()` 中 `if kind is _MappingEdit or kind is _ListEdit:` | `values.py` | 对应代理类型已删除 |
| `NodeExecution.context` 字段与 `abandon()` 中重置 | `runtime/state.py` | per-Node 历史 Context 快照已取消 |
| `_prepare_node()` 中 `needs_snapshot` / `execution_context` | `runtime/runtime.py` | 不再为 Stream/Aggregation 保存旧 Context 快照 |
| `MutableMapping` / `MutableSequence` / `operator.index` 冗余导入 | `values.py`、`workflow.py`、`state.py` | 移除上述代码后不再使用 |

### 3.2 本阶段暂留项（按计划留待后续阶段清理）

| 暂留项 | 位置 | 暂留理由 | 计划清理阶段 |
| --- | --- | --- | --- |
| `_FrozenList`、`_OwnedMap`、`_FrozenModel` 及 `freeze()` | `values.py`、`runtime.py`、`_event_recording.py`、`_user_event_recording.py`、`contract.py` | 4.3.2 仅迁移 Context 与 Patch 模型，控制变量暂不改动业务值 Frozen 表示与捕获边界 | Phase 4.3.3（删除三种包装）/ Phase 4.3.4–4.3.5（移除防御性复制与业务值校验） |
| `EMPTY_CONTEXT` | `values.py`、`runtime/state.py` | 终态 `clear_context()` 释放 `_context_data` 后用于占位只读空映射 | Phase 4.3.3–4.3.6 视原生空 dict 清理复核 |
| `prepare_context` / `prepare_context_patch` 内的 `_freeze(..., False, ...)` 调用 | `values.py` | 4.3.2 需求明确规定“Patch 交付的业务值暂沿用旧捕获边界，4.3.4/5 再调整” | Phase 4.3.3–4.3.5 |

### 3.3 保留的必要框架结构隔离

- `RuntimeState.context` 使用 `MappingProxyType(self._context_data)` 暴露实时只读顶层映射，阻止非法直接修改而不复制字典。
- `InvocationCreated`（`level="full"`）使用 `_OwnedMap(captured_context.copy())` 隔离初始顶层字典，确保后续 live Context 原地 Patch 不改写已发布的创建事件。
- `OutputBound`（`level="full"`）仅记录当次提交的 `{"set": ..., "deleted": ...}`，不暴露可变 `_context_data` 引用。

### 3.4 全仓静态引用检索与调用图复核

执行等价搜索：

```bash
grep -rnE "_MappingEdit|_ListEdit|_editable|_DELETED|edit_context|commit_context|context_changes|needs_snapshot|execution_context|execution\.context|MutableMapping|MutableSequence|OutputBinding must return None" \
  packages/autoagent-core/src packages/autoagent-core/tests packages/autoagent-core/README.md
```

- **搜索结果**：上述被删除符号在 `src/`、`tests/`、`README.md` 中全部 **0 匹配**；唯一 `MutableMapping` 匹配为无关的调度器内部类 `scheduler/overlay.py::PlanningOverlay`。
- **调用图复核**：`Invocation.__init__` -> `prepare_context()` -> `RuntimeState(context=...)` 持有唯一 `_context_data` 与实时只读视图 `state.context`；全部 5 个读取路径（`_prepare_node -> prepare_input`、`_run_slot -> execute_segment -> _reduce`、`_complete_node -> finish_map`、`_commit_binding`、`_settle_outgoing`）统一直接传递 `state.context`；仅 `_commit_binding -> prepare_context_patch -> state.apply_context_patch` 可修改 `_context_data`；终态 `_cleanup -> state.clear_context()` 释放引用。

---

## 4. 测试迁移与验证结果

### 4.1 旧测试迁移清单（不删除任何有效行为保障）

| 测试文件 | 迁移内容与理由 |
| --- | --- |
| [test_compiler.py](../../tests/test_compiler.py) | `test_binding_must_return_none` -> `test_binding_return_annotation_accepts_context_patch_or_none_only`，校验拒绝 `-> int` 并接受 `ContextPatch` / `ContextPatch \| None` / `None` / 未注解 |
| [test_contract.py](../../tests/test_contract.py) | 2 处 `OutputBinding` 迁移为返回 `ContextPatch`（`test_workflow_can_store_and_restore_a_typed_output_through_context`、`test_context_patch_cannot_hide_a_model_in_an_untyped_collection`），仍验证 DTO 序列化存入 Context 与拒绝在 untyped 容器内隐藏 Model |
| [test_events.py](../../tests/test_events.py) | 2 处 `OutputBinding` 迁移为返回 `ContextPatch`；保留 `InvocationCreated` 快照隔离、`OutputBound` 事件形状与失败隔离全部断言 |
| [test_execution.py](../../tests/test_execution.py) | `test_map_settles_its_final_aggregate_before_condition` 迁移 `bind` 为返回 `ContextPatch` |
| [test_suspension.py](../../tests/test_suspension.py) | `test_streaming_continuation_reuses_original_input_and_context` 迁移 `bind` 为返回 `ContextPatch` |
| [test_user_events.py](../../tests/test_user_events.py) | `test_mapper_can_encode_dto_and_node_message_precedes_condition` 迁移 `bind` 为返回 `ContextPatch` |
| [test_workflow.py](../../tests/test_workflow.py) | 5 处 `OutputBinding` 迁移为返回 `ContextPatch`（包括嵌套值重构、并发顺序绑定、Condition 失败与 FailurePolicy 矩阵），完整保留所有调度与失败策略断言 |
| [test_context.py](../../tests/test_context.py) | 删除依赖旧内部函数 `edit_context`/`commit_context` 与 COW 列表编辑代理的旧单测；完整重写为 10 组（含 12 参数化无效 Patch 用例）覆盖 Phase 4.3.2 全部 Live Context & `ContextPatch` 契约的行为测试 |

### 4.2 新增 `test_context.py` 覆盖范围

- 并行 `Stream` 运行中跨其他分支 `OutputBinding` 提交后再次读取可见新值，且此前已读取的嵌套子值不被 Core 改写；
- 并行 `Map` + `Retry` + `Aggregation` 跨 `OutputBinding` 后在后续 Attempt 与 Aggregation 读取到最新 Live Context；
- 初始 Context 对调用方外部修改与多 Invocation 共享 `WorkflowIR` 均完全隔离；
- `set`、`delete`、`None`、空 `ContextPatch()`、删除不存在 key、重复删除去重，以及 `InvocationCreated` / `OutputBound`（`full`）事件稳定性；
- 12 类非法 Patch（非 Patch 返回值、同 key set/delete 冲突、非 str 键、Model/`NaN`/非 Mapping `set`、`str`/`bytes`/`dict`/非 str `delete`）整批原子拒绝，零部分提交；
- 循环引用初始 Context 与循环引用 `ContextPatch.set` 拒绝；
- `Condition` 失败不回滚已提交 Patch；
- `pause` / `suspend` / `resume` 保留 Live Context；
- `cancel` 保留已提交 Patch 并跳过已取消分支的 `OutputBinding`；
- `MappingProxyType` 初始 Context 与直接将 `_OwnedMap` 类型 `ctx.output` 作为 `ContextPatch(set=ctx.output)` 提交。

### 4.3 实际执行的验证命令与结果

| 检查项 | 命令 | 结果 |
| --- | --- | --- |
| Core 全量测试 | `uv run --no-sync pytest packages/autoagent-core/tests -q` | **693 passed**（3.57s） |
| 隔离包测试 | `uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests -q` | **693 passed**（3.65s） |
| Workspace 全量测试 | `uv run --no-sync pytest -q` | **693 passed**（3.61s） |
| Ruff Lint | `uv run --no-sync ruff check .` | **All checks passed** |
| Ruff Format（变更代码与测试） | `uv run --no-sync ruff format --check packages/autoagent-core/src packages/autoagent-core/tests packages/autoagent-core/benchmarks/phase4.3.2-live-context-patch` | **全部已格式化**（未改动 `docs/` 中 4 个历史 Markdown 文件） |
| 包构建 | `uv build --package autoagent-core` | `autoagent_core-0.1.0.tar.gz` 与 `.whl` 构建成功 |

- **未运行项披露**：未在 Windows/macOS 运行（仅 Linux x86_64）；未运行独立 Recovery 原型分支测试。

---

## 5. Benchmark 对照结果（Phase 4.3.2 vs Phase 4.3.1 基线）

### 5.1 测量配置与脚本

- 基准脚本：[run_phase432_bench.py](../../benchmarks/phase4.3.2-live-context-patch/run_phase432_bench.py)
- 原始结果：[baseline-2c5c3e8.json](../../benchmarks/phase4.3.2-live-context-patch/baseline-2c5c3e8.json)（基线 `2c5c3e8`，`uses_context_patch=False`）、[candidate-6befee6.json](../../benchmarks/phase4.3.2-live-context-patch/candidate-6befee6.json)（候选 `6befee6`，`uses_context_patch=True`）
- 运行环境：Python `3.12.16`、`pydantic 2.14.4`、Linux x86_64（4 逻辑 CPU）、同虚拟环境顺序执行、每项 1 次预热 + 5 次正式重复测量；同时记录 Python 堆分配（`tracemalloc` 峰值与释放后驻存）与进程物理内存（`VmRSS` / `ru_maxrss`）。

### 5.2 全量 26 项对照表

| 工作负载 / 事件级别 | 基线 4.3.1 (ms) | 候选 4.3.2 (ms) | 耗时变化 | 候选吞吐量 | `tracemalloc` 峰值 B / C (MiB) | `tracemalloc` 释放后 B / C (KiB) | 进程 RSS (after) B / C (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `scalar_chain_2k/off` | 70.03 | 70.22 | +0.28% | 28,480 nodes/s | 0.12 / 0.12 | 0.7 / 0.7 | 182.2 / 181.0 |
| `scalar_chain_2k/standard` | 119.18 | 118.46 | -0.61% | 16,883 nodes/s | 0.12 / 0.12 | 0.7 / 0.7 | 182.2 / 181.0 |
| `structured_chain_2k/off` | 207.74 | 202.54 | -2.50% | 9,875 nodes/s | 0.23 / 0.23 | 0.7 / 0.7 | 182.6 / 181.7 |
| `structured_chain_2k/standard` | 274.91 | 272.96 | -0.71% | 7,327 nodes/s | 0.24 / 0.24 | 0.7 / 0.7 | 182.6 / 181.7 |
| `structured_chain_2k/full` | 271.98 | 276.79 | +1.77% | 7,226 nodes/s | 0.24 / 0.24 | 0.7 / 0.7 | 182.6 / 181.7 |
| `map_1k/off` | 46.44 | 46.45 | +0.02% | 21,527 units/s | 1.69 / 1.69 | 0.6 / 0.6 | 182.9 / 182.3 |
| `map_10k/off` | 634.20 | 632.51 | -0.27% | 15,810 units/s | 16.43 / 16.43 | 0.6 / 0.6 | 201.9 / 201.4 |
| `map_10k/standard` | 737.50 | 734.16 | -0.45% | 13,621 units/s | 16.43 / 16.43 | 0.6 / 0.6 | 208.9 / 207.5 |
| `map_10k/full` | 741.03 | 761.13 | +2.71% | 13,138 units/s | 16.43 / 16.43 | 0.6 / 0.6 | 211.8 / 210.3 |
| `map_100k/off` | 5,624.28 | 5,599.21 | -0.45% | 17,860 units/s | 164.05 / 164.05 | 0.6 / 0.6 | 356.8 / 355.4 |
| `stream_100k/off` | 617.80 | 618.63 | +0.13% | 161,649 chunks/s | 0.12 / 0.12 | 0.5 / 0.5 | 354.9 / 353.5 |
| `stream_100k/standard` | 620.87 | 629.88 | +1.45% | 158,761 chunks/s | 0.13 / 0.13 | 0.5 / 0.5 | 354.9 / 353.5 |
| `nested_dto_10k/off` | 1,834.41 | 1,875.65 | +2.25% | 5,332 calls/s | 50.31 / 50.31 | 0.6 / 0.6 | 357.8 / 305.5 |
| `nested_dto_10k/standard` | 1,928.16 | 1,950.85 | +1.18% | 5,126 calls/s | 50.32 / 50.32 | 0.6 / 0.6 | 321.9 / 308.5 |
| `large_container/off` | 346.52 | 347.78 | +0.36% | 14,377 records/s | 10.03 / 10.03 | 0.6 / 0.6 | 318.9 / 305.5 |
| `large_container/full` | 346.01 | 348.80 | +0.81% | 14,335 records/s | 10.03 / 10.03 | 0.6 / 0.6 | 318.9 / 305.5 |
| `parallel_shared_32/off` | 21.86 | 21.22 | -2.91% | 1,508 branches/s | 2.03 / 2.03 | 0.6 / 0.6 | 318.9 / 305.5 |
| **`context_small_patch/off`** | 34.15 | **32.27** | **-5.49%** | 15,494 patches/s | 2.07 / 2.07 | 0.6 / 0.6 | 318.9 / 305.5 |
| **`context_small_patch/standard`** | 48.99 | **47.12** | **-3.81%** | 10,610 patches/s | 2.07 / 2.07 | 0.6 / 0.6 | 318.9 / 305.5 |
| **`context_small_patch/full`** | 49.84 | **48.29** | **-3.10%** | 10,353 patches/s | 2.07 / 2.07 | 0.6 / 0.6 | 318.9 / 305.5 |
| **`context_large_list_update/off`** | 38.06 | 39.18 | +2.94% | 5,105 updates/s | 0.09 / **0.08** | 0.6 / 0.6 | 318.9 / 305.5 |
| **`context_large_list_update/full`** | 44.19 | **44.12** | **-0.17%** | 4,533 updates/s | 0.09 / **0.08** | 0.6 / 0.6 | 318.9 / 305.5 |
| **`context_full_value_replace/off`** | 21.45 | **21.21** | **-1.13%** | 9,428 replaces/s | 2.07 / 2.07 | 0.6 / 0.6 | 318.9 / 305.5 |
| **`context_full_value_replace/full`** | 27.81 | 27.93 | +0.42% | 7,161 replaces/s | 2.07 / 2.07 | 0.6 / 0.6 | 318.9 / 305.5 |
| `retry_suspend_respond/off` | 9.67 | 10.47 | +8.34% | 47,744 units/s | 0.43 / 0.43 | 18.7 / 18.7 | 319.1 / 305.6 |
| `retry_suspend_respond/standard` | 24.42 | 24.91 | +2.00% | 20,071 units/s | 0.50 / 0.50 | 18.7 / 18.7 | 319.1 / 305.6 |

### 5.3 性能与内存分析（已确认发现）

1. **整体中性无退化**：26 项工作负载相对基线的逐项耗时变化中位数为 **+0.08%**，与“本阶段保持业务数据 Frozen/校验边界不变、仅替换 Context 与 Patch 机制”的控制变量预期完全一致。
2. **大 Context 小 Patch 场景稳定受益**：`context_small_patch` 在 Off / Standard / Full 三种模式下耗时分别下降 **-5.49% / -3.81% / -3.10%**，因为省去了每次 Binding 构造 `_MappingEdit` 并复制 500+ 键顶层 Context 字典的开销，改为 O(|patch|) 原地更新。
3. **大 list 更新场景未出现明显退化**：`context_large_list_update`（1,000 元素 list 连续追加 200 次）在 Off 下 +2.94%、Full 下 -0.17%，`tracemalloc` 峰值由 0.09 MiB 略降至 0.08 MiB——原因在于旧 `_ListEdit` 提交时仍需重建完整列表并冻结为新 `_FrozenList`，因此显式顶层替换 `[..., x]` 的当前额外开销极小（后续 4.3.3/4.3.4 去除 `_FrozenList` 冻结后预计将大幅下降）。
4. **`retry_suspend_respond/off` 波动说明**：该用例总耗时仅 ~10 ms（500 次异步挂起/重试），绝对差值 0.8 ms 处于短时事件循环调度噪声范围内（`standard` 模式 +2.00%，绝对差 0.49 ms）；该用例仅执行 1 次 `OutputBinding`。
5. **内存与驻存**：`tracemalloc` 峰值与释放后驻存与基线基本完全持平（`retry_suspend_respond` 的 18.7 KiB 来自测试外层 `attempts` 字典与 asyncio 缓存，基线与候选完全一致）；候选进程结束 RSS（305.6 MiB）略低于基线（319.1 MiB）。

---

## 6. 未解决事项与待 Review 确认项

1. **待 Review 确认 `ContextPatch` 的三项边界策略**（见 §2.2）：同 key `set`/`delete` 冲突拒绝（`ContractError`）、删除不存在 key 幂等忽略且不写入 `OutputBound.deleted`、`delete` 重复 key 去重。
2. **`ContextPatch.set` 接受一般 `Mapping` 与 `delete` 接受非字符串/非映射 `Iterable`**：当前按“避免任意增加限制”实现，若 Review 希望进一步收窄或放宽（例如 `set: Mapping[str, Any] | None = None`），可按 Review 意见微调。
3. **后续阶段衔接**：`values.py` 中的 `_FrozenModel`/`_FrozenList`/`_OwnedMap` 与 `prepare_context`/`prepare_context_patch` 内的 `_freeze` 调用将在 Phase 4.3.3–4.3.5 按既定顺序逐步移除；本阶段不提前改动。

---

## 7. 复现命令

```bash
git checkout core-phase4.3.2
uv sync --all-packages

# 全量、隔离包、workspace 测试与检查
uv run pytest packages/autoagent-core/tests
uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests
uv run pytest
uv run ruff check .
uv build --package autoagent-core

# 复现 Phase 4.3.2 候选 Benchmark
uv run --no-sync python packages/autoagent-core/benchmarks/phase4.3.2-live-context-patch/run_phase432_bench.py \
  --label candidate-4.3.2 \
  --revision 6befee63a7f75e0c54ff1f4f476263bdaa6c5bd0 \
  --source-tree c240be8e5063839a4cfa79fdbfe4f11dfd6e6926 \
  --warmups 1 --repeats 5 \
  --output packages/autoagent-core/benchmarks/phase4.3.2-live-context-patch/candidate-6befee6.json
```

---

## 8. Review Fix 记录（基线 `37c5133` -> 本次修复提交）

### 8.1 R1（P1）— 修复 Mapping 捕获过程中 `memo` 的对象 ID 复用风险

- **问题复现**：在基线 `37c5133` 上构造动态生成新 `list` 的合法 `Mapping`（`DynamicMapping(5)`，每次 `__getitem__` 返回新 `[int(key)]`），直接调用 `prepare_context(DynamicMapping(5))` 与 `prepare_context_patch(DynamicMapping(5), ())`，复现出错误结果 `{'0': [0], '1': [1], '2': [0], '3': [1], '4': [0]}`。原因在于前一次迭代产生的临时源对象释放后，CPython 立即复用了其内存地址 `id()`，导致 `memo[id(value)]` 错误命中前一项的缓存结果。
- **修复实现**（[values.py](../../src/autoagent/core/values.py)）：将 `_freeze()`、`prepare_context()`、`prepare_context_patch()` 中的 `memo` 类型从 `dict[int, Any]` 改为 `dict[int, tuple[Any, Any]]`，以 `memo[identity] = (value, result)` 在单次捕获期间保活原始源对象；捕获返回后 `memo` 随即销毁，不延长任何外部对象生命周期。嵌套 `MappingProxyType` 路径经 `_freeze()` 自动受同一机制保护；循环引用检测（`active`）与合法共享引用复用（`memo` 命中）全部保留。
- **回归测试**（[test_context.py](../../tests/test_context.py)）：新增 `test_dynamic_mapping_capture_avoids_id_reuse_and_keeps_shared_refs`，覆盖初始 Context 的动态 `Mapping`、`ContextPatch.set` 的动态 `Mapping`、嵌套 `MappingProxyType(DynamicDict)` 以及合法重复共享引用（`is` 复用）。

### 8.2 R2（P2）— 修复 `OutputBinding` 返回注解的误拒绝

- **问题原因**：原 `_is_output_binding_return()` 在处理 `Union` 时额外附加了 `and member is not Any`（导致拒绝 `Any | None` / `Optional[Any]`），且仅按精确相等匹配 `ContextPatch`（导致拒绝合法 `ContextPatch` 子类，与 Runtime `issubclass(type(result), ContextPatch)` 协议不一致）。
- **修复实现**（[compiler.py](../../src/autoagent/core/compiler/compiler.py)）：统一支持 `Any`、`None`/`type(None)`、`ContextPatch` 及其子类（`isinstance(annotation, type) and issubclass(annotation, ContextPatch)`），以及递归支持对应的 `Union`/`UnionType`/`Optional`/`Annotated` 组合；仍拒绝 `int`、`dict[str, Any]`、`ContextPatch | int`、`str | None` 等明确不合法返回注解。
- **回归测试**（[test_compiler.py](../../tests/test_compiler.py)）：扩展 `test_binding_return_annotation_accepts_context_patch_or_none_only`，覆盖上述所有合法注解与非法注解，并端到端执行返回 `ContextPatch` 子类的 Workflow。

### 8.3 R3（P2）— 修复 Patch 原子性测试的确定性同步时序

- **问题原因**：原 `test_invalid_patch_is_rejected_atomically_without_partial_commit` 中 `bad` 与 `peer` 并行运行，没有保证 `peer` 的读取严格晚于 `bad` 的 `OutputBinding` 失败。
- **修复实现**（[test_context.py](../../tests/test_context.py)）：改为通过 `RuntimeEvent(level="basic")` Sink 监听 `bad` 的 `NodeFailed` 事件并触发 `asyncio.Event`，由 `peer_gate` 等待该事件后再路由至 `peer`（同时检查 `Condition` 与 `InputMapping` 中的 Context，并断言事件顺序 `["bad_failed", "peer_condition", "peer_read"]`），完全不依赖 `asyncio.sleep`。覆盖非法 `set`、非法 `delete`、同键 `set`/`delete` 冲突、`set`/`delete` 迭代中途异常、`OutputBinding` 自身异常，以及新增 `test_invalid_patch_fail_fast_stops_peer_and_preserves_context` 覆盖 `fail_fast` 策略。

### 8.4 Benchmark 环境修正与 `retry_suspend_respond` ABAB 复测

- **报告环境字段修正**：核实原始 JSON 中 `environment.logical_cpus` 为 `4`，已将 §5.1 中的 `16 逻辑 CPU` 修正为 `4 逻辑 CPU`。
- **针对性 ABAB 交替复测**（保留历史原始 JSON 不覆盖，新增脚本 [retest_retry_suspend.py](../../benchmarks/phase4.3.2-live-context-patch/retest_retry_suspend.py) 与结果 [retest-retry-suspend.json](../../benchmarks/phase4.3.2-live-context-patch/retest-retry-suspend.json)）：在基线 `2c5c3e8` 与修复后候选之间执行 ABAB 四轮交替测量（每轮 2 预热 + 9 重复，每侧汇总 18 样本）：

| 规模 / 事件级别 | 基线中位数 (ms) | 候选中位数 (ms) | 变化 | 基线各轮中位数 (ms) | 候选各轮中位数 (ms) |
| --- | ---: | ---: | ---: | --- | --- |
| `rounds_500 / off` | 9.646 | 9.615 | **-0.31%** | [9.582, 9.673] | [9.824, 9.581] |
| `rounds_500 / standard` | 24.448 | 24.470 | **+0.09%** | [24.548, 24.306] | [24.341, 24.529] |
| `rounds_2000 / off` | 36.996 | 36.999 | **+0.01%** | [36.993, 36.999] | [37.127, 36.924] |
| `rounds_2000 / standard` | 96.416 | 96.562 | **+0.15%** | [95.898, 96.929] | [96.178, 96.912] |

复测证实 `retry_suspend_respond` 在 500 与 2000 规模下均无真实性能退化（-0.31% 至 +0.15%）。

### 8.5 Review Fix 后实际验证结果

- Core 全量测试：`uv run --no-sync pytest packages/autoagent-core/tests -q` -> **698 passed**（3.61s）
- 隔离包测试：`uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests -q` -> **698 passed**（3.72s）
- Workspace 全量测试：`uv run --no-sync pytest -q` -> **698 passed**
- `uv run --no-sync ruff check .` 全部通过；变更 Python 文件 `ruff format --check` 全部通过；`uv build --package autoagent-core` 构建成功。

