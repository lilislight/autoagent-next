# AutoAgent Host — Phase 3 实施与验证报告

## 1. 背景与完成概况

- **开发分支**：`host`
- **设计基线**：`8621da8`（HD-015）及最新补齐提交 `8349bed`（HD-016）
- **依据文档**：根 `AGENTS.md`、[DESIGN.md §3](../DESIGN.md#3-storage-与-events)、[DECISIONS.md HD-014 / HD-015 / HD-016](../DECISIONS.md)、[ROADMAP.md](../ROADMAP.md)、[PHASE3.md](../requirements/PHASE3.md)
- **范围与约束遵守**：
  - 一次性完成 Phase 3.1、Phase 3.2、Phase 3.3 全部实现、契约测试与真实数据验证，按子阶段拆分为 3 个独立 Git Commit；
  - 仅在 `packages/autoagent-host/` 新增独立数据层与测试，并在根 `tests/` 新增跨包 Agent 数据验证测试；
  - 未修改 `autoagent-core`、`autoagent-agent`、Phase 1 Registry/Metadata、Phase 2 `Host` 运行时实现，未引入 `autoagent-host` 对 `autoagent-agent` 的运行时依赖，未引入 SQLAlchemy / 数据库依赖，未修改已确认设计/决策/路线图/需求/审查文档；
  - 未自行验收，未合并 `main`。

### 子阶段交付总览

| 子阶段 | 交付内容 | 提交 |
| --- | --- | --- |
| **Phase 3.1** | 五类 Record、三类轻量 Summary、`InvocationUpdate`、`Page[T]`、`NOT_SAVED`/`UNSET`/`UNSPECIFIED` 哨兵、`StorageOptions`、统一同步 `Codec` 协议与 `DefaultCodec`、`CodecError`、`DegradedValue`、单元测试（[test_records_and_codec.py](../../tests/test_records_and_codec.py)） | `8d48c42` |
| **Phase 3.2** | 全异步 14 方法 `Storage` 协议、`MemoryStorage`、`StorageError`/`StorageConflictError`/`StorageNotFoundError`/`InvalidCursorError`、可供 Phase 4 `DatabaseStorage` 复用的后端无关契约测试套件（[test_storage_contract.py](../../tests/test_storage_contract.py)） | `d648880` |
| **Phase 3.3** | 真实 Core Checkpoint 完整往返与共享引用回归测试（[test_core_checkpoint_roundtrip.py](../../tests/test_core_checkpoint_roundtrip.py)）、真实 Agent 业务模型与端到端跨包测试（[test_host_phase3_agent_data.py](../../../../tests/test_host_phase3_agent_data.py)）及本实施报告 | 本提交 |

## 2. 新增公开 API 与模块结构

### 模块文件与生产代码行数

| 文件（`packages/autoagent-host/src/autoagent/host/`） | 行数 | 职责说明 |
| --- | ---: | --- |
| `errors.py` | 84 | 新增 `CodecError`、`StorageError`、`StorageConflictError`、`StorageNotFoundError`、`InvalidCursorError`（均继承自 `HostError`） |
| `codec.py` | 1515 | `Codec` 协议、`DefaultCodec` 默认实现、`DegradedValue` 降级标记 |
| `records.py` | 532 | `NOT_SAVED`/`UNSET`/`UNSPECIFIED`、`StorageOptions`、五类 Record、三类 Summary、`InvocationUpdate`、`Page[T]` 及 `from_ir`/`from_result`/`from_checkpoint`/`from_core`/`should_persist_user_event`/`encode_suspensions`/`encode_errors` 辅助构造方法 |
| `storage.py` | 680 | 14 方法全异步 `Storage` 协议与 `MemoryStorage` 实现 |
| `__init__.py` | 98 | 统一导出 Phase 1–3 公开符号（无兼容别名与无用占位接口） |
| `host.py` / `metadata.py` / `registry.py` | 650 / 461 / 168 | Phase 1 & Phase 2 生产代码零改动 |

### 公开数据模型与字段状态表达

- **四态记录字段 + 更新省略态**：通过独立 `Enum` 单例哨兵 `NOT_SAVED`、`UNSET`、`UNSPECIFIED` 严格区分：
  - `NOT_SAVED`：受 `StorageOptions` 关闭保存（如默认 `save_context=False`）；
  - `UNSET`：原始 Core 值缺失（如零参数 Workflow 未传入 `input`）；
  - `None`：显式空值；
  - 实际编码值：任意可经 JSON 往返的编码载荷；
  - `UNSPECIFIED`：仅用于 `InvocationUpdate` 默认值，表示未指定更新、保留原值。
  - 哨兵为独立 `Enum` 实例，不与同名字符串（如 `"NOT_SAVED"`、`"UNSET"`）或业务字典冲突，且经 `deepcopy` / `MemoryStorage` 读写往返保持身份不变。
- **`StorageOptions` 默认值**：`save_input=True`、`save_outputs=True`、`save_context=False`、`save_runtime_events=True`、`save_user_events=True`；`should_persist_user_event(event, options)` 同时校验 `options.save_user_events and event.persist`（DEC-043）。
- **复用 Core 公开模型**：`InvocationRecord` 直接复用 Core `SuspensionInfo`（`request` 经 `encode(..., strict=False)` 编码）与 `ErrorInfo`；`RuntimeEventRecord` 复用 Core `RuntimeEventTiming` 并保留 `has_data`/`data` 与独立 `sequence`；`WorkflowRecord.to_summary()` 直接复用 Phase 1 `workflow_summary` 投影。

## 3. Codec 支持类型、类型恢复与安全边界

### 3.1 编码格式与支持类型

- **无冲突标记转义**：内部仅保留单一字典键 `"__aa__"`。普通全 `str` 键且不含 `"__aa__"` 的未共享字典保持原生 JSON 对象零开销；业务字典若包含 `"__aa__"` 键、非 `str` 键（如 `int`、`tuple`、`LoopIteration`、`StrEnum`、`UUID`、`frozenset`）或参与共享引用，则编码为 `{"__aa__": "dict", "items": [[k, v], ...]}`，解码与 `json_view` 均无冲突还原。
- **默认支持类型**：
  - JSON 基础类型：`None`、`bool`、`int`、有限及非有限 `float`（`NaN`/`Inf`/`-Inf` 显式编码以兼容 `json.dumps(..., allow_nan=False)`）、`str`；
  - 容器与二进制：`list`、`dict`、`MappingProxyType`、`tuple`、`set`、`frozenset`、`bytes`（Base64）；
  - 标准库值类型：`datetime`（保留时区）、`date`、`time`、`timedelta`、`UUID`、`Decimal`、`Path` / `PurePosixPath` / `PureWindowsPath`；
  - 枚举：`Enum`、`IntEnum`、`StrEnum`（含复合值枚举，先于 `int`/`str` 判定以保留枚举类型）；
  - 结构化与自定义对象：Pydantic `BaseModel`（含 `frozen=True`、字段 `alias`、`extra="allow"`）、`dataclass`（含 `frozen`、`slots`、`init=False`）、自定义 `to_dict()` / 类级 `from_dict(data)` 对象；
  - Core 内置白名单公开类型：`LoopIteration`、`ErrorInfo`、`RuntimeEventTiming`、`SuspensionInfo`。
- **严格与普通模式**：
  - `strict=False`：不支持类型或循环回边仅在局部降级为 `{"__aa__": "degraded", "type": ..., "reason": ...}`（不调用 `repr()`、不遍历 `__dict__`），保留同级可编码字段；仅有 `to_dict()` 无 `from_dict()` 的对象允许生成历史展示视图；解码时映射为可哈希只读 `DegradedValue`。
  - `strict=True`（Checkpoint）：不支持类型、循环引用、不可定位类（如函数内 `<locals>` 或未绑定到模块的动态类）以及缺少类级 `from_dict` 的自定义对象在编码阶段即抛 `CodecError` 并指明路径与类型。

### 3.2 自动解码信任边界与配置方式

1. **默认准入规则（`DefaultCodec()`）**：
   - 自动解码（`as_type=None`）默认**仅允许**内置 JSON/标准库值标签与 4 个 Core 公开白名单类型（`LoopIteration`、`ErrorInfo`、`RuntimeEventTiming`、`SuspensionInfo`）；
   - 应用类（`Enum`、`BaseModel`、`dataclass`、自定义类）**不会**因模块已存在于 `sys.modules` 而自动获准解码，未获准模块直接抛出 `CodecError` 且绝不触发动态导入或任意属性调用。
2. **模块级信任配置（免逐类注册）**：
   - 通过 `DefaultCodec(trusted_modules=("myapp.models", "autoagent.agent"))` 配置可信模块前缀；
   - 前缀严格按点号分段边界匹配（`"pkg_a"` 匹配 `"pkg_a"` 与 `"pkg_a.sub"`，拒绝 `"pkg_a_evil"`）；
   - 仅匹配 `trusted_modules` 的模块允许按需 `importlib.import_module`；
   - 解析目标后额外校验：禁止 `__dunder__` 属性路径、目标必须为 `type`、目标实际定义模块 `cls.__module__` 也必须匹配 `trusted_modules`（阻断可信模块重导出非可信类的 Gadget 攻击），且类形态必须与载荷标签一致（`Enum`/`BaseModel`/`dataclass`/`from_dict`）；
   - 可选 `trusted_types=(MyClass,)` 支持按需放行已加载的单个具体类（非必需）。
3. **显式目标类型（`decode(value, as_type=Target)`）**：
   - 直接使用调用方传入的 `Target`，绝不先按载荷中声明的模块路径导入类；
   - 载荷带类型标记且与 `as_type` 冲突时直接报 `CodecError`；载荷为普通无标记 JSON 时直接按 `as_type` 解码；嵌套自动恢复仍遵守 `trusted_modules` 信任边界。
4. **`json_view(value)` 展示保护**：
   - 绝不导入业务模块、不调用 `from_dict` / `model_validate`；
   - 展开非循环共享引用且不暴露 `"__aa__"` / `"ref"` 内部标记；
   - 通过 `max_json_view_depth`（默认 64）、`max_json_view_nodes`（默认 10,000）与活跃引用环检测防范过深嵌套、指数级 DAG 展开与恶意循环引用，超限时明确抛出 `CodecError`。

## 4. 共享引用处理方式及限制

- **两遍编码与前序引用**：
  - Pass 1（`_scan_refs`）：线性扫描对象图并统计可共享可变容器/对象（`list`、`dict`、`set`、`BaseModel`、`dataclass`、自定义对象）的引用计数，同时用 `ancestors` 检测循环引用、用 `keepalive` 与 `custom_dicts` 固定对象寿命并保证每个自定义对象的 `to_dict()` 至多调用一次；
  - Pass 2（`_encode_node`）：仅对引用计数 `> 1` 的对象在首次 DFS 访问时分配 `"id"`，后续出现发射 `{"__aa__": "ref", "id": ...}`；未共享对象零额外标记；
  - 解码按相同 DFS 前序完成，在子元素解码完成后注册 `"id"`（拒绝伪造循环引用），保证同一共享对象在全图中恢复为同一 Python 实例（`is`）。
- **Pydantic 共享引用保真**：
  - 编码直接从 `type(obj).model_fields`（及 `model_extra`）读取原始属性引用，不调用 `model_dump()`；
  - 解码先递归还原字段得到共享实例，**始终执行** `cls.model_validate(decoded_fields, by_name=True)`（不跳过校验）；若存在共享引用对象，经 `_reconcile_shared` 校验模型校验未改变类型或转换元素值后再恢复原始共享引用；若校验器转换了共享字段值，明确抛出 `CodecError` 而非静默破坏引用或绕过校验；
  - 严格以编码前实际存在的引用关系为准（编码前已由 Pydantic 构造复制为独立列表的字段解码后仍保持独立）。
- **已知限制**：
  - 首版不支持循环引用（`strict=True` 编码报错，`strict=False` 局部降级）；
  - 自定义对象若自身 `to_dict()`/`from_dict()` 内部主动复制容器，其内部引用语义由作者负责；
  - 内置不可变标量与 Core 哈希值对象（如 `LoopIteration`）不分配共享引用 ID。

## 5. Storage 契约与 `MemoryStorage` 实现说明

- **14 个异步业务方法**：严格按 [PHASE3.md §2](../requirements/PHASE3.md#2-phase-32--storage-api-与-memorystorage) 签名实现，无删除接口、无通用查询语言、无 Offset 分页、无跨方法事务、无混合事件查询，完全独立于 `Host` 使用。
- **读写隔离**：通过轻量 `_clone_data` / `_clone_timing`（显式兼容 `MappingProxyType`，避免 `copy.deepcopy(MappingProxyType)` 报错）在写入和读取边界分离嵌套可变对象，不重复转换 JSON 字符串；摘要查询直接投影冻结只读 dataclass，不复制重载荷。
- **冲突、幂等与无前置外键**：
  - `save_workflow`：同 `(workflow_id, version)` 静态 `metadata` 结构一致时幂等保留原记录（忽略 `created_at`），结构冲突抛 `StorageConflictError`；
  - `create_invocation` / `save_checkpoint`：重复 ID 报 `StorageConflictError`（即使内容相同亦不覆盖）；
  - `update_invocation`：缺失目标报 `StorageNotFoundError`，不隐式创建；
  - 跨记录按 ID 逻辑关联，允许不先写 Workflow 或 Invocation 即独立写入 Invocation、Checkpoint 或 Event；
  - `append_runtime_events` / `append_user_events`：支持跨 Invocation 单批混合写入，采用先全量校验与克隆、后提交的两阶段写入，批内重复、与历史重复或非法项均整批回滚。
- **稳定分页与事件窗口**：
  - Workflow 按 `(workflow_id, version)` 升序，Invocation 按 `(created_at, invocation_id)` 降序，Checkpoint 按 `(created_at, checkpoint_id)` 降序；`MemoryStorage` 维护有序索引键配合 `bisect` 实现 O(log n) 游标定位，向前插入新项或 `update_invocation` 变更状态/`updated_at` 均不改变游标位置；
  - 游标含列表种类校验（跨列表复用或畸形游标抛 `InvalidCursorError`）；
  - 双事件通道各自按 `sequence` 升序维护（允许跳号、允许乱序追加、允许双通道同序号）；仅传 `before_sequence` 时截取窗口最后 `limit` 条，其余情况截取窗口最前 `limit` 条，返回列表始终升序。

## 6. Core Checkpoint 与 Agent 真实数据验证结果

### 6.1 真实 Core Checkpoint 验证（[test_core_checkpoint_roundtrip.py](../../tests/test_core_checkpoint_roundtrip.py)）

所有用例均执行完整链路：`Invocation.checkpoint()` -> `DefaultCodec.encode(..., strict=True)` -> `json.dumps(..., allow_nan=False)` / `json.loads` -> `MemoryStorage.save_checkpoint` / `get_checkpoint` -> `decode()` -> `Invocation.from_checkpoint` -> 继续执行并核对业务结果与 Context：

1. **`created` 边界 + `bindings` 重注入**：恢复后注入新 `bindings` 并执行，确认旧依赖未被调用、新依赖生效且结果/Context 准确；
2. **`paused` 边界 + `Map(max_concurrency=1)` + `event_progress`**：验证 `int` 键的 `output_slots` / `input_slots` 与 `event_progress` 经 JSON 往返无损恢复，恢复后继续跑完剩余 Map 单元，事件序号无缝衔接；
3. **`suspended` 边界 + 真实 `Loop`（`LoopIteration` 复合键）+ `ErrorInfo`（`continue_running_branch`）**：恢复后 `resume` 跑完剩余循环，最终状态、业务输出与 `ErrorInfo` 同直接驻留执行完全一致；
4. **共享引用回归**：同一 `list` 同时作为 `Invocation` 的 `input`、`context["history"]` 与挂起 `output`，恢复后在 continuation 中追加元素，断言最终 `outputs` 与 `context["history"]` 同直接驻留执行完全一致（均为 `["seed", "approved-entry"]`）；
5. **`save_context=False` 不裁剪 Checkpoint + 不可恢复对象严格失败**：验证 `InvocationRecord.context is NOT_SAVED` 同时 Checkpoint 保留完整 `Context`（含 Pydantic + dataclass 共享 `log` 列表），而含不可序列化对象的 Checkpoint 在严格编码阶段即失败且不写入存储。

### 6.2 真实 Agent 业务模型验证（[test_host_phase3_agent_data.py](../../../../tests/test_host_phase3_agent_data.py)）

基于 `autoagent-agent` 真实公开类型（本地构造，零网络/LLM 调用）：

- 覆盖 `LLMRequest`、`LLMResponse`、`LLMMessage`（含 `TextContent`/`ImageContent`/`AudioContent`/`VideoContent`）、`LLMReasoning`、`LLMToolCall`、`LLMToolResult`、`LLMToolDefinition`、`LLMUsage`、`TokenAnchor`、`AgentState`、`AgentOutput`、`ToolApprovalRequest`、`ToolApprovalResponse`、`PendingToolApproval`、`MailboxMessage`、`LLMStreamDelta`、`LLMStreamItem`、`LLMStreamCompleted`；
- 验证 `DefaultCodec(trusted_modules=("autoagent.agent",))` 严格编码 -> `json.dumps/loads` -> 自动解码完全保真（含 `.text`/`.tool_calls`/`.reasoning` 属性）；
- 验证默认 `DefaultCodec()`（未配置 `trusted_modules`）拒绝自动恢复（即使 `autoagent.agent` 已在 `sys.modules`），但 `json_view()` 无须业务类即可展示、显式 `as_type` 可将 `json_view` 解码回原生模型；
- 跑通基于真实 Agent 模型的 Core Workflow 端到端审批挂起 -> `UserEvent(persist=False/True)` 过滤入库 -> Checkpoint 严格编码经 JSON 与 `MemoryStorage` 往返 -> 恢复执行至最终 `AgentOutput`，验证共享 `history: list[LLMItem]` 4 条完整记录与审批结果一致。

## 7. 工程验证命令与实际结果

环境：Linux，Python 3.12.16，pytest 9.2.0，pytest-asyncio 1.5.0，pydantic 2.14.4，uv 0.13.12。

| 检查项 | 命令 | 实际结果 |
| --- | --- | --- |
| Workspace 环境同步 | `uv sync --all-packages` | **通过**（`Resolved 48 packages`） |
| Host 严格警告测试 | `uv run pytest -W error packages/autoagent-host/tests` | **66 passed in 0.66s**（含 Phase 1/2 全部回归 + Phase 3.1/3.2/3.3） |
| Host 隔离包严格警告测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **66 passed in 0.70s**（无 `autoagent-agent` 依赖） |
| 跨包 Agent 数据验证 | `uv run pytest -W error tests/test_host_phase3_agent_data.py` | **2 passed in 0.20s** |
| Core 全量测试 | `uv run pytest packages/autoagent-core/tests` | **926 passed in 5.48s** |
| Workspace 全量测试 | `uv run pytest` | **1166 passed, 43 skipped in 11.13s**（注：43 项 skipped 全部位于 `autoagent-agent`，为 1 项 Windows PowerShell 用例 + 6 项可选 `mcp` extra + 36 项可选 `skills` extra；`core`/`host`/根 `tests/` 零跳过、零失败） |
| Ruff Lint（全仓） | `uv run ruff check .` | **通过**（`All checks passed!`） |
| Ruff Format（全仓） | `uv run ruff format --check .` | **通过**（`186 files already formatted`，退出码 0） |
| Host Build | `uv build --package autoagent-host` | **通过**（生成 `dist/autoagent_host-0.1.0.tar.gz` 与 `dist/autoagent_host-0.1.0-py3-none-any.whl`） |
| Diff 空白/冲突检查 | `git diff --check` | **通过**（无输出，退出码 0） |

## 8. 已知限制、未解决问题与建议审查重点

- **未发现 Core 或 Agent 阻塞缺口**：未修改 `autoagent-core` 与 `autoagent-agent`，全部 Core Checkpoint 与 Agent 模型均直接通过公开接口完成验证。
- **未执行项**：未在 Windows / macOS 上运行跨平台验证；未运行性能基准（Phase 3 无性能门禁）。
- **已知限制与设计边界**：
  1. 严格模式不支持循环引用；
  2. `DefaultCodec()` 默认对非内置/非 Core 应用类采取显式拒绝策略，应用自动解码须通过 `trusted_modules`（或 `trusted_types`）授权，或通过显式 `as_type` 恢复；
  3. 当 Pydantic 模型的字段校验器实际改写（而非仅浅拷贝）了一个参与共享引用的容器时，解码会明确抛出 `CodecError` 以避免破坏共享语义或绕过校验；
  4. `test_host.py` 中原 Phase 2 非范围导出断言移除了本次正式交付的 `"Codec"`、`"Storage"`、`"MemoryStorage"`，其余非范围项（如 `DatabaseStorage`、`EventSubscription`、`ArtifactStore` 等）继续保留断言。
- **建议负责人重点审查项**：
  1. `DefaultCodec` 默认安全边界（仅内置类型 + 4 个 Core 公开类型，非内置模块需显式 `trusted_modules` / `as_type`，防重导出校验）；
  2. `_reconcile_shared` 对 Pydantic 校验与共享引用保真的折中与冲突报错语义；
  3. 四态字段哨兵（`NOT_SAVED`/`UNSET`/`None`/值）与 `InvocationUpdate` 的 `UNSPECIFIED` 语义及未来在 Phase 4.2 SQLAlchemy ORM 中的映射友好性；
  4. `StorageContractSuite` 的可复用性与 14 个方法的边界约定（冲突、分页、事件单/双界限窗口）。
