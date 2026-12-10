# AutoAgent Core — Phase 4.3.3 实现报告（Native Data Model）

> 本报告记录 Core Simplification 第二阶段 **Phase 4.3.3 — Native Data Model** 在独立分支 `core-phase4.3.3` 上的正式实现、与原实验分支的关键设计差异、旧包装清理审计、测试迁移与验证结果，以及相对修复后 Phase 4.3.2 基线的完整 Benchmark 对照。本阶段严格只改变业务数据表示，不提前移除 Phase 4.3.4（防御性复制）或 Phase 4.3.5（`ValueContract` 与业务校验）的机制，不修改正式设计、决策、路线图及需求文档，不影响独立 Recovery 原型。

---

## 1. 基线、分支与源码变更规模

| 项 | 值 |
| --- | --- |
| 仓库 | `lilislight/autoagent-next` |
| 直接基线（修复后 Phase 4.3.2） | `core-phase4.3.2` @ `54b8926d46f098b1e8e85a9903ae4fb9f1b49a3a`（`src` tree: `f61026a222089d8d89b0dac146d1030d67a2bf65`） |
| 开发分支 | `core-phase4.3.3` |
| 核心实现与测试提交 | `0131d901150396c817a95b1ec9866081657a6372`（`src` tree: `3395a1847812da9930b9874a14fe7769a172d739`） |
| `src/` 增删行数（对比 `54b8926`） | 7 files changed, **+203 / -230**（净减 27 行：`7,087 -> 7,060`；累计相对 Phase 4.3.1 基线 `7,180` 净减 120 行） |

### 变更源码文件明细

- [values.py](../../src/autoagent/core/values.py)：彻底删除 `_FrozenList`、`_OwnedMap`、`_FrozenModel`、`_contains_model`、`freeze()`、`_freeze()`、`_unpack()`；实现原生对象捕获/分离函数 `own_value()`、`detach_validated()`、`_check_model_extras()`，以及面向原生 `dict`/`list`/`BaseModel` 的 `materialize()` 与 `typed_record()`；更新 `prepare_context()`、`prepare_context_patch()`、`serialize_value()`、`deserialize_value()`。
- [contract.py](../../src/autoagent/core/contract.py)：删除所有 `_FrozenModel`、`_FrozenList` 导入及特殊类型判断/解包分支；`capture()` 与 `deserialize()` 使用 `own_value()` / `detach_validated()` 返回原生对象；**保留** `capture_hook_value()` 对只读 `Mapping` 视图的规范化以及 `validate()` / `materialize()` 的独立隔离语义。
- [executor/node.py](../../src/autoagent/core/executor/node.py)：删除 `_FrozenList` 导入及分支；`prepare_map()` 检查 `isinstance(value, list)`；`finish_map()` 无聚合时直接返回原生 `list` (`outputs`)；`InputMapped`（`full` 级别）对 Map 外层输入列表做 `list(prepared)` 浅拷贝，避免后续槽位释放（`UNSET`）污染已发布事件。
- [executor/unit.py](../../src/autoagent/core/executor/unit.py)：`_accept_suspension()` 改用 `own_value(result._request)`；保留入口与续体调用的 `materialize()` 独立可写语义（待 4.3.4 迁移）。
- [runtime/runtime.py](../../src/autoagent/core/runtime/runtime.py)：删除 `_FrozenList`、`_OwnedMap`、`freeze` 导入；`InvocationCreated`（`full` 级别）以 `captured_context.copy()` 与 `list(captured_input)` 隔离可变顶层结构；`OutputBound`（`full` 级别）直接承载 `{"set": sets, "deleted": deleted}`；`_entry_input()` 改用 `own_value(value)`。
- [\_event\_recording.py](../../src/autoagent/core/_event_recording.py)：删除 `_OwnedMap` 包装，`event_data(values)` 直接返回原生 `dict`。
- [\_user\_event\_recording.py](../../src/autoagent/core/_user_event_recording.py)：`UserEvent.payload` 改用 `own_value(value)` 校验并分离为原生 JSON 值。

---

## 2. 实现设计与相对实验原型（`core-native-value-prototype`）的差异

