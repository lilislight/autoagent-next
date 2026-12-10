# AutoAgent Core — Core Simplification（Phase 4.3.3 遗留与 Phase 4.3.4–4.3.6）综合实现报告

## 0. 基本信息

| 项目 | 值 |
| --- | --- |
| 仓库 | `lilislight/autoagent-next` |
| 工作分支 | `core-simplification`（从 `core-phase4.3.3` 创建） |
| 历史验收基线（Phase 4.3.1） | `1c573ae44df43a956c94ef61d0cc4348b7de6161`（`src` 树 `4c446db`） |
| Phase 4.3.2 修复基线 | `54b8926d46f098b1e8e85a9903ae4fb9f1b49a3a`（`src` 树 `f61026a`） |
| Phase 4.3.3 基线 | `f80908b1cdafd16a184adc0d40806e0280318275`（`src` 树 `3395a18`） |
| 本次实现提交 SHA | `f46ae4fb8260ca735f7ac2401241d32d4ef2053c`（`src` 树 `fd3f2a3`） |
| Benchmark 产物目录 | [`benchmarks/core-simplification/`](../../benchmarks/core-simplification/) |
| 依据文档 | [`DESIGN.md`](../DESIGN.md)（§2.1、§4.2、§11）、[`DECISIONS.md`](../DECISIONS.md)（DEC-027–029）、[`PHASE4.3.2-4.3.6.md`](../requirements/PHASE4.3.2-4.3.6.md) |
| 范围约束 | 未修改 `DESIGN.md`、`DECISIONS.md`、`ROADMAP.md`、`requirements/` 或 `AGENTS.md`；未触碰 `core` 及独立 Recovery 原型工作区；未启动 Phase 4.4 |

---

## 1. 实际修改内容及最终架构

本次工作在 Phase 4.3.2（Live Context & ContextPatch）与 Phase 4.3.3（Native Data Model）的基础上，一次性完成了剩余全部 Core Simplification 目标（Phase 4.3.3 遗留问题、Phase 4.3.4、Phase 4.3.5 与 Phase 4.3.6），使 AutoAgent Core 最终收敛为**纯 Python 3.12+ 零运行时第三方依赖**的原生数据执行内核：

```text
Workflow / Operator / Raw Type Metadata (OperatorContract)
                        │
                 WorkflowCompiler
  （图拓扑/循环分析、Hook/Handler 调用协议、元数据收集，不做业务类型校验/兼容推导）
                        │
                immutable WorkflowIR
                        │
        Invocation / RuntimeState (Live Context + Atomic ContextPatch)
               ╱                 ╲
          Scheduler            Executor
    （DAG / Loop / Scope）  （原生对象直接传递，零防御性业务复制）
               ╲                 ╱
      Runtime（控制矩阵 / 挂起恢复 / 结算 / 事件交付 / 消费者驱动释放）
                        │
       InvocationResult（O(1) 声明序视图 + 独立边界结构快照）
```

核心架构变化：

1. **零防御性业务复制（Phase 4.3.4）**：`Invocation` 入口、直接边、Map Unit、Stream Chunk、Continuation `(output, response)`、Suspension `request`、Context 业务值、`InvocationResult.outputs`、`RuntimeEvent.data`、`UserEvent.payload` 全部按原生 Python 对象引用传递，遵循“语义只读 + 提交后所有权转移”契约。
2. **彻底移除执行层业务类型系统（Phase 4.3.5）**：删除 `ValueContract`、`JsonValue`、`serialize_value`、`deserialize_value`、Pydantic `TypeAdapter`/Schema 扫描、DTO 白名单校验与上下游业务类型兼容推导；支持任意 Python 对象（含复杂 Pydantic Model、`TypedDict`、`dataclass`、`tuple`、`set`、`Enum`、`datetime`、`Decimal`、`UUID`、非有限浮点、循环引用、自定义类、Callable 等）直接执行。`OperatorContract` 与 `WorkflowIR` 仅保留调用协议和原始 Python 类型注解元数据。
3. **全 Core 防御性逻辑审计与依赖精简（Phase 4.3.6）**：逐模块审查 29 个源码文件；修复 `EventSink` 方法签名检查因默认 `follow_wrapped=True` 误拒绝装饰器同步适配函数的问题；彻底移除 `pydantic` 与 `typing-extensions` 的运行时生产依赖（仅在根 `dev` 依赖组保留 `pydantic` 用于互操作测试）。

---

## 2. Phase 4.3.3 遗留问题处理结果

- **历史问题**：Phase 4.3.3 的 `_detach_typed()` 假设 Pydantic 验证后的 Model 均为新构造的独立对象，直接原地修改 `value.__dict__` 及嵌套 Model；若 Model 字段通过合法 `default_factory` 返回外部共享 Model，Core 会原地改写外部对象并导致跨 Invocation 污染。
- **处理方式**：随 Phase 4.3.4 / 4.3.5 彻底删除 `detach_validated()`、`_detach_typed()`、`own_value()` 与 `ValueContract.capture()`。Core 不再对业务对象进行验证、重建或原地修改。
- **回归验证**：在 [`test_native_data_model.py`](../../tests/test_native_data_model.py) 新增 `test_pydantic_default_factory_shared_model_is_never_rebuilt_or_mutated`，构造包含 `default_factory=lambda: external_shared`、自定义 `@field_validator`、`@computed_field`、`extra="allow"` 及额外共享 Model 的 `RequestModel`，验证全链路（Entry Operator、`OutputBinding`、`Condition`、`Context`、下游 Operator、`UserEventMapper`、`InvocationResult`）均保持严格对象身份一致（`is`），且 `req.__dict__`、`req.config`、`req.config.tags`、`req.items` 与 `external_shared` 均未被 Core 重建或修改。

---

## 3. Phase 4.3.4–4.3.6 各自完成情况

### Phase 4.3.4 — Data Ownership & Zero Defensive Copy

- **语义只读（零复制读取）**：
  - `executor/unit.py`：Entry 参数与 Continuation `(output, response)` 直接传参，移除 `materialize()`；`Suspension.request` 与 `SegmentSuspension.output` 直接传递，移除 `own_value()` 与 `inputs[0].capture()`；Stream `_reduce()` 直接将 `chunk` 交由 `on_chunk` 和 `reducer.add`，移除每 Chunk 捕获。
  - `executor/node.py`：`InputMapping`、`Aggregation` 返回值直接流转，移除 `capture_hook_value()`；仅保留 Map 输入 `isinstance(value, list)` 执行协议校验。
  - `runtime/result.py`：`SuspensionInfo` 直接持有 `id` 和 `request` 字段，移除 `materialize(self._request)`；`_ExitOutputs.__getitem__` 直接返回 `self._data.outputs[key]`，保留出口声明序只读 `Mapping` 语义。
  - `runtime/runtime.py`：`_entry_input()`、`_prepare_node()`、`_accept_responses()` 不再递归复制或校验业务值；`UserEventRecorder.map()` 直接以 `spec.payload` 构造 `UserEvent`。
- **必要框架结构隔离保留**：
  - `values.py::prepare_context()` 复制初始 Context 顶层 `dict`（不复制值），避免 Core 后续 `apply_context_patch` 修改调用方传入字典。
  - `runtime/runtime.py::Invocation.__init__()` 在 Full 级别 `InvocationCreated` 中仍对顶层 Context 做浅拷贝 `captured_context.copy()`，避免历史事件引用被后续 Patch 修改的活动顶层字典。
  - `runtime/runtime.py::_start_node()` 在无聚合的 Map 节点中对非空输入列表做浅层 `list(prepared)` 槽位副本（仅复制指针数组，不复制元素），确保单位完成后 `execution.inputs[index] = UNSET` 槽位释放绝不污染调用方原始列表、上游输出列表、并行分支或 Full Event 已发布的列表；有聚合的 Map 因不清空槽位，直接复用 `prepared`。
  - `runtime/result.py::Observation.boundary()` 保持浅层容器快照（`suspensions.copy()`、`outputs.copy()`、`errors.copy()`），确保控制操作返回的边界结果不受后续运行影响。

### Phase 4.3.5 — Contract & Type System Simplification

