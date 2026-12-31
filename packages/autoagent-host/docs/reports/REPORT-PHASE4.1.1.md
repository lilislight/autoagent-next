# Phase 4.1.1 实施报告 — Host 统一入口与 Workflow 管理

- **日期**：2026-12-31
- **分支**：`host`
- **设计基线**：`f0a7fc8`（依据 `DESIGN.md §7–8`、`DECISIONS.md HD-018 ~ HD-020`、`requirements/PHASE4.1.1.md`）
- **状态**：实施与验证已完成，待独立审查与负责人正式验收

## 1. 实施范围与完成概况

严格依据 `PHASE4.1.1.md` 完成 `autoagent-host` 的统一应用入口收口、Workflow 注册持久化接入及本地/历史合并查询：

1. **统一入口与内部组件隐藏（§1 / HD-018、HD-019）**：
   - `Host` 构造函数调整为 `Host(workflows=(), *, bindings=None, storage=None, codec=None)`。
   - 移除 `registry=` 构造参数、`host.registry` 公开属性以及包顶层 `WorkflowRegistry` 导出，同时移除外部注册表所有权分支与冗余逐视图代理方法。
   - 不暴露 `host.storage`、`host.codec`、`host.history`、事件管线属性、`get_workflow`、`get_workflow_ir` 或 `encode` / `decode` / `json_view` 转发方法，不新增 `Storage` 启停生命周期协议。
   - 保留 `Storage`、`MemoryStorage`、`Codec`、`DefaultCodec`、`DegradedValue`、五类 `Record` 与纯函数视图投影工具（`extract_workflow_metadata`、`workflow_summary`、`workflow_graph`、`get_definition`、`get_entry_input`、`get_entry_inputs`、`DefinitionKind`）的独立导入与使用能力。
   - 默认 `storage=None` 时不写入历史，且即使传入自定义 `Codec` 也不对运行时业务输入、上下文、绑定或输出进行自动编解码；Workflow 静态 Metadata 继续沿用纯 JSON 兼容提取逻辑，两种模式下均不触发通用 `Codec`。
2. **Workflow 注册与启动批次语义（§2 / HD-020）**：
   - `await host.register(workflow) -> None` 接受 `Workflow` 或 `WorkflowIR`，成功返回 `None`；初始 `workflows` 在 `await host.start()` 中遵守同一套校验与持久化规则。
   - 内部 `_WorkflowRegistry` 对 `Workflow` 仅编译一次、对 `WorkflowIR` 原实例直接复用，且仅调用一次 `extract_workflow_metadata(ir)`，同一份静态 Metadata 同时用于进程内注册表与 `WorkflowRecord`（避免 `WorkflowRecord.from_ir` 二次提取）；准备完成后立即清空 `_initial_workflows`，释放对原始 `Workflow` 对象的引用。
   - 配置 `Storage` 时直接调用 `await storage.save_workflow(record)`（不依赖 `get_workflow` / `list_workflows` 历史预读），复用 `Storage` 的原子同结构幂等（保留原 `created_at`）与异结构 `StorageConflictError` 检查；不持久化 `WorkflowIR`、Callable 或动态 `runnable`。
   - 初始批次先在本地完成全部编译、提取与批次内重键检查，全部通过后再逐条写入 `Storage`，最后一次性原子发布至内部注册表；若中途写入失败，不进入 `running` 状态、不发布任何本地项，已写入的历史记录保留并在重试 `start()` 时复用已准备好的编译批次与存储幂等语义。
   - 动态 `register()` 在等待 `save_workflow` 期间通过 `_pending` 预留键位：未发布项不可用于 `create_invocation`，在 `list_workflows` 中不会被标为 `runnable=True`，并发同键注册至多一次成功；若等待期间 `close()` 已开始，写入返回后校验运行态失败并拒绝发布。