本次为基于修复后 Phase 4.3.2 的正式重新实现，针对先前实验分支暴露的审查问题做了明确修正：

1. **修正实验审查 R1 — 保留 Hook `Mapping` 规范化**：
   - 先前实验 C 将 `capture_hook_value()` 退化为 `capture()`，导致 `InputMapping`/`Aggregation`/`StreamReducer.finish` 返回 `ctx.context`（`MappingProxyType`）、`ctx.incoming`（`MappingProxyType`）或自定义 `Mapping` 给 `dict[...]` / `TypedDict` 合约时被 Pydantic `strict=True` 误拒绝。
   - 本阶段正式实现保留 `capture_hook_value()` 在 `self._adapter is not None and not self._models` 路径中经 `_validation_input()` 将 `Mapping` 规范化为原生 `dict`，同时因所有业务容器已为原生 `dict`/`list`，普通原生输入不再触发额外复制。
2. **修正实验审查 R2 — 完整保留 DTO `extra` 与字段/Alias 冲突及嵌套 Model 校验**：
   - 先前实验 C 在 `detach_validated()` 中跳过对 `value.__pydantic_extra__` 的 `_check_model_extras()` 检查，导致 `ValueContract(Packet).capture({"name": "x", "wireName": "y"})` 与 `deserialize({"name": "x", "wireName": "y"})` 漏放 shadowing extra。
   - 本阶段抽出 `_check_model_extras(model_type, extra)`，在 `model_values()`（`_validation_input` 路径）和 `detach_validated()`（`capture`/`deserialize` 路径）中均强制校验；同时为 `extra` 使用独立 `extra_memo`（`typed=False`），防止 `extra` 借由与已校验字段共享同一字典引用而绕过 untyped 容器对 `BaseModel` 的拒绝。
3. **处理实验审查 R3 — 保留 R1-safe `memo` 以保持重复引用 DAG 为 O(V)**：
   - Runtime 内部捕获（`own_value(share_aliases=True)`、`detach_validated()`、`prepare_context()`、`prepare_context_patch()`）统一采用 `memo: dict[int, tuple[Any, Any]]`（沿用 Phase 4.3.2 R1 修复，保活源对象防止 `id()` 复用），使包含大量共享引用的合法 DAG 保持 O(V) 线性时间与内存，避免指数级展开。
   - 对外独立值接口 `serialize_value()`、`deserialize_value()` 使用 `own_value(..., share_aliases=False)`，`ValueContract.validate()` 与 Operator/Result 侧仍使用 `materialize()`，保证调用方获得的外部可写容器无意外兄弟别名。
4. **基于 Phase 4.3.2 Live Context & `ContextPatch`**：
   - 已无旧 `_MappingEdit`/`_ListEdit` 纠缠；`RuntimeState.context` 保持顶层 `MappingProxyType(self._context_data)` 只读视图，其内部业务值全部为原生 `dict`/`list`/标量。

---

## 3. 已删除机制与全局引用审计

### 3.1 彻底删除的旧机制与符号

| 已删符号 / 分支 | 原位置 | 说明 |
| --- | --- | --- |
| `_FrozenList`（含 `Sequence` 代理、`__setattr__`/`__delattr__` 拦截、切片包装、`__eq__` 模拟） | `values.py`、`contract.py`、`executor/node.py`、`runtime/runtime.py` | 全部删除，恢复原生 `list` |
| `_OwnedMap`（含 `Mapping` 代理、`MappingProxyType` 包装、`__weakref__` 槽） | `values.py`、`runtime/runtime.py`、`_event_recording.py` | 全部删除，恢复原生 `dict` |
| `_FrozenModel`（含 `__getattr__` 代理、`__eq__` 模拟、`model_dump()` 先物化再转储） | `values.py`、`contract.py` | 全部删除，恢复原生 Pydantic `BaseModel` |
| `_contains_model` | `values.py` | 仅用于 `_FrozenList`/`_OwnedMap` 的 `_typed` 标记，彻底删除 |
| `freeze()` / `_freeze()` / `_unpack()` | `values.py`、`executor/unit.py`、`runtime/runtime.py`、`_user_event_recording.py` | 替换为原生 `own_value()` / `detach_validated()` / `materialize()` / `typed_record()` |
| `ValueContract.capture()` 中 `_FrozenModel` 快速分支与 `_validation_input()` 中 `_FrozenModel`/`_FrozenList` 分支 | `contract.py` | 彻底删除，不维护 Frozen/Native 双轨 |