- **移除业务类型系统**：删除 `ValueContract`、`JsonValue`、`serialize_value`、`deserialize_value`、`_check_annotation`、`_field_tag`、`_check_model`、`_check_schema`、`_validation_input`、`_infer_contract`、`_match_annotation`、`_sequence_items`、`_require_compatible`、`_compatible`、`_typed_dict_values`、`_is_json_annotation`、`WorkflowIR._shared_input_edges`、`WorkflowIR.shares_validated_input`。
- **简化 `OperatorContract` 与 `WorkflowIR`**：
  - `OperatorContract(input=None, output=Any, chunk=None)` 仅表达调用协议（`accepts_input` 区分零参/单参，`chunk is not None` 区分流式）与原始 Python 类型注解元数据；`output=None` 规范化为 `type(None)`，单参 `None` 注解通过 `type(None)` 表达以与零参 `input=None` 区分。
  - `HandlerIR.inputs` 保存原始参数类型元数据元组（Entry 为 `()` 或 `(input_type,)`，Continuation 为 `(output_type, response_type)`）；`NodeIR` 以 `unit_output_type` / `output_type` 替代原 `unit_output_contract` / `output_contract`。
  - 允许无类型注解的 Operator、Continuation、`StreamReducer.finish`、`Aggregation`、`lambda` 正常编译执行（元数据默认 `Any`）；允许不同 Continuation 返回不同业务类型（合并为联合元数据或 `Any`，不再要求共享别名或显式共同契约）；仅挂起 Operator 无需显式 `OperatorContract` 即可编译；`callable_signature()` 在 `get_type_hints()` 因 `TYPE_CHECKING` 或未定义前向引用抛出 `NameError`/`TypeError`/`ValueError` 时降级保留原始注解字符串作为元数据，不再阻断执行。
- **保留全部执行协议**：图结构/ID/拓扑/循环编译、Entry 0/1 参、Continuation 2 参、显式 `OperatorContract` 与 Arity/Stream 一致性、Hook 同步非生成器与 Arity、`Condition` `bool` 协议、`OutputBinding` `ContextPatch | None` 协议、Map `list` 输入协议、Join 必须 `InputMapping`、流式 Operator 必须以流式 Handler 结束且不可 Suspend、Suspension 来源与目标校验、Response 批次原子性、Invocation Control Matrix、Retry/Timeout/FailurePolicy、Event 交付隔离全部保留。

### Phase 4.3.6 — Defensive Logic Audit & Cleanup

- 完整审查全部 29 个源码文件、依赖声明与测试（详清单见 §6）。
- **修复已知误拒绝**：`events.py::_check_sink_method()` 改用 `inspect.signature(method, follow_wrapped=False)`，消除 Phase 4.3.1 审查遗留的装饰器同步适配函数误拒绝问题。
- **清理过渡代码**：删除 `_event_recording.py::event_data()` 空透传包装；删除 `events.py::LoggingEventSink` 对 `typed_record()` 的依赖，改用原生对象 `%r` 直接记录（继续受 Sink 异常隔离保护）。
- **清理生产依赖**：`packages/autoagent-core/pyproject.toml` 的 `dependencies` 清零（移除 `pydantic` 与 `typing-extensions`）；在根 `pyproject.toml` `[dependency-groups] dev` 中显式声明 `pydantic>=2.11,<3`，并通过 `uv sync --all-packages` 更新 `uv.lock`。

---

## 4. 公开契约与 API 变化

| 变更项 | 旧契约（4.3.3 及以前） | 新契约（本次最终版） |
| --- | --- | --- |
| 顶层移除导出 | `ValueContract`、`JsonValue`、`serialize_value`、`deserialize_value` | 已从 `autoagent.core` 和 `__all__` 彻底移除 |
| `OperatorContract` | 字段为 `ValueContract \| None` / `ValueContract` | 字段为原始 Python 类型元数据：`input: Any = None`、`output: Any = Any`、`chunk: Any = None`，保留 `accepts_input` 属性 |
| `NodeIR` / `HandlerIR` | `unit_output_contract`、`output_contract`、`HandlerIR.inputs: tuple[ValueContract, ...]`、`WorkflowIR.shares_validated_input()` | `unit_output_type`、`output_type`、`HandlerIR.inputs: tuple[Any, ...]`；移除 `shares_validated_input()` |
| `SuspensionInfo` | 内部 `_request` + `request` 属性每次调用 `materialize()` | `id: SuspensionID`、`request: Any`（O(1) 原生只读引用） |
| `InvocationResult.outputs` | `__getitem__` 每次调用 `materialize()` | `__getitem__` O(1) 返回原生只读引用；保留声明序只读 `Mapping` 与独立边界快照 |
| 业务数据类型与校验 | 限于 JSON + data-only Pydantic + TypedDict；执行期递归校验并报错（`output_contract` / `chunk_contract` / 业务 `input_contract`） | 任意 Python 对象直接执行；不校验普通业务值、不推导上下游类型兼容；仅保留 Map 非 `list` (`input_contract`) 等执行协议错误 |
| 数据所有权 | Core 在入口/输出/Chunk/Result/Hook/Response 做深复制隔离 | 语义只读 + 提交后所有权转移；Core 不防御用户违反只读契约或提交后修改旧引用 |
| 运行时依赖 | `pydantic>=2.11,<3`、`typing-extensions>=4.12` | `dependencies = []`（零第三方运行时依赖） |

---

## 5. 已删除机制及完整代码清理清单

### 5.1 已删除符号与机制

| 类别 | 已删除符号 / 机制 | 原位置 |
| --- | --- | --- |
| 值捕获 / 深复制 / 解包 | `own_value`、`_own`、`detach_validated`、`_detach_typed`、`materialize`、`typed_record`、`model_values`、`_check_model_extras`、`_proxy_items` | `values.py` |
| 执行层序列化 | `JsonValue`、`serialize_value`、`deserialize_value` | `values.py`、`__init__.py` |
| 执行层类型系统 | `ValueContract`、`_SCALAR_TYPES`、`_JSON_TYPES`、`_validation_error`、`_check_annotation`、`_field_tag`、`_check_model`、`_check_schema`、`_validation_input` | `contract.py`、`__init__.py` |
| 静态兼容推导 | `_infer_contract`、`_match_annotation`、`_sequence_items`、`_require_compatible`、`_compatible`、`_typed_dict_values`、`_is_json_annotation`、`_JSON_ANNOTATIONS`、`_JSON_SCALARS`、`_NO_EXTRA_ITEMS` | `compiler/compiler.py` |
| IR 兼容缓存 | `WorkflowIR._shared_input_edges`、`WorkflowIR.shares_validated_input`、`NodeIR.unit_output_contract`、`NodeIR.output_contract` | `compiler/ir.py` |
| 执行路径捕获 / 复制 | `prepare_map` 逐项捕获、`contract.capture` / `capture_hook_value`、`chunk.capture`、`handler.inputs[1].capture`、`InvocationCreated` 对 list 的冗余复制、`InputMapped` 对 list 的冗余复制 | `executor/node.py`、`executor/unit.py`、`runtime/runtime.py` |
| 历史过渡包装 | `event_data()` 空透传函数、`LoggingEventSink` 中的 `typed_record()` | `_event_recording.py`、`events.py` |
| 运行时第三方依赖 | `pydantic`、`typing-extensions` | `packages/autoagent-core/pyproject.toml` |

### 5.2 全局残留引用审计结果

在提交 `f46ae4f` 上对 `packages/autoagent-core/src/` 执行全局正则搜索：

- 搜索集合：`_FrozenModel|_FrozenList|_OwnedMap|_contains_model|def freeze|freeze\(|_freeze\(|_unpack\(|_MappingEdit|_ListEdit|edit_context|commit_context|context_changes|ValueContract|JsonValue|serialize_value|deserialize_value|own_value|detach_validated|_detach_typed|materialize|typed_record|model_values|_check_model_extras|_check_annotation|_check_model|_check_schema|_validation_input|_compatible|shares_validated_input|_shared_input_edges|event_data|pydantic|typing_extensions`
- **结果**：`packages/autoagent-core/src/` **0 处命中**。
- `packages/autoagent-core/tests/` 对内部废弃符号（`_Frozen*`、`_OwnedMap`、`_MappingEdit`、`_ListEdit`、`own_value`、`detach_validated`、`_detach_typed`、`materialize`、`typed_record`、`shares_validated_input`、`event_data`）搜索：**0 处命中**。
- **跨包影响检查**：当前 monorepo 仅包含 `packages/autoagent-core` 单一 workspace 包（根目录 `tests/` 仅含 `.gitkeep`），无跨包调用受影响。

---

## 6. 全 Core 防御性逻辑审查清单（Phase 4.3.6）

分类说明：**[1]** 执行正确性必需；**[2]** 执行协议必需；**[3]** 合理低成本构造期诊断；**[4]** 纯误用防御；**[5]** 重复/死代码；**[6]** 已被新设计替代。