3. **统一异步查询（§3 / HD-019、HD-020）**：
   - `await host.list_workflows(*, workflow_id=None, runnable=None, limit=50, cursor=None) -> Page[WorkflowInfo]`：遵守运行态与归属 Event Loop 检查；返回轻量 `WorkflowInfo`（与 `Storage` 的 `WorkflowSummary` 区分，含动态 `runnable: bool`，不虚构历史 `created_at`）；本地与历史按 `(workflow_id, version)` 升序归并去重且本地优先；按需流式拉取 `storage.list_workflows` 摘要页并在去重/筛选不足时自动补页，不预载全部历史，不调用 `get_workflow` 读取完整图；使用不透明游标并保存不越过当前页末项键位的后端安全游标检查点，保证前插与区间并发新增下的翻页稳定性，末页 `next_cursor` 为 `None`。
   - `await host.get_workflow_metadata(workflow_id, version=None) -> dict[str, Any]`：遵守运行态与归属 Event Loop 检查；显式版本优先返回本地克隆副本（命中时不访问 `Storage`），缺失时回查 `storage.get_workflow`；省略版本时在 `本地 ∪ 历史` 合并版本集合上要求候选唯一（而 `create_invocation` 省略版本继续仅在本地已注册版本上解析）；返回深拷贝隔离副本，读取历史不注册可执行定义，存储查询异常原样向上传播。
4. **严格遵守非范围边界（§4）**：
   - 未修改 `autoagent-core`、`autoagent-agent`、`uv.lock` 及已确认的设计、决策、路线图、需求、审查与历史报告文档。
   - 未提前实现 Invocation 自动持久化或合并查询、Checkpoint 管理、卸载/加载、事件管线、`DatabaseStorage`、Server 或 UI；Phase 2 的执行、控制、`bindings`、`submit`、`wait`、`watch`、原生结果与终态驻留以及 Phase 3 的独立数据层行为全部保持不变。

## 2. 公开 API 变更清单

| 类别 | 变更前（Phase 2 / Phase 3） | 变更后（Phase 4.1.1） |
| --- | --- | --- |
| 顶层导出 `autoagent.host` | 导出 `WorkflowRegistry` | 移除 `WorkflowRegistry`；新增导出 `WorkflowInfo`；其余 Phase 1/2/3 公开符号保持不变 |
| `Host.__init__` | `Host(workflows=(), *, registry=None, bindings=None)` | `Host(workflows=(), *, bindings=None, storage=None, codec=None)` |
| `Host` 属性 | 暴露 `host.registry`；保留 `started`、`running`、`closed` | 移除 `host.registry`；保留 `started`、`running`、`closed`；不公开 `storage`、`codec`、`history` |
| `Host.register` | `async def register(self, workflow: Workflow \| WorkflowIR) -> WorkflowIR` | `async def register(self, workflow: Workflow \| WorkflowIR) -> None` |
| `Host.list_workflows` | 无（原通过 `host.registry.list_registered()` 同步访问本地项） | `async def list_workflows(self, *, workflow_id=None, runnable=None, limit=50, cursor=None) -> Page[WorkflowInfo]` |
| `Host.get_workflow_metadata` | 无（原通过 `host.registry.get_metadata(...)` 同步访问本地项） | `async def get_workflow_metadata(self, workflow_id: str, version: str \| None = None) -> dict[str, Any]` |

## 3. 代码变更概览

- `packages/autoagent-host/src/autoagent/host/registry.py`：定义公开轻量摘要 `WorkflowInfo`，将原公开 `WorkflowRegistry` 收敛为内部 `_WorkflowRegistry`（负责单次编译、单次 Metadata 提取、待发布键位预留、单条/整批发布、本地摘要列举与本地 IR 解析），移除已被纯函数替代的冗余视图代理方法。
- `packages/autoagent-host/src/autoagent/host/host.py`：更新 `Host.__init__`、`start()`、`_release_resources()` 与 `register()`，新增 `list_workflows()` 与 `get_workflow_metadata()`。
- `packages/autoagent-host/src/autoagent/host/__init__.py`：移除 `WorkflowRegistry`，导出 `WorkflowInfo`。
- `packages/autoagent-host/tests/test_registry.py`、`test_metadata.py`、`test_entry_schema_and_views.py`、`test_host.py`：迁移至 Phase 4.1.1 公开接口，保留全部既有有效行为断言，并在生命周期与跨 Event Loop 测试中补齐 `list_workflows` 与 `get_workflow_metadata`。
- `packages/autoagent-host/tests/test_host_workflows_phase4_1_1.py`：新增 Phase 4.1.1 专项验收测试，覆盖导出与组件隐藏、单次编译与单次提取、原始 `Workflow` 引用释放、无预读写入、无存储 Spy `Codec` 原生对象零编解码、双 `Host` 共享 `MemoryStorage` 历史可见/不可执行/幂等重注册/结构冲突、可控异步 `Storage` 阻塞/并发同键/关闭竞态/批次中途失败重试、`§3.2` 版本解析四行矩阵与存储异常传播、跨页去重与筛选补页、前插与区间并发新增翻页稳定性、末页游标及列表零完整图读取。