### 3.2 全局引用检索结果

执行全局搜索（覆盖 `packages/autoagent-core/src`、`packages/autoagent-core/tests`、`packages/autoagent-core/README.md`）：

```bash
grep -rnE "_FrozenModel|_FrozenList|_OwnedMap|_contains_model|def freeze|freeze\(|_freeze\(|_unpack\(" \
  packages/autoagent-core/src packages/autoagent-core/tests packages/autoagent-core/README.md
```

- **结果**：**0 匹配**（无任何残留引用、别名、适配器或测试辅助函数名）。
- **跨包引用核查**：当前 workspace 仅包含 `packages/autoagent-core`，无其他包引用旧包装类型；公开导出 `__all__` 未曾导出任何 `_Frozen*`/`_OwnedMap` 类型，公开 API 形状与 Phase 4.3.2 完全一致。

---

## 4. 暂时保留机制与计划清理阶段

| 保留机制 | 位置 | 保留原因 | 计划清理/调整阶段 |
| --- | --- | --- | --- |
| `materialize()` 防御性复制 | `values.py`、`contract.py`、`executor/unit.py`、`runtime/result.py` | 本阶段控制变量，保留 Operator 独立可写输入、Retry/并行输入隔离与 Result/Request 对外读取隔离 | **Phase 4.3.4**（全链路所有权转移与零防御性复制） |
| `own_value()` / `detach_validated()` 对外部输入、Output、Chunk、Response、UserEvent payload 与 ContextPatch 值的复制分离 | `values.py`、`contract.py`、`executor/unit.py`、`runtime/runtime.py`、`_user_event_recording.py` | 本阶段保留入口/输出/Chunk/Patch 捕获隔离边界 | **Phase 4.3.4**（移除防御性复制）与 **Phase 4.3.5**（移除业务校验） |
| `ValueContract`、`_validation_input()`、`capture_hook_value()`、`model_values()`、`_check_model_extras()`、`typed_record()`、`serialize_value()`、`deserialize_value()`、`JsonValue` | `contract.py`、`values.py`、`__init__.py`、`events.py` | 本阶段严格保留现有业务类型白名单、深度校验与序列化语义 | **Phase 4.3.5**（移除执行层 `ValueContract` 与业务校验） |
| 框架结构隔离：`RuntimeState.context` (`MappingProxyType`)、`InputMappingContext.incoming` (`MappingProxyType`)、`InvocationCreated.data["context"]` (`captured_context.copy()`)、Map 输入列表浅拷贝 `list(...)`、`RuntimeEvent.payload` (`MappingProxyType`) | `runtime/state.py`、`runtime/runtime.py`、`executor/node.py`、`_event_recording.py` | 保护框架自身会原地修改的顶层字典/列表槽位与结构性元数据（DESIGN §11.1/§11.2 永久要求） | **永久保留**（Phase 4.3.6 仅做防御性复核） |

---

## 5. 测试迁移与实际验证结果

### 5.1 旧测试调整清单（仅对应契约变化，不删除任何所有权/并发/回滚保障）