| 模块 | 位置与检查 / 机制 | 分类 | 处置 | 理由 / 备注 |
| --- | --- | --- | --- | --- |
| `values.py` | `own_value` / `_detach_typed` / `materialize` / `typed_record` / `serialize_value` / `deserialize_value` | [6] | **已删除** | 由原生对象与语义只读/所有权转移替代 |
| `values.py` | `prepare_context()` 顶层 `Mapping` 校验、顶层 `str` key 校验及顶层浅拷贝 | [1][2] | **保留** | Live Context 原地增删改必须隔离调用方顶层 `dict`；保持 `str` key 契约 |
| `values.py` | `prepare_context_patch()` 完整遍历校验 `set`/`delete` 冲突与类型后再提交 | [1][2] | **保留** | 保证 `ContextPatch` 原子提交协议，拒绝部分提交 |
| `contract.py` | `ValueContract` 及 `_check_annotation`/`_check_model`/`_check_schema`/`_validation_input` | [6] | **已删除** | 执行与序列化解耦，不再重建类型系统 |
| `contract.py` | `callable_signature()` `callable` 与 `inspect.signature` 校验；`get_type_hints` 失败降级保留原始注解 | [2][3] | **保留并简化** | 仅校验可调用与参数形状，不再因未解析前向引用阻断执行 |
| `workflow.py` | `Map.max_concurrency`、`TimeoutPolicy.seconds`、`RetryPolicy` 参数构造期校验（精确排 `bool`） | [3] | **保留** | 一次性构造期低成本诊断，避免非法超时/重试/并发进入运行期 |
| `compiler/compiler.py` | `_compatible` / `_is_json_annotation` / `_sequence_items` / `_infer_contract` / `_match_annotation` | [6] | **已删除** | 取消业务类型兼容推导与强制注解要求 |
| `compiler/compiler.py` | 图结构/ID/重复边/可达性/FailurePolicy/Join `InputMapping`/Arity/Stream 匹配/Hook 同步与 Arity/`Condition` `bool`/`OutputBinding` `ContextPatch \| None` | [2][3] | **保留** | 静态图拓扑与执行调用协议必需；遇到未解析前向引用字符串时不误拒绝 |
| `compiler/graph.py` | 可约循环分析、支配区间、非 Header 入口、多 Back Edge、静态控制冲突检测 | [1][2] | **保留** | 调度拓扑与循环语义正确性核心 |
| `compiler/ir.py` | `_shared_input_edges` / `shares_validated_input()` | [6] | **已删除** | 直接边全量零复制直传，无需按类型相等特判 |
| `compiler/ir.py` | 不可变 `WorkflowIR` 索引 `MappingProxyType` | [1] | **保留** | 跨多 Invocation 共享 IR 防止内部结构被意外改写 |
| `executor/hooks.py` | `call_hook()` 检查同步 Hook 未返回 awaitable/generator 并主动 `close()` | [2] | **保留** | 强制同步 Hook 边界并防止未 await 协程产生 `RuntimeWarning` |
| `executor/node.py` | `prepare_input()` Map `isinstance(value, list)` 校验；移除业务值 `capture_hook_value` | [2] / [6] | **保留协议 / 删除业务捕获** | Map 输入为 `list` 属执行协议；业务值直接透传 |
| `executor/unit.py` | `_invoke()` 精确内置类型快路径后检查未声明 awaitable/generator 并关闭 | [2] | **保留** | 防止同步非流式 Operator 静默返回未执行的协程/生成器 |
| `executor/unit.py` | `_accept_suspension()` 校验 `_origin is api` 与已声明 `continuation` 目标 | [2] | **保留** | Suspension 来源与目标执行协议必需 |
| `executor/unit.py` | `_close_stream()` / `cancel_tasks()` 异常与取消清理 | [1] | **保留** | 协作式取消与流关闭正确性必需 |
| `suspension.py` | `_SlotAccess.check_owner()` 与 `RuntimeAPI.current()/suspend()` 校验任务归属及非流式限制 | [1][2] | **保留** | 阻止过期 Segment、跨派生 Task 及流式段内非法挂起 |
| `runtime/state.py` | `RuntimeState.context` 顶层 `MappingProxyType`、`consumers` 引用计数与 Scope 回收 | [1][2] | **保留** | 防止直接修改 Live Context 顶层容器；保证消费者驱动释放 |
| `runtime/runtime.py` | `_admit()` Control Matrix + owning loop 校验；`_accept_responses()` 迭代后二次检查状态与目标 | [1][2] | **保留** | 控制矩阵与自定义 `Mapping` 重入下的批次原子性必需 |
| `runtime/runtime.py` | `_start_node()` 无聚合 Map 浅复制 `list(prepared)` | [1] | **保留（精简）** | 仅在无聚合会清空槽位时做顶层列表浅拷贝，避免污染原始/已发布列表 |
| `runtime/runtime.py` | `_entry_input()` 零参拒绝输入与 Map `list` 检查 | [2] | **保留** | 执行协议必需 |
| `runtime/result.py` | `Observation.boundary()` 浅拷贝 `suspensions`/`outputs`/`errors`；`_ExitOutputs` 声明序只读视图 | [1][2] | **保留（去 `materialize`）** | 保证稳定边界快照与声明序只读公开视图 |
| `events.py` | `_check_sink_method()` 改为 `follow_wrapped=False` | [4]→[2] | **已修复** | 保留签名检查但不再误拒绝 `@functools.wraps` 装饰器适配函数 |
| `events.py` | `LoggingEventSink` 移除 `typed_record()` | [6] | **已删除** | 直接使用 `%r` 记录原生对象，受 Sink 异常隔离保护 |
| `_event_recording.py` | `event_data()` 空包装 | [5] | **已删除** | Phase 4.3.3 遗留的恒等函数，无任何作用 |
| `_event_recording.py` | `exception_message()` 与 `event_error()`（清洗非 `str` `ErrorInfo.code`） | [1][4] | **暂保留（待确认）** | 仅在冷异常路径运行且有专项测试保护（防止损坏 `__str__` 吞掉内核缺陷）；`event_error` 是否继续清洗非 `str` `code` 建议交 Owner 确认（见 §11） |
| `_user_event_recording.py` | `UserEventSpec` 类型检查与非空 `str` `kind` 检查（`str.__str__`）；移除 `own_value(value)` | [2] / [6] | **保留协议 / 删除值捕获** | `kind` 非空字符串属 UserEvent 协议；业务 `payload` 直接零复制传递 |
| `scheduler/*` | `dag.py`、`loop.py`、`quiescence.py`、`overlay.py`、`models.py` | [1] | **全部保留** | 纯图调度、Scope 隔离与停滞检测，无业务数据防御逻辑 |

---

## 7. 仍保留的检查、复制、包装及其必要性

1. **顶层 Context 浅拷贝**（`prepare_context()` 与 `InvocationCreated` Full Event 的 `captured_context.copy()`）：Live Context 会被 `OutputBinding` 原地 `update`/`del`，必须隔离调用方顶层字典与历史 `InvocationCreated` 事件快照；业务子值完全共享，不深拷贝。
2. **无聚合 Map 的顶层列表浅拷贝**（`_start_node()` 中 `list(prepared) if node.definition.map.aggregate is None else prepared`）：无聚合 Map 在每个 Unit 完成或挂起释放后会原地写入 `execution.inputs[index] = UNSET` 以实现消费者驱动释放，顶层列表浅拷贝（C 级指针数组拷贝，无元素复制）确保绝不修改调用方列表、上游输出列表、并行分支列表或 Full Event 已发布列表。
3. **稳定边界容器浅拷贝**（`Observation.boundary()` 中的 `suspensions.copy()`、`outputs.copy()`、`errors.copy()`）：保证 `run()`/`pause()`/`resume()` 返回的 `InvocationResult` 快照不会随后续运行发生变化。
4. **结构性只读视图 `MappingProxyType` / `_ExitOutputs`**：用于 `RuntimeState.context`、`InputMappingContext.incoming`、`InvocationState.suspensions`、`RuntimeEvent.payload`、`WorkflowIR` 索引及 `InvocationResult.outputs`（保持结构出口声明顺序），属于框架结构保护，不递归包装任何业务值。
5. **执行协议校验**：图拓扑、Callable 签名/同步性、Map `list`、`Condition` `bool`、`OutputBinding` `ContextPatch | None`、Patch 原子性、`Suspension` 来源与目标、`Response` 批次原子性、Control Matrix、owning event loop、`UserEventSpec.kind` 非空字符串。

---

## 8. 源码及依赖变化

### 8.1 源码规模演进（`packages/autoagent-core/src`）

| 版本 | 提交 SHA | 文件数 | 总行数 | 相对前一阶段 | 相对 Phase 4.3.1 |
| --- | --- | ---: | ---: | ---: | ---: |
| Phase 4.3.1（原验收基线） | `1c573ae` | 29 | 7,180 | — | — |
| Phase 4.3.2（Live Context 修复版） | `54b8926` | 29 | 7,087 | -93 | -93 (-1.3%) |
| Phase 4.3.3（Native Data Model） | `f80908b` | 29 | 7,060 | -27 | -120 (-1.7%) |
| **Core Simplification（本次最终版）** | `f46ae4f` | **29** | **6,289** | **-771 (-10.9%)** | **-891 (-12.4%)** |