## 4. 验证命令与实际结果

所有命令均在仓库根目录通过 `uv` 实际执行：

| 验证项 | 执行命令 | 实际结果 |
| --- | --- | --- |
| Host 严格警告测试 | `uv run --locked pytest -W error packages/autoagent-host/tests` | **通过**（88 passed in 0.88s） |
| Host 依赖隔离测试 | `uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests` | **通过**（88 passed in 0.83s） |
| 跨包 Agent 数据验证 | `uv run pytest -W error tests/test_host_phase3_agent_data.py` | **通过**（2 passed in 0.23s） |
| Core 回归测试 | `uv run pytest packages/autoagent-core/tests` | **通过**（926 passed in 5.13s） |
| Workspace 全量测试 | `uv run pytest` | **通过**（1188 passed, 43 skipped in 10.56s；43 个 skip 为 `autoagent-agent` 需外部真实 API Key 的既有 live 测试） |
| Ruff Lint 检查 | `uv run ruff check .` | **通过**（All checks passed!） |
| Ruff Format 检查 | `uv run ruff format --check .` | **通过**（187 files already formatted） |
| Host 构建打包 | `uv build --package autoagent-host` | **通过**（成功构建 `autoagent_host-0.1.0.tar.gz` 与 `autoagent_host-0.1.0-py3-none-any.whl`） |
| Git 空白与补丁检查 | `git diff --check` | **通过**（无输出，0 退出码） |

## 5. 结论分类（已确认事实、未验证项与后续边界）

- **已确认事实（Confirmed Findings）**：
  - `Host` 已成为 Workflow 注册、列表、静态详情及 Invocation 执行控制的统一入口，内部 `_WorkflowRegistry`、`Storage` 与 `Codec` 均不对外泄露实例引用。
  - `Workflow` 编译与静态 Metadata 提取在启动批次和动态注册路径中均严格单次执行，注册成功后不再保留原始 `Workflow` 对象引用，且写入 `Storage` 前不触发额外预读。
  - `list_workflows` 与 `get_workflow_metadata` 在无存储与配置 `Storage` 两种模式下的合并去重、本地优先、`runnable` 计算、省略版本解析范围差异、游标翻页补页与错误传播均符合 `PHASE4.1.1.md` 契约。
- **未验证项与阶段边界风险（Unverified Items & Phase Boundaries）**：
  - **SQLAlchemy `DatabaseStorage` 后端联调未在本阶段执行**：`DatabaseStorage`（SQLite / PostgreSQL）属于后续 Phase 4.2 范围，本阶段仅在 `MemoryStorage` 与可控异步 `Storage` 测试桩上验证了 `Storage` 协议交互；跨进程数据库锁竞争与真实 SQL 游标性能待 Phase 4.2 / 4.3 验证。
  - **Invocation、Checkpoint 与双通道 Event 的生命周期自动持久化尚未接入**：按阶段划分留待 Phase 4.1.2 / 4.1.3 / Phase 5，因此当前即使为 `Host` 配置了 `Storage`，`create_invocation` / `run` / `submit` 等路径仍按设计保持纯内存驻留行为，不会写入 `InvocationRecord` 或事件记录。
  - **外部真实 LLM Live 测试未运行**：Workspace 全量测试中 `autoagent-agent` 的 43 个 live 测试因未配置外部真实 API Key 按预期跳过，符合单元测试不访问真实外部网络服务的要求。
- **可选改进与变更建议（Optional Improvements / Proposed Changes）**：
  - 无偏离已确认设计契约的变更建议。