| 测试文件与用例 | 原断言 | 调整说明 |
| --- | --- | --- |
| `test_workflow.py::test_patch_binding_updates_nested_values_for_conditions_and_mappers` | `Condition` 中修改 `ctx.context["settings"]["old"]` 抛 `TypeError` | 物理只读 -> 语义只读；改为断言 `type(values) is dict` |
| `test_stream.py::test_retry_gets_fresh_dto_state_and_unchanged_mutable_input` | `StreamReducer.add` 中修改 `chunk[0]` 抛 `TypeError` | 物理只读 -> 语义只读；改为断言 `type(chunk) is list`，完整保留 Retry 固定输入、新鲜 state 与生成器复用隔离断言 |
| `test_user_events.py::test_mapper_can_encode_dto_and_node_message_precedes_condition` | `UserEventMapper` 中 `ctx.value.items.append(9)` 抛 `AttributeError` | 物理只读 -> 语义只读；改为断言 `type(ctx.value) is DTO` 与 `list` |
| `test_user_events.py::test_invalid_results_and_ordinary_sink_failures_are_independent` | 写 `UserEvent.payload["items"] = []` 抛 `TypeError` | 物理只读 -> 语义只读；改为断言 `type(payload) is dict`，完整保留 `authored["items"].append(2)` 不污染 `payload` 的隔离断言 |
| `test_user_events.py::test_payload_isolation_preserves_control_and_core_exceptions[core]` | `monkeypatch.setattr(_user_event_recording, "freeze", ...)` | 内部隔离函数名从 `freeze` 改为 `own_value`，同步 monkeypatch 目标与局部函数名 |
| `test_events.py::test_event_levels_and_committed_data[full]` | 写 `OutputBound` 事件 `binding.data["set"]["nested"]["value"] = 8` 抛 `TypeError` | `RuntimeEvent.data` 业务值物理只读 -> 语义只读（结构性 `routing.payload` 仍为 `MappingProxyType`，L279 断言未改） |
| `test_contract.py::test_model_contract_requires_the_declared_concrete_type` | 匹配 `"Model snapshot has no model type"` | `capture(bird)` 返回原生 `Bird`，报错文案为 `"Bird has no model type in this contract."`（`ContractError` 拒绝不变） |
| `test_contract.py::test_workflow_can_store_and_restore_a_typed_output_through_context` | `ctx.context["metadata"] is ctx.output.metadata` | 原生 `list` 无不可变标记，4.3.3 捕获阶段仍保持分离拷贝；改为 `==` 且 `is not` |
| `test_retention.py`（4 个 `dict[str, str]` 驻存用例） | 对 `dict` 调用 `weakref.ref(...)` | 原生 `dict` 不支持 `weakref`；载荷改为同文件已有的 `Payload(BaseModel)`，100% 保留驻存、提前释放与跨消费者对象共享（`is`）断言 |

### 5.2 新增回归测试（[test_native_data_model.py](../../tests/test_native_data_model.py)）

- `test_all_hooks_event_mappers_and_results_receive_native_python_and_pydantic_objects`：全链路验证 6 类 Hook、EventMapper 与 Result 的原生类型、`isinstance`、自定义方法、`model_dump_json()`、`|` 合并、切片及 Result 隔离读取。
- `test_r1_hooks_normalize_mapping_views_for_typed_dict_and_dict_contracts`：**R1 回归**，验证 Hook 返回 `ctx.context`（`MappingProxyType`）、嵌套 `MappingProxyType`/自定义 `Mapping` 给 `dict[str, int]`、`dict[str, dict[str, int]]`、`TypedDict` 均被规范化接收，同时直接 `capture()` 仍保持原有严格拒绝行为。
- `test_r2_dto_extras_preserved_and_field_or_alias_shadowing_rejected`：**R2 回归**，验证合法 `extra` 原生保留，且通过已有 Model、`capture(raw_dict)`、`deserialize(raw_record)` 构造的 field/alias shadowing extra 与借由共享引用隐藏在 extra 中的 Model 均被拒绝。
- `test_stream_chunk_reuse_and_parallel_direct_edge_sharing_isolation`：验证 Stream 生成器复用可变 DTO、直接边跨并行分支只读共享（`is`）以及 Operator/Retry 独立可写隔离。
- `test_repeated_references_and_map_full_events_and_suspension_isolation`：**R3 回归**，验证 4^6 路径 DAG 的 O(V) 捕获与共享、`serialize_value` 展开独立性、`SuspensionInfo.request` 隔离读取以及 Map Full Event 在槽位释放后的稳定性。

### 5.3 实际执行的验证结果