本次在 `packages/autoagent-core/src` 修改 14 个文件，`+212 / -983`（净减少 771 行），主要精简集中在：
- `contract.py`：354 → 64 行（-290 行）
- `values.py`：329 → 57 行（-272 行）
- `compiler/compiler.py`：568 → 351 行（-217 行）
- `executor/node.py`：120 → 74 行（-46 行）
- `compiler/ir.py`：175 → 159 行（-16 行）

### 8.2 依赖与 Lockfile 变化

- [`packages/autoagent-core/pyproject.toml`](../../pyproject.toml)：`dependencies` 由 `["pydantic>=2.11,<3", "typing-extensions>=4.12"]` 精简为 `[]`（零运行时第三方依赖）。
- 根目录 [`pyproject.toml`](../../../../pyproject.toml)：在 `[dependency-groups] dev` 中新增 `"pydantic>=2.11,<3"`，用于测试套件中的 Pydantic 互操作回归测试；`uv.lock` 已通过 `uv sync --all-packages` 同步更新。

---

## 9. 测试迁移及实际验证结果

### 9.1 测试迁移分类清单

所有旧测试均按“废弃契约调整 vs 有效运行行为保留”逐项核对，未通过删除有效行为测试换取通过：

| 测试文件 | 迁移原因与内容 | 保留的有效行为覆盖 |
| --- | --- | --- |
| `test_contract.py` | 替换原 `ValueContract` 校验/序列化测试；新增移除导出验证、`OperatorContract` 元数据与 Arity/Stream 协议测试、Pydantic 复杂注解元数据保留（`importorskip`）、运行时执行协议测试、装饰器 `EventSink` 适配器测试 | 全部调用协议与运行时协议检查 |
| `test_values.py` | 替换原 `serialize_value`/`deserialize_value` 拒绝非 JSON 类型测试；新增 15 类任意 Python 对象（`tuple`/`set`/`bytes`/`Decimal`/`datetime`/`UUID`/`Enum`/`dataclass`/自定义类/非 `str` dict key/`inf`/`nan`/循环引用/`lambda`）原生身份传递测试，保留 `Context` 顶层 `Mapping` 与 `str` key 校验 | Context 顶层映射与字符串键协议 |
| `test_native_data_model.py` | 更新覆盖 Phase 4.3.3 遗留回归（`default_factory` 共享外部 Model 零重建/零修改）、并行分支+无聚合 Map 槽位释放不污染原列表与 Full Event、Stream Chunk 身份与 Retry Reducer 状态隔离、Suspension/Boundary 快照独立性、消费者驱动释放与 `LoggingEventSink` 自定义对象日志、Aggregation 身份传递 | 全部原生所有权与隔离不变量 |
| `test_context.py` | 移除对嵌套初始 Context 外部修改的防御断言（保留顶层 dict 隔离）；从非法 Patch 用例中移除现已合法的 `model_in_set`/`nan_in_set`（保留全部 13 类非法 Patch 原子拒绝）；将循环引用 Context/Patch 断言更新为合法执行；为 `DynamicDict` 补齐 `__getitem__`（因 Core 不再递归转换 `MappingProxyType`） | Live Context 实时可见性、13 类非法 Patch 确定性原子拒绝、动态 Mapping 与共享引用 |
| `test_compiler.py` | 将“缺失注解报错 / 共同输出类型推导 / 直接边不兼容拒绝”迁移为验证无注解默认 `Any` 元数据、多终态返回注解自动合并、直接边跨注解直传与元数据保留；保留 Arity 不匹配、Hook 同步/返回类型、Loop 拓扑等全部编译校验 | 全部拓扑、循环、Arity、Hook 与 Stream 编译协议 |
| `test_execution.py` | 将 `output_contract` 不可重试失败用例迁移为 `operator_contract`（未声明协程返回）；将 Pydantic Retry 隔离与并行 Map 测试更新为语义只读不原地改写并验证身份共享；将未解析前向引用测试更新为验证可编译执行并保留原始字符串元数据；`pydantic` 用例加 `importorskip` | Retry 固定输入、不可重试契约失败分类、并行 Map 独立调度 |
| `test_events.py` | `InvocationCreated` 改为验证顶层外部修改隔离（不再测试提交后修改嵌套子对象）；`input_contract` 失败改用 Map 非 `list` 输入触发；移除 `output_contract` 分支；`Aggregated` 测试移除提交后外部修改并验证身份共享 | 全 24 种 Event、三级记录、Hook 失败归属与顺序 |
| `test_user_events.py` | 移除 `cycle`/`nan` payload 拒绝（验证现已作为合法原生 payload 透传），保留非 `UserEventSpec` 与空白 `kind` 隔离；原子批次拒绝改由未知 Suspension ID 触发；移除 `chunk_contract` 分支；异常传播测试改为在 Mapper / Recorder 注入 `CancelledError` 与 `RuntimeError` | UserEvent 6 阶段映射、原子批次唤醒、异常隔离与内核缺陷传播 |
| `test_stream.py` | 移除 `chunk_contract` 与 `output_contract` 拒绝测试，新增 Reducer 返回任意对象（`asyncio.Event`）并正确关闭流测试；`Chunk`/`Accumulator` 改用标准库 `@dataclass`；Retry 测试遵守语义只读并验证每次 Attempt 独立可写 Reducer State | 同步/异步流一致性、取消清理、Retry 新状态、流式 Continuation |
| `test_suspension.py` | 移除业务类型 `output`/`request` 拒绝与读取后原地修改断言（保留目标/来源/过期/无续体拒绝、结构映射只读、帧局部变量释放）；超预算测试改以 monkeypatch `_accept_suspension` 与 `output_binding` 验证预算外结算；批量原子拒绝保留空批次/未知 ID | 挂起/恢复协议、Segment Pause、预算累计、并发竞争 |
| `test_interaction.py` / `test_invocation.py` / `test_workflow.py` / `test_retention.py` | 移除提交后外部修改旧引用断言及直接边业务类型不兼容拒绝断言；`test_retention.py` 将 `Payload` 改为标准库 `@dataclass` 以消除对 `pydantic` 的硬依赖 | Watch、Respond/Resume 原子竞争、零参控制节点、消费者驱动内存释放 |

### 9.2 实际验证结果

全部验证在提交 `f46ae4fb8260ca735f7ac2401241d32d4ef2053c`（格式化后与源码树完全一致）上实测执行：

| 验证命令 | 结果 |
| --- | --- |
| `uv run pytest packages/autoagent-core/tests` | **664 passed**（3.45s–3.50s，0 skipped，含全部 Pydantic 互操作测试） |
| `uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests` | **659 passed, 5 skipped**（3.31s，验证零第三方运行时依赖；5 个 Pydantic 专项互操作测试按预期 `importorskip`） |
| `uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio --with pydantic pytest packages/autoagent-core/tests` | **664 passed**（3.53s，0 skipped） |
| `uv run pytest`（Workspace 全量） | **664 passed**（3.43s） |
| `uv run ruff check .` | **All checks passed!** |
| `uv run ruff format --check packages/autoagent-core/src packages/autoagent-core/tests packages/autoagent-core/benchmarks/core-simplification` | **48 files already formatted**（注：全仓 `ruff format --check .` 会报告 4 份历史只读文档中的 Markdown 代码块未格式化，未触碰） |
| `uv build --package autoagent-core` | 成功构建 `autoagent_core-0.1.0.tar.gz` 与 `autoagent_core-0.1.0-py3-none-any.whl` |

---

## 10. Benchmark 原始数据与分析

### 10.1 测试环境与方法

- **运行环境**：Linux x86_64，CPython `3.12.16`，逻辑 CPU 核数：`4`（同一 `.venv` 与同一 Python/Pydantic 版本，通过独立子进程 `PYTHONPATH` 切换 4 个版本的 `packages/autoagent-core/src`）。
- **测量规范**：每项工作负载先执行 1 次预热，再在不开启 `tracemalloc` 的状态下执行 5 次正式计时并取中位数（消除 `tracemalloc` 对真实执行耗时的畸变）；随后单独执行 1 次 `tracemalloc` 采样以获取峰值分配与 GC 后驻存；同时记录整进程峰值 RSS 及 2,000 轮循环 `weakref` 驻存检查。
- **脚本与原始 JSON**：
  - [`run_simplification_bench.py`](../../benchmarks/core-simplification/run_simplification_bench.py)
  - [`baseline-4.3.1-1c573ae.json`](../../benchmarks/core-simplification/baseline-4.3.1-1c573ae.json)（SHA `1c573ae`，`src` 树 `4c446db`）
  - [`baseline-4.3.2-54b8926.json`](../../benchmarks/core-simplification/baseline-4.3.2-54b8926.json)（SHA `54b8926`，`src` 树 `f61026a`）
  - [`baseline-4.3.3-f80908b.json`](../../benchmarks/core-simplification/baseline-4.3.3-f80908b.json)（SHA `f80908b`，`src` 树 `3395a18`）
  - [`candidate-simplification-f46ae4f.json`](../../benchmarks/core-simplification/candidate-simplification-f46ae4f.json)（SHA `f46ae4f`，`src` 树 `fd3f2a3`）