| 检查项 | 命令 | 结果 |
| --- | --- | --- |
| Core 全量测试 | `uv run --no-sync pytest packages/autoagent-core/tests -q` | **703 passed**（3.61s–3.90s） |
| 隔离包测试 | `uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests -q` | **703 passed**（3.72s） |
| Workspace 全量测试 | `uv run --no-sync pytest -q` | **703 passed**（3.62s） |
| Ruff Lint & Format | `uv run --no-sync ruff check .` 与 `ruff format --check`（变更文件） | **All checks passed / 全部已格式化** |
| 包构建 | `uv build --package autoagent-core` | sdist 与 wheel 构建成功 |

---

## 6. Benchmark 原始数据与性能分析（Phase 4.3.3 vs 修复后 Phase 4.3.2）

### 6.1 测量配置

- 脚本：[run_phase433_bench.py](../../benchmarks/phase4.3.3-native-data-model/run_phase433_bench.py)
- 原始数据：[baseline-4.3.2-54b8926.json](../../benchmarks/phase4.3.3-native-data-model/baseline-4.3.2-54b8926.json)（基线 `54b8926`）、[candidate-4.3.3-0131d90.json](../../benchmarks/phase4.3.3-native-data-model/candidate-4.3.3-0131d90.json)（候选 `0131d90`）
- 运行环境：Python `3.12.16`、`pydantic 2.14.4`、Linux x86_64（4 逻辑 CPU）、同虚拟环境顺序执行、每项 1 预热 + 5 次正式重复测量，区分 `tracemalloc` 与进程 `RSS`。

### 6.2 全量 29 项对照结果（29/29 全部更快，逐项耗时变化中位数 **-28.42%**）