### 10.2 契约差异与局限性披露

- **基线契约差异**：
  1. **Phase 4.3.1 → 4.3.2+**：`OutputBinding` 由原地编辑代理改为返回 `ContextPatch`，基准脚本按 `hasattr(core, "ContextPatch")` 在两处 Context 写入场景自动选用对应合法写法，业务效果完全等价。
  2. **Phase 4.3.3 已知缺陷披露**：Phase 4.3.3 在 `nested_dto_10k`、`stream_model_100k` 等 Pydantic 场景中存在 `_detach_typed()` 原地改写 `__dict__` 的隔离缺陷（见 §2）；其相对 4.3.2 的部分 DTO 加速包含该不完全隔离路径的影响，不应直接视为等价收益。
  3. **Phase 4.3.4–4.3.5 契约变化**：终版消除了防御性深复制、执行期业务类型/Schema 校验与物理只读包装；Benchmark 全部使用遵守新旧双契约的合法不修改业务代码，因此终版的巨大加速来自**架构级契约简化**（从“每次跨边界深拷贝+递归验证”转为“语义只读直接引用”），而非同契约下的微优化。

### 10.3 四基线完整对照表（33 项工作负载）

| 工作负载 | 模式 | 4.3.1 (ms) | 4.3.2 (ms) | 4.3.3 (ms) | Simplification (ms) | vs 4.3.1 | vs 4.3.3 | 峰值内存 4.3.1→终版 (MiB) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `scalar_chain_2k` | `off` | 70.00 | 68.17 | 68.32 | 64.43 | 1.09x (-8.0%) | 1.06x (-5.7%) | 0.12 → 0.12 |
| `scalar_chain_2k` | `basic` | 96.28 | 95.35 | 95.47 | 90.90 | 1.06x (-5.6%) | 1.05x (-4.8%) | 0.12 → 0.12 |
| `scalar_chain_2k` | `standard` | 116.96 | 115.91 | 120.21 | 112.10 | 1.04x (-4.2%) | 1.07x (-6.7%) | 0.12 → 0.12 |
| `scalar_chain_2k` | `full` | 119.94 | 116.58 | 125.04 | 111.79 | 1.07x (-6.8%) | 1.12x (-10.6%) | 0.12 → 0.12 |
| `structured_chain_2k` | `off` | 137.64 | 135.03 | 119.72 | 74.48 | 1.85x (-45.9%) | 1.61x (-37.8%) | 0.24 → 0.12 |
| `structured_chain_2k` | `full` | 196.57 | 194.40 | 184.55 | 132.08 | 1.49x (-32.8%) | 1.40x (-28.4%) | 0.24 → 0.12 |
| `large_object_chain_100` | `off` | 540.29 | 558.63 | 259.97 | 3.51 | **153.93x (-99.4%)** | **74.07x (-98.6%)** | 1.15 → 0.04 |
| `large_object_chain_100` | `full` | 554.07 | 565.94 | 253.71 | 6.11 | **90.66x (-98.9%)** | **41.51x (-97.6%)** | 1.15 → 0.05 |
| `large_object_fanout_32` | `off` | 124.71 | 128.66 | 42.05 | 0.90 | **138.65x (-99.3%)** | **46.75x (-97.9%)** | 2.03 → 0.08 |
| `large_object_fanout_32` | `full` | 124.83 | 129.95 | 42.81 | 1.50 | **83.14x (-98.8%)** | **28.52x (-96.5%)** | 2.03 → 0.09 |
| `map_1k` | `off` | 15.04 | 15.08 | 9.86 | 1.59 | **9.46x (-89.4%)** | 6.20x (-83.9%) | 0.58 → 0.32 |
| `map_10k` | `off` | 144.41 | 144.18 | 92.48 | 10.42 | **13.86x (-92.8%)** | 8.88x (-88.7%) | 4.44 → 2.35 |
| `map_10k` | `basic` | 145.11 | 143.99 | 91.82 | 10.52 | **13.79x (-92.7%)** | 8.73x (-88.5%) | 4.45 → 2.35 |
| `map_10k` | `standard` | 218.02 | 212.55 | 161.15 | 63.27 | 3.45x (-71.0%) | 2.55x (-60.7%) | 4.47 → 2.38 |
| `map_10k` | `full` | 213.92 | 212.27 | 161.77 | 62.29 | 3.43x (-70.9%) | 2.60x (-61.5%) | 4.47 → 2.38 |
| `map_100k` | `off` | 1596.48 | 1586.71 | 979.76 | 149.22 | **10.70x (-90.7%)** | 6.57x (-84.8%) | 42.86 → 22.26 |
| `map_aggregate_10k` | `off` | 148.14 | 149.27 | 95.00 | 10.76 | **13.77x (-92.7%)** | 8.83x (-88.7%) | 8.12 → 2.32 |
| `stream_dict_100k` | `off` | 327.93 | 336.84 | 253.57 | 81.65 | **4.02x (-75.1%)** | 3.11x (-67.8%) | 0.02 → 0.02 |
| `stream_model_100k` | `off` | 1122.93 | 1167.42 | 645.40 | 143.90 | **7.80x (-87.2%)** | 4.49x (-77.7%) | 0.03 → 0.02 |
| `nested_dto_10k` | `off` | 846.01 | 845.51 | 425.49 | 43.86 | **19.29x (-94.8%)** | 9.70x (-89.7%) | 15.74 → 12.33 |
| `nested_dto_10k` | `full` | 940.70 | 941.78 | 529.39 | 100.29 | **9.38x (-89.3%)** | 5.28x (-81.1%) | 15.77 → 12.36 |
| `repeated_references_dag` | `off` | 15.37 | 15.30 | 14.28 | 8.22 | 1.87x (-46.5%) | 1.74x (-42.4%) | 0.21 → 0.06 |
| `context_small_patch_200` | `off` | 10.88 | 10.28 | 9.89 | 8.35 | 1.30x (-23.3%) | 1.18x (-15.6%) | 0.13 → 0.07 |
| `context_small_patch_200` | `full` | 17.34 | 16.62 | 15.88 | 14.38 | 1.21x (-17.1%) | 1.10x (-9.5%) | 0.13 → 0.07 |
| `context_large_value_write` | `off` | 347.74 | 401.84 | 436.09 | 21.33 | **16.30x (-93.9%)** | **20.44x (-95.1%)** | 4.82 → 2.44 |
| `context_large_value_write` | `full` | 347.82 | 404.02 | 439.19 | 21.90 | **15.88x (-93.7%)** | **20.05x (-95.0%)** | 4.82 → 2.44 |
| `retry_suspend_respond_500` | `off` | 66.02 | 65.26 | 58.69 | 47.27 | 1.40x (-28.4%) | 1.24x (-19.5%) | 0.12 → 0.06 |
| `retry_suspend_respond_500` | `standard` | 116.92 | 112.65 | 104.70 | 89.06 | 1.31x (-23.8%) | 1.18x (-14.9%) | 0.12 → 0.07 |
| `result_and_event_read_100` | `off` | 843.46 | 1003.45 | 341.37 | 4.22 | **199.78x (-99.5%)** | **80.86x (-98.8%)** | 2.03 → 0.08 |
| `result_and_event_read_100` | `full` | 847.18 | 900.38 | 346.83 | 7.34 | **115.46x (-99.1%)** | **47.27x (-97.9%)** | 2.03 → 0.09 |
| `user_event_mapper_map_10k` | `user+off` | 204.02 | 202.34 | 148.75 | 58.32 | 3.50x (-71.4%) | 2.55x (-60.8%) | 4.00 → 2.38 |
| `user_event_mapper_map_10k` | `user+standard` | 289.28 | 283.27 | 226.52 | 113.73 | 2.54x (-60.7%) | 1.99x (-49.8%) | 4.01 → 2.41 |
| `long_loop_2k` | `off` | 195.24 | 192.90 | 183.48 | 167.54 | 1.17x (-14.2%) | 1.10x (-8.7%) | 0.23 → 0.12 |

### 10.4 综合汇总与内存 / 驻存分析

- **总体耗时变化**：**33/33 项工作负载全部提速**。
  - 对比 Phase 4.3.1：相对耗时中位数变化 **-75.10%**（中位加速约 4.0x）。
  - 对比 Phase 4.3.2：相对耗时中位数变化 **-75.76%**。
  - 对比 Phase 4.3.3：相对耗时中位数变化 **-67.80%**。
- **重点场景表现**：
  - 大业务对象跨 100 节点直传（`large_object_chain_100`）：`540.29 ms → 3.51 ms`（**153.9x**），`tracemalloc` 峰值 `1.15 MiB → 0.04 MiB`（-96.5%），吞吐从 `185` 升至 `28,490 nodes/s`。
  - 同一大对象 32 路并行扇出（`large_object_fanout_32`）：`124.71 ms → 0.90 ms`（**138.7x**），峰值分配 `2.03 MiB → 0.08 MiB`。
  - Result / Event 读取（`result_and_event_read_100`）：`off` `843.46 ms → 4.22 ms`（**199.8x**），`full` `847.18 ms → 7.34 ms`（**115.5x**），彻底消除每次访问 `result.outputs` 触发的 `materialize()` 递归拷贝。
  - 大型 Output 写入 Context（`context_large_value_write`）：`347.74 ms → 21.33 ms`（**16.3x**），较 4.3.3 的 `436.09 ms` 提速 **20.4x**（同时消除了 4.3.2/4.3.3 的 R1-safe `memo` 遍历成本）。
  - 100K Map（`map_100k`）：`1596.48 ms → 149.22 ms`（**10.7x**，吞吐 `670,151 units/s`），峰值分配由 `42.86 MiB` 降至 `22.26 MiB`（-48.1%）。
  - 100K Stream（`stream_dict_100k` / `stream_model_100k`）：分别提速 **4.02x** 与 **7.80x**（Model 吞吐从 `89K` 升至 `695K chunks/s`）。
  - 10K 嵌套 Pydantic DTO（`nested_dto_10k/off`）：`846.01 ms → 43.86 ms`（**19.3x**）。
- **整进程峰值 RSS**：`203.62 MiB (4.3.1)` → `203.47 MiB (4.3.2)` → `166.73 MiB (4.3.3)` → **`141.97 MiB`（终版，-61.65 MiB / -30.3%）**。
- **长期 Invocation 驻存验证（2,000 轮循环，每轮 4 KB `RetentionBox`）**：
  - 到达 `exit` 时历史 1,999 个对象存活数：`0`（四版本一致）。
  - 释放 `InvocationResult` 后存活数：`0`。
  - `tracemalloc` 峰值：`304,831 B`（较 4.3.1–4.3.3 的 `314,071–314,175 B` 进一步降低），GC 后驻存 `176,766 B`（无内存泄漏）。

### 10.5 复现命令

```bash
uv run python packages/autoagent-core/benchmarks/core-simplification/run_simplification_bench.py \
  --label simplification \
  --sha "$(git rev-parse HEAD)" \
  --src-tree "$(git rev-parse HEAD:packages/autoagent-core/src)" \
  --output packages/autoagent-core/benchmarks/core-simplification/candidate-repro.json
```

---

## 11. 未解决问题、未验证事项及待负责人确认的设计细节

### 11.1 待负责人确认项

1. **`_event_recording.py::event_error()` 对非 `str` `ErrorInfo.code` 的清洗**：当前 `ExecutionFailure` 会透传用户异常的 `.code` 属性（可为任意对象），而 `event_error()` 在写入 `RuntimeEvent` / `UserEvent` 时会将非 `str` 的 `code` 替换为 `None`（有专项测试 `test_events.py::test_runtime_event_clears_non_string_error_code`）。在不再要求事件载荷严格 JSON 化的前提下，是否保留该清洗以保证事件 `ErrorInfo.code: str | None` 字段类型一致，还是改为在 `ExecutionFailure.__init__` 统一过滤，交由负责人确认。
2. **`OperatorContract` 字段约定与命名**：当前保留 `OperatorContract(input=None, output=Any, chunk=None)` 作为轻量调用协议与类型元数据容器（`input=None` 表示零参，`type(None)` 表示显式单参 `None`）。如未来希望更显式地区分“零参”与“参数注解”，或改名为 `OperatorMetadata`，建议在 Review 时确认。
3. **`packages/autoagent-core/README.md` 同步更新**：遵照 `AGENTS.md` 规范本次未修改 `README.md`，但旧 README 仍包含 `ValueContract`、`serialize_value` 与 DTO 限制示例；建议在本次验收通过后由负责人或后续文档维护统一精简更新。

### 11.2 未验证事项与局限

- 当前 monorepo 中尚无其他业务包依赖 `autoagent-core`，因此未执行跨包集成测试。
- 全仓 `uv run ruff format --check .` 仅因 4 份历史只读文档（`DESIGN.md`、`PHASE4.2.md`、`PHASE4.3.1.md`、`PHASE3.1-SEMANTICS-REVIEW.md`）中的 Markdown 代码块未通过，Python 源码、测试与新增脚本全部通过格式检查。

---

## 12. 与后续 Recovery（Phase 4.4）的衔接事项

1. **类型元数据入口已就绪**：正式 Phase 4.4 可直接通过 `WorkflowIR.node(node_id)` 读取 `node.contract.input`、`node.contract.output`、`node.contract.chunk`、`node.unit_output_type`、`node.output_type`、`node.entry.inputs` 及 `node.continuations[name].inputs` 获取原始 Python 类型注解，按需驱动 Codec / 反序列化重建，而无需恢复任何执行层 `ValueContract`。
2. **Live Context & Atomic Patch 适配**：正式 Recovery 只需持久化当前 Live Context 顶层映射（或增量记录 `OutputBinding` 实际提交的 `sets` / `deleted` Patch），无需历史 Context 版本或 COW 树。
3. **编码失败与执行解耦**：正式 Phase 4.4 引入 Codec 时，对于普通执行合法但不可序列化的对象（如自定义类、闭包、循环引用等），应在 Checkpoint / 记录编码边界明确报告序列化失败，绝不反过来限制未开启持久化或普通内存执行路径。
4. **独立原型未受影响**：旧基线 Phase 4.4.0 原型工作区（`core-recovery-prototype`）保持完全未触碰；待本次 Core Simplification 验收合入后，正式 Phase 4.4 再基于新数据模型重新核对最小状态与复测选型。

---

## 13. Review Fix 记录（依据 `CORE-SIMPLIFICATION-REVIEW-FIX.md`）

| 项目 | 值 |
| --- | --- |
| 审查依据 | [`CORE-SIMPLIFICATION-REVIEW-FIX.md`](../reviews/CORE-SIMPLIFICATION-REVIEW-FIX.md)（基线 `88303d9`） |
| Review Fix 代码提交 SHA | `f4d47bf8b98b3c00aa209ca3c393375f827ab3ef`（`src` 树 `cd63a6e`） |
| 源码总行数（`packages/autoagent-core/src`） | **6,285 行**（29 文件；相对 `f46ae4f` 净 `-4` 行，相对 4.3.1 累计 `-895` 行 / `-12.5%`） |
| 复测 Benchmark 脚本与数据 | [`run_simplification_bench_v2.py`](../../benchmarks/core-simplification/run_simplification_bench_v2.py)、`v2-*.json`（历史脚本及原 4 份 JSON 完整保留未覆盖） |

### 13.1 逐项修复内容

1. **R1（已撤销）**：严格遵循文档澄清，不增加任何针对 Live Context、动态 Mapping 或 Event 业务对象的递归扫描、复制、冻结或序列化机制。
2. **R2（调用协议与业务类型元数据解耦）**：
   - [`contract.py`](../../src/autoagent/core/contract.py)：以 `inspect_callable()`（仅检查可调用与签名）和 `resolve_annotation()`（按单个注解独立解析，`None → type(None)`，字符串前向引用通过单字段 `get_type_hints` 独立求值并在解析失败时保留原始字符串）替代原整体 `callable_signature()`，彻底消除“一个未解析业务参数导致可解析 Stream 返回注解失效”或“未规范化 `None` 参数注解被误判为零参”的问题。
   - [`compiler/ir.py`](../../src/autoagent/core/compiler/ir.py)：为 `NodeIR` 新增 `accepts_input`（`bool(self.entry.inputs)`）与 `is_streaming`（源自 `HandlerIR.stream_kind`），均严格由实际签名/生成器协议推导，不再依赖 `OperatorContract.input is not None` 或 `chunk is not None`；`WorkflowIR.control_edges` 同步改为读取 `nodes[edge.target].accepts_input`。
   - [`compiler/compiler.py`](../../src/autoagent/core/compiler/compiler.py) 与 [`runtime/runtime.py`](../../src/autoagent/core/runtime/runtime.py)：`_operator()`、`_handler()`、`compile()`、`_entry_input()`、`_prepare_node()` 统一以 `HandlerIR` 推导的 `accepts_input` / `is_streaming` 作为唯一执行协议来源，同时保留显式 `OperatorContract` 与真实 Arity/Stream 的一致性检查。