| 工作负载 / 事件级别 | 基线 4.3.2 (ms) | 候选 4.3.3 (ms) | 加速倍数 / 变化 | 候选吞吐量 | `tracemalloc` 峰值 (MiB) | `tracemalloc` 释放后 (KiB) | 进程 RSS (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `scalar_chain_2k/off` | 69.49 | **68.26** | 1.02x (-1.8%) | 29,300 nodes/s | 0.12 -> 0.12 (+0.0%) | 0.7 / 0.7 | 190.9 -> 190.9 |
| `scalar_chain_2k/standard` | 118.70 | **118.52** | 1.00x (-0.2%) | 16,875 nodes/s | 0.12 -> 0.12 (+0.0%) | 0.7 / 0.7 | 190.9 -> 190.9 |
| `structured_chain_2k/off` | 204.04 | **150.56** | **1.36x (-26.2%)** | 13,284 nodes/s | 0.23 -> **0.13 (-46.0%)** | 0.7 / 0.7 | 191.5 -> 191.5 |
| `structured_chain_2k/standard` | 272.94 | **215.84** | **1.26x (-20.9%)** | 9,266 nodes/s | 0.24 -> **0.13 (-45.6%)** | 0.7 / 0.7 | 191.5 -> 191.5 |
| `structured_chain_2k/full` | 272.09 | **216.02** | **1.26x (-20.6%)** | 9,259 nodes/s | 0.24 -> **0.13 (-45.6%)** | 0.7 / 0.7 | 191.5 -> 191.5 |
| `map_1k/off` | 46.66 | **23.67** | **1.97x (-49.3%)** | 42,248 units/s | 1.69 -> **1.35 (-20.4%)** | 0.6 / 0.6 | 192.3 -> 191.7 |
| `map_10k/off` | 627.58 | **240.87** | **2.61x (-61.6%)** | 41,517 units/s | 16.43 -> **13.06 (-20.5%)** | 0.6 / 0.6 | 211.6 -> 206.0 |
| `map_10k/standard` | 724.64 | **350.23** | **2.07x (-51.7%)** | 28,553 units/s | 16.43 -> **13.07 (-20.5%)** | 0.6 / 0.6 | 218.6 -> 212.3 |
| `map_10k/full` | 732.66 | **340.62** | **2.15x (-53.5%)** | 29,358 units/s | 16.43 -> **13.07 (-20.5%)** | 0.6 / 0.6 | 220.4 -> 215.3 |
| `map_100k/off` | 5,754.78 | **2,890.26** | **1.99x (-49.8%)** | 34,599 units/s | 164.05 -> **130.48 (-20.5%)** | 0.6 / 0.7 | 365.5 -> **319.6** |
| `stream_dict_100k/off` | 615.16 | **398.43** | **1.54x (-35.2%)** | 250,984 chunks/s | 0.12 -> **0.02 (-86.4%)** | 0.5 / 0.5 | 363.6 -> 318.7 |
| `stream_model_100k/off` | 2,023.67 | **1,005.21** | **2.01x (-50.3%)** | 99,482 chunks/s | 0.13 -> **0.03 (-80.8%)** | 0.5 / 0.5 | 293.5 -> 264.6 |
| `stream_model_100k/standard` | 2,065.47 | **1,011.48** | **2.04x (-51.0%)** | 98,865 chunks/s | 0.14 -> **0.03 (-79.7%)** | 0.5 / 0.5 | 293.5 -> 264.6 |
| `nested_dto_10k/off` | 1,841.18 | **975.33** | **1.89x (-47.0%)** | 10,253 calls/s | 50.31 -> **40.39 (-19.7%)** | 0.6 / 0.6 | 296.4 -> 267.5 |
| `nested_dto_10k/standard` | 1,971.01 | **1,104.55** | **1.78x (-44.0%)** | 9,054 calls/s | 50.32 -> **40.39 (-19.7%)** | 0.6 / 0.6 | 299.4 -> 270.5 |
| `nested_dto_10k/full` | 1,964.13 | **1,080.64** | **1.82x (-45.0%)** | 9,254 calls/s | 50.32 -> **40.39 (-19.7%)** | 0.6 / 0.6 | 302.3 -> 274.4 |
| `large_container/off` | 370.62 | **265.46** | **1.40x (-28.4%)** | 18,835 records/s | 10.84 -> **8.50 (-21.5%)** | 0.7 / 0.7 | 300.3 -> 272.5 |
| `large_container/full` | 372.10 | **266.35** | **1.40x (-28.4%)** | 18,772 records/s | 10.84 -> **8.50 (-21.5%)** | 0.7 / 0.7 | 300.3 -> 272.5 |
| `parallel_shared_32/off` | 22.65 | **9.47** | **2.39x (-58.2%)** | 3,378 branches/s | 2.19 -> **1.75 (-20.2%)** | 0.7 / 0.7 | 300.3 -> 272.5 |
| `context_small_patch/off` | 32.95 | **28.28** | **1.17x (-14.2%)** | 17,683 patches/s | 2.39 -> **1.85 (-22.5%)** | 0.6 / 0.6 | 300.3 -> 272.5 |
| `context_small_patch/full` | 48.35 | **42.66** | **1.13x (-11.8%)** | 11,721 patches/s | 2.39 -> **1.85 (-22.5%)** | 0.6 / 0.6 | 300.3 -> 272.5 |
| `context_large_list_update/off` | 38.87 | **38.58** | 1.01x (-0.7%) | 5,184 updates/s | 0.08 -> 0.08 (-0.3%) | 0.6 / 0.6 | 300.3 -> 272.5 |
| **`context_large_value_write/off`** (R3) | 991.23 | **934.69** | **1.06x (-5.7%)** | 10.7 writes/s | 10.84 -> 10.72 (-1.0%) | 0.7 / 0.7 | 300.4 -> 272.5 |
| **`context_large_value_write/full`** (R3) | 1,001.54 | **932.58** | **1.07x (-6.9%)** | 10.7 writes/s | 10.84 -> 10.73 (-1.0%) | 0.7 / 0.7 | 300.4 -> 272.5 |
| **`repeated_references_dag/off`** (R3) | 15.11 | **12.72** | **1.19x (-15.8%)** | 15,721 steps/s | 0.20 -> **0.06 (-71.2%)** | 0.6 / 0.6 | 300.4 -> 272.5 |
| `retry_suspend_respond/off` | 9.88 | **7.78** | **1.27x (-21.3%)** | 64,282 units/s | 0.43 -> **0.38 (-11.5%)** | 18.7 / 18.7 | 300.5 -> 272.6 |
| `retry_suspend_respond/standard` | 24.89 | **22.41** | **1.11x (-10.0%)** | 22,310 units/s | 0.50 -> **0.45 (-9.9%)** | 18.7 / 18.7 | 300.5 -> 272.6 |
| `user_event_mapper_map/user+off` | 772.12 | **360.67** | **2.14x (-53.3%)** | 27,726 events/s | 16.54 -> **13.06 (-21.0%)** | 0.7 / 0.6 | 300.5 -> 272.6 |
| `user_event_mapper_map/user+standard` | 862.49 | **455.59** | **1.89x (-47.2%)** | 21,950 events/s | 16.54 -> **13.07 (-21.0%)** | 0.7 / 0.6 | 300.5 -> 272.6 |

### 6.3 关键性能与 R3 实测结论

1. **移除 Frozen 包装直接带来大幅端到端收益**：在仍保留全部 Phase 4.3.4/4.3.5 校验与隔离复制的前提下，结构化工作负载普遍加速 **1.40x–2.61x**（Map 10K -61.6%、Map 100K -49.8%、Stream DTO 100K -50.3%、嵌套 DTO 10K -47.0%、32 并发共享读 -58.2%、高频 UserEventMapper -53.3%），同时 `tracemalloc` 峰值下降 **20%–86%**，进程峰值 RSS 从 **365.5 MiB 降至 319.6 MiB**（降低 **45.9 MiB**）。
2. **R3 — 大量重复引用 DAG（`repeated_references_dag`，4^10 = 1,048,576 条逻辑路径 × 200 步）**：因 `own_value` / `prepare_context_patch` 保留了 R1-safe `memo`，执行耗时由 15.11 ms 降至 **12.72 ms**（-15.8%），`tracemalloc` 峰值降低 **-71.2%**（0.20 -> 0.06 MiB），未出现任何指数展开退化。
3. **R3 — Context 大值写入（`context_large_value_write`，5,000 记录大 dict 连续 10 次经 `ContextPatch` 写入 Context）**：虽然 4.3.3 在 `prepare_context_patch` 中需对原生 `ctx.output` 执行一次分离拷贝（旧版 `_OwnedMap` 为 O(1) 指针复用），但因捕获/物化/Condition 读取消除了 Frozen 包装开销，端到端仍快 **5.7%–6.9%**（991.2 -> 934.7 ms；Full 1,001.5 -> 932.6 ms）；该拷贝将在 Phase 4.3.4 所有权转移后进一步消除。

---

## 7. 已知局限、未验证事项与待 Review 确认细节

1. **未提前移除的临时开销**：`ValueContract.capture_hook_value` 对 `not self._models` 仍执行一次 `_validation_input` 扫描以兼容 Hook 嵌入 `MappingProxyType`（R1），且 Operator/Result/ContextPatch/Chunk 仍保留防御性复制；这些将在 Phase 4.3.4–4.3.5 按阶段移除。
2. **语义只读约定**：Hook、EventMapper 与 `RuntimeEvent(level="full")` Sink 现在直接读取原生 `dict`/`list`/`BaseModel`；开发者若违反语义只读就地修改，Core 不再现场抛 `TypeError`/`AttributeError`。
3. **未验证项**：未在 Windows/macOS 运行；未与独立 Recovery 原型联调（按需求待 4.3.6 验收后统一在正式 4.4 对齐）。

---

## 8. 复现命令

```bash
git checkout core-phase4.3.3
uv sync --all-packages

# 全量、隔离包、workspace 测试、lint 与构建
uv run pytest packages/autoagent-core/tests
uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests
uv run pytest
uv run ruff check .
uv build --package autoagent-core

# 复现 Phase 4.3.3 候选 Benchmark
uv run --no-sync python packages/autoagent-core/benchmarks/phase4.3.3-native-data-model/run_phase433_bench.py \
  --label candidate-4.3.3 \
  --revision 0131d901150396c817a95b1ec9866081657a6372 \
  --source-tree 3395a1847812da9930b9874a14fe7769a172d739 \
  --warmups 1 --repeats 5 \
  --output packages/autoagent-core/benchmarks/phase4.3.3-native-data-model/candidate-4.3.3-0131d90.json
```