3. **R3（删除 Condition / OutputBinding 静态返回注解限制）**：
   - 删除 `compiler/compiler.py` 中的 `_is_output_binding_return()`、未使用的 `ContextPatch` 导入以及对 `Condition`、`OutputBinding` 的静态返回注解白名单检查；`Literal[True]` 或任意业务/未解析返回注解均不再阻断编译，运行时仍保留 `bool` 与 `ContextPatch | None` 实际返回值协议检查。
   - `_hook()` 仅校验同步非生成器与 Arity，不再解析任何业务类型注解；仅在需要保留返回元数据的 `StreamReducer.finish` 与 `Aggregation` 上通过 `_hook_return()` 独立提取返回注解。
4. **R4（统一 `ErrorInfo` 构建，移除 `event_error()`）**：
   - [`errors.py`](../../src/autoagent/core/errors.py) 新增 `error_code(exc)`：仅保留 `type(code) is str` 的 `code`，缺失或非字符串统一置为 `None`（绝不调用任意对象的 `str()`）。
   - `executor/unit.py::ExecutionFailure.__init__` 与 `runtime/runtime.py::_failure_info` 统一使用 `error_code()`。
   - 删除 `_event_recording.py::event_error()`、未使用的 `dataclasses.replace` 导入及 `runtime.py` / `_event_recording.py` 中全部 7 处二次清洗调用；同一错误在 `InvocationResult`、`RuntimeEvent`、`UserEventMapper` 中保持完全一致的 `ErrorInfo`。
5. **R5（局部清理）**：
   - 删除 `runtime/runtime.py::_prepare_node()` 已无用途的 `workflow: WorkflowIR` 参数及调用传参。
   - 恢复 `runtime/result.py::SuspensionInfo.request` 的 `field(repr=False)`。
   - 更新 `errors.py::ContractError`、`runtime/result.py::Observation` 与 `InvocationResult` 的过时 docstring，清晰区分业务对象引用与结构性边界快照。
   - 保持 `values.py` 原路径与零运行时第三方依赖（`dependencies = []`）。
6. **R7（README 同步）**：精简重写 [`packages/autoagent-core/README.md`](../../README.md)（英文），移除已废弃的 `ValueContract`、`JsonValue`、`serialize_value`/`deserialize_value`、DTO 限制与旧 COW 示例，同步展示原生对象、`ContextPatch`、`Invocation` 控制、统一 `EventSink` 与标准 `uv` 开发命令。

### 13.2 代码清理与源码统计勘误

- **本次删除清单**：`contract.py::callable_signature`、`compiler/compiler.py::_is_output_binding_return` 及 `ContextPatch` 导入、`_event_recording.py::event_error` 及 `replace` 导入、`runtime/runtime.py::_prepare_node` 冗余 `workflow` 参数、全部 7 处 `event_error(...)` 调用。
- **全局搜索复核**：对 `packages/autoagent-core/src/` 搜索 `_FrozenModel|_FrozenList|_OwnedMap|_MappingEdit|_ListEdit|ValueContract|JsonValue|serialize_value|deserialize_value|own_value|detach_validated|_detach_typed|materialize|typed_record|shares_validated_input|event_data|event_error|_is_output_binding_return|callable_signature|pydantic|typing_extensions`，结果为 **0 命中**。
- **§8.1 单文件行数勘误与精确演进**（原 §8.1 总行数 `6,289` 准确，但下方 5 个单文件示例行数存在笔误，现以 `git show` 精确核对如下）：

| 文件（相对 `autoagent/core/`） | 4.3.1 (`1c573ae`) | 4.3.3 (`f80908b`) | 初版 (`f46ae4f`) | 最终修复 (`f4d47bf`) |
| --- | ---: | ---: | ---: | ---: |
| `values.py` | 471 | 329 | 56 | 56 |
| `contract.py` | 363 | 354 | 66 | 78 |
| `compiler/compiler.py` | 553 | 568 | 449 | 427 |
| `compiler/ir.py` | 175 | 175 | 161 | 171 |
| `executor/node.py` | 125 | 120 | 86 | 86 |
| `executor/unit.py` | 389 | 389 | 375 | 375 |
| `_event_recording.py` | 509 | 508 | 501 | 492 |
| `errors.py` | 55 | 55 | 55 | 61 |
| `runtime/runtime.py` | 1,373 | 1,368 | 1,361 | 1,360 |
| **全 `src/` 合计（29 文件）** | **7,180** | **7,060** | **6,289** | **6,285** |

### 13.3 回归测试与全量验证结果

新增 / 更新回归测试：
- `test_compiler.py::test_single_arg_none_annotation_with_unresolved_return_keeps_one_arg_protocol`（不启用 `future annotations` 下的 `def execute(data: None) -> "UnknownType"` 单参执行与元数据区分、显式 `OperatorContract(type(None), ...)` 与零参对比）。
- `test_compiler.py::test_output_binding_and_condition_skip_static_return_annotation_checks`（覆盖 `Literal[True]`、未解析前向引用、非协议返回注解可编译，以及运行时非法返回值仍按 `condition` / `output_binding` 报 `ContractError`）。
- `test_contract.py::test_stream_return_annotation_resolves_independently_of_unresolved_param`（启用 `future annotations` 下的同步/异步非生成器流式返回注解独立解析、流式 Continuation、端到端执行与缺失 `Stream` 拒绝）。
- `test_contract.py::test_suspension_info_repr_omits_request_payload`（验证 `SuspensionInfo.request` 恢复 `repr=False`）。
- `test_events.py::test_error_info_code_is_consistent_across_result_and_events`（覆盖 `str` `code`、缺失 `code`、非 `str` `int` / 循环列表 `code`，验证 `Result`、`OperatorCallFailed`、`NodeFailed`、`InvocationFailed` 与 `UserEventMapper(error)` 一致性，且 `_event_recording` 无 `event_error`）。

在 `f4d47bf` 上实测结果：

| 验证命令 | 结果 |
| --- | --- |
| `uv run pytest packages/autoagent-core/tests` | **669 passed**（3.53s，0 skipped） |
| `uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio pytest packages/autoagent-core/tests` | **664 passed, 5 skipped**（3.32s，零运行时第三方依赖） |
| `uv run --isolated --package autoagent-core --with pytest --with pytest-asyncio --with pydantic pytest packages/autoagent-core/tests` | **669 passed**（3.42s，0 skipped） |
| `uv run pytest` | **669 passed**（3.46s） |
| `uv run ruff check .` | **All checks passed!** |
| `uv run ruff format --check packages/autoagent-core/src packages/autoagent-core/tests packages/autoagent-core/benchmarks/core-simplification` | **48 files already formatted**（全仓 `ruff format --check .` 仍仅提示 4 份历史只读文档的代码块，未触碰） |
| `uv build --package autoagent-core` | 成功产出 `autoagent_core-0.1.0.tar.gz` 与 `autoagent_core-0.1.0-py3-none-any.whl` |

### 13.4 R6 补强后四基线复测结果（`run_simplification_bench_v2.py`）

- **产物文件**（均记录 `script="run_simplification_bench_v2.py"`、准确 SHA / `src_tree`、`measurement_boundary`、样本与 `verified_summary`）：
  - [`v2-baseline-4.3.1-1c573ae.json`](../../benchmarks/core-simplification/v2-baseline-4.3.1-1c573ae.json)（`peak_rss=204.16 MiB`）
  - [`v2-baseline-4.3.2-54b8926.json`](../../benchmarks/core-simplification/v2-baseline-4.3.2-54b8926.json)（`peak_rss=203.87 MiB`）
  - [`v2-baseline-4.3.3-f80908b.json`](../../benchmarks/core-simplification/v2-baseline-4.3.3-f80908b.json)（`peak_rss=167.23 MiB`）
  - [`v2-candidate-simplification-f4d47bf.json`](../../benchmarks/core-simplification/v2-candidate-simplification-f4d47bf.json)（`peak_rss=142.34 MiB`）
- **等价性校验结论**：全部 33 项工作负载 + 2,000 轮循环 `weakref` 驻存检查在 4 个版本上 **100% 通过**，`status=="completed"`、`errors==()`、确定性业务输出摘要以及 `runtime_events` / `user_events` 计数在四版本间完全一致；未发现旧 Benchmark 存在静默失败或结果不等价。
- **综合对比**：**33/33 项全部提速**；相对 4.3.1 中位耗时变化 **-74.26%**，相对 4.3.2 **-74.06%**，相对 4.3.3 **-66.43%**；整进程峰值 RSS `204.16 → 142.34 MiB`（-61.82 MiB）；2,000 轮循环驻存 `alive_prior_items_at_exit=0`、`alive_items_after_release=0`、`tm_peak=304,823 B`。

| 工作负载 | 模式 | 等价结果校验 | 4.3.1 (ms) | 4.3.2 (ms) | 4.3.3 (ms) | Final `f4d47bf` (ms) | vs 4.3.1 | vs 4.3.3 | Events (RT/User) |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `scalar_chain_2k` | `off` | `n1999=2000` | 68.48 | 70.23 | 67.27 | 63.16 | 1.08x (-7.8%) | 1.07x (-6.1%) | 0/0 |
| `scalar_chain_2k` | `basic` | `n1999=2000` | 96.92 | 94.45 | 94.06 | 91.12 | 1.06x (-6.0%) | 1.03x (-3.1%) | 6002/0 |
| `scalar_chain_2k` | `standard` | `n1999=2000` | 116.83 | 117.44 | 115.70 | 111.18 | 1.05x (-4.8%) | 1.04x (-3.9%) | 10002/0 |
| `scalar_chain_2k` | `full` | `n1999=2000` | 117.35 | 117.94 | 115.07 | 111.67 | 1.05x (-4.8%) | 1.03x (-3.0%) | 10002/0 |
| `structured_chain_2k` | `off` | `n1999.count=2000` | 137.28 | 136.16 | 111.45 | 74.34 | 1.85x (-45.8%) | 1.50x (-33.3%) | 0/0 |
| `structured_chain_2k` | `full` | `n1999.count=2000` | 195.03 | 194.90 | 169.29 | 132.29 | 1.47x (-32.2%) | 1.28x (-21.9%) | 12001/0 |
| `large_object_chain_100` | `off` | `n99.rows=500` | 545.25 | 561.28 | 241.66 | 3.54 | 154.16x (-99.4%) | 68.33x (-98.5%) | 0/0 |
| `large_object_chain_100` | `full` | `n99.rows=500` | 547.39 | 568.73 | 246.61 | 6.13 | 89.29x (-98.9%) | 40.23x (-97.5%) | 502/0 |
| `large_object_fanout_32` | `off` | `32x1999` | 122.71 | 127.41 | 40.30 | 0.91 | 134.27x (-99.3%) | 44.10x (-97.7%) | 0/0 |
| `large_object_fanout_32` | `full` | `32x1999` | 123.04 | 129.28 | 41.35 | 1.54 | 80.07x (-98.8%) | 26.91x (-96.3%) | 136/0 |
| `map_1k` | `off` | `len=1000,last_v=1998` | 15.10 | 15.10 | 9.85 | 1.59 | 9.49x (-89.5%) | 6.19x (-83.8%) | 0/0 |
| `map_10k` | `off` | `len=10000,last_v=19998` | 142.63 | 143.35 | 91.06 | 10.48 | 13.60x (-92.6%) | 8.68x (-88.5%) | 0/0 |
| `map_10k` | `basic` | `len=10000,last_v=19998` | 143.02 | 144.09 | 91.88 | 10.58 | 13.52x (-92.6%) | 8.68x (-88.5%) | 5/0 |
| `map_10k` | `standard` | `len=10000,last_v=19998` | 211.56 | 212.77 | 150.30 | 62.21 | 3.40x (-70.6%) | 2.42x (-58.6%) | 20005/0 |
| `map_10k` | `full` | `len=10000,last_v=19998` | 216.63 | 213.73 | 151.01 | 62.14 | 3.49x (-71.3%) | 2.43x (-58.8%) | 20005/0 |
| `map_100k` | `off` | `len=100000,last_v=199998` | 1586.33 | 1605.96 | 957.01 | 148.68 | 10.67x (-90.6%) | 6.44x (-84.5%) | 0/0 |
| `map_aggregate_10k` | `off` | `sum=99990000` | 146.59 | 146.38 | 95.28 | 10.47 | 14.00x (-92.9%) | 9.10x (-89.0%) | 0/0 |
| `stream_dict_100k` | `off` | `sum=299995` | 327.93 | 325.32 | 251.38 | 84.40 | 3.89x (-74.3%) | 2.98x (-66.4%) | 0/0 |
| `stream_model_100k` | `off` | `sum=299995` | 1130.65 | 1152.45 | 644.02 | 143.24 | 7.89x (-87.3%) | 4.50x (-77.8%) | 0/0 |
| `nested_dto_10k` | `off` | `len=10000,last_score=10000` | 839.15 | 838.49 | 435.55 | 43.60 | 19.25x (-94.8%) | 9.99x (-90.0%) | 0/0 |
| `nested_dto_10k` | `full` | `len=10000,last_score=10000` | 932.94 | 931.77 | 532.20 | 100.32 | 9.30x (-89.2%) | 5.31x (-81.2%) | 20005/0 |
| `repeated_references_dag` | `off` | `n199=233` | 15.44 | 15.51 | 13.11 | 8.16 | 1.89x (-47.1%) | 1.61x (-37.7%) | 0/0 |
| `context_small_patch_200` | `off` | `n199=598` | 10.91 | 10.36 | 9.66 | 8.28 | 1.32x (-24.1%) | 1.17x (-14.2%) | 0/0 |
| `context_small_patch_200` | `full` | `n199=598` | 17.29 | 16.80 | 15.76 | 14.29 | 1.21x (-17.3%) | 1.10x (-9.3%) | 1401/0 |
| `context_large_value_write` | `off` | `n19.rows=2000` | 350.61 | 402.30 | 431.10 | 21.60 | 16.23x (-93.8%) | 19.96x (-95.0%) | 0/0 |
| `context_large_value_write` | `full` | `n19.rows=2000` | 350.17 | 403.44 | 432.71 | 21.87 | 16.01x (-93.8%) | 19.78x (-94.9%) | 141/0 |
| `retry_suspend_respond_500` | `off` | `500_rounds_sum=124750` | 65.06 | 65.02 | 58.14 | 47.28 | 1.38x (-27.3%) | 1.23x (-18.7%) | 0/0 |
| `retry_suspend_respond_500` | `standard` | `500_rounds_sum=124750` | 113.69 | 114.06 | 107.42 | 88.65 | 1.28x (-22.0%) | 1.21x (-17.5%) | 7000/0 |
| `result_and_event_read_100` | `off` | `32+100x500=50032` | 839.36 | 885.62 | 332.87 | 4.15 | 202.07x (-99.5%) | 80.14x (-98.8%) | 0/0 |
| `result_and_event_read_100` | `full` | `32+100x500=50032` | 845.07 | 880.21 | 338.69 | 7.31 | 115.53x (-99.1%) | 46.30x (-97.8%) | 638/0 |
| `user_event_mapper_map_10k` | `user+off` | `len=10000,user_events=10000` | 201.42 | 202.61 | 145.91 | 57.60 | 3.50x (-71.4%) | 2.53x (-60.5%) | 0/10000 |
| `user_event_mapper_map_10k` | `user+standard` | `len=10000,user_events=10000` | 283.30 | 284.55 | 227.16 | 112.93 | 2.51x (-60.1%) | 2.01x (-50.3%) | 20005/10000 |
| `long_loop_2k` | `off` | `exit=2000` | 191.26 | 191.42 | 182.34 | 168.40 | 1.14x (-12.0%) | 1.08x (-7.6%) | 0/0 |

### 13.5 剩余说明

- 原 §11.1 中的第 1 项（`event_error` 清洗）与第 3 项（`README.md` 同步）已由本次 R4 与 R7 全部解决；第 2 项（`OperatorContract` 命名是否保持或未来调整）仍按 §11.1 留待最终 Review 确认。
- 原 4.3.3 Pydantic `_detach_typed` 隔离缺陷、新旧数据所有权契约变化及预构造输入不计入 `tracemalloc` 峰值等披露继续有效。

### 13.6 Examples 清理与验证

对 `packages/autoagent-core/examples/` 全部 2 个示例进行了逐文件审查与修复（不触及 Core 生产源码）：

- `packages/autoagent-core/examples/queue_workflow.py`：补充导入 `ContextPatch`，将 `accumulate()` 从旧版原地修改 `ctx.context["total"] += ctx.output` 迁移为返回 `ContextPatch(set={"total": ctx.context["total"] + ctx.output})`（`ctx.output is None` 时返回 `None`）；其余逻辑均符合原生数据、语义只读、所有权转移及 Live Context 契约。
- `packages/autoagent-core/examples/logging_events.py`：经检查无废弃 API、无旧设计用法或多余复制，保持不变。

实际验证结果（基于 `03435bb` + 本次修复）：

| 验证命令 | 结果 |
| --- | --- |
| `uv run python packages/autoagent-core/examples/queue_workflow.py` | 退出码 `0`，业务输出 `8`（`assert result.outputs["finish"] == 8` 通过） |
| `uv run python packages/autoagent-core/examples/logging_events.py` | 退出码 `0`，完整输出 `standard` 级别 RuntimeEvent 与 `result.ready` UserEvent，业务输出 `42` |
| `uv run ruff check packages/autoagent-core/examples` | `All checks passed!` |
| `uv run ruff format --check packages/autoagent-core/examples` | `2 files already formatted` |
