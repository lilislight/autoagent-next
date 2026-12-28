# Phase 3.2 实现与验证报告 — ToolSet（`agent-rebuild`）

> 状态：已完成 `agent-rebuild` 分支 Phase 3.2 `ToolSet` 实现、单元测试、真实 `autoagent-core` + `HTTPLLMProvider` 集成验证及可运行 Example，提交供代码评审与项目负责人验收（本报告不代表最终验收）。
>
> 需求基线：`eba293a`（基于已验收 Phase 3.1 并合并简化 Core 及兼容迁移提交 `ef0a086`）
>
> 依据文档：仓库根目录 `AGENTS.md`、`packages/autoagent-agent/AGENTS.md`、[DESIGN.md](../DESIGN.md) §6.7、[DECISIONS.md](../DECISIONS.md) AD-005 / AD-006、[PHASE3.2.md](../requirements/PHASE3.2.md)。

---

## 1. 合并简化 Core 后的基线核对

在进入 Phase 3.2 编码前，先同步 `origin/agent-rebuild` 至 `eba293a` 并执行全量测试复验合并简化 Core 后的实际基线状态：

- 执行命令：`uv run pytest`
- 基线结果：**713 passed, 0 failed, 0 warnings**（耗时 4.08s）：
  - `packages/autoagent-agent/tests`：37 passed
  - 根 `tests/` 跨包集成：7 passed
  - `packages/autoagent-core/tests`：669 passed（简化 Core 后的当前测试集）
- 结论：合并简化 Core（`07fe940`）并完成原生 DTO 兼容迁移（`ef0a086`）后的基线完全绿灯，未发现既有测试失败或接口阻塞。

---

## 2. 实际实现摘要

严格遵循 [DESIGN.md](../DESIGN.md) §6.7、AD-006 与 [PHASE3.2.md](../requirements/PHASE3.2.md)，仅新增 `toolset.py` 并在 `tools/__init__.py` 补充导出，未修改已验收的 Phase 1 Models、Phase 2 Provider 基础设施及 Adapters、`tools/base.py`、`tools/function.py`、`packages/autoagent-core/`、`pyproject.toml`、`uv.lock` 或任何只读文档；未新增任何依赖。

### 2.1 源码变更与代码规模

| 文件 | 变更类型 | 行数 | 说明 |
| --- | --- | ---: | --- |
| `packages/autoagent-agent/src/autoagent/agent/tools/toolset.py` | 新增 | 41 | 轻量可变 `ToolSet` 集合，底层为普通 `dict[str, Tool]` |
| `packages/autoagent-agent/src/autoagent/agent/tools/__init__.py` | 更新 | 7 | 导出 `FunctionTool`、`Tool`、`ToolSet`、`tool` |
| `packages/autoagent-agent/tests/test_tools_toolset.py` | 新增 | 173 | `ToolSet` 集合契约、冲突拒绝、分组组合与动态查找单元测试（3 项用例） |
| `packages/autoagent-agent/tests/test_tools_function.py` | 更新 | 337 | 仅更新导入隔离测试中 `tools.__all__` 预期集合，保留全部 Phase 3.1 测试 |
| `tests/test_tools_core_integration.py` | 扩展 | 341 | 保留原有 Phase 3.1 集成测试，新增真实 Core + Provider + `ToolSet` 组合与动态替换/移除查找测试 |
| `packages/autoagent-agent/examples/tools_core_workflow.py` | 扩展 | 197 | 扩展展示 `ToolSet` 分组组合、`definitions` 生成、直接查找及真实 Core Workflow 中动态替换工具 |

当前 `src/autoagent/agent/tools/` 全部源码合计 **236 行**（`base.py` 14 + `function.py` 174 + `toolset.py` 41 + `__init__.py` 7）。

### 2.2 契约落实与范围边界

- **极简集合契约**：`ToolSet` 提供 `__init__(tools: Iterable[Tool] = ())`、`add(tool)`、`remove(name)`、`get(name)`、`definitions` 属性、`__iter__()` 与 `__len__()`；底层使用普通 `dict[str, Tool]`，按精确 `tool.definition.name` 索引。支持任意满足 `Tool` Protocol 的对象（包含自定义类），不做运行时协议检查或强制继承。
- **冲突与替换语义**：`__init__` 复用 `add` 的注册逻辑；构造、单次 `add`、同一实例重复添加及多集合组合遇到重复名称均抛 `ValueError` 且不覆盖原注册工具；独立 `ToolSet` 允许包含同名工具；`remove` 缺失抛 `KeyError`，`get` 缺失返回 `None`；显式 `remove` 后再 `add` 完成替换，不提供 `replace`/`upsert`。
- **分组与组合**：以独立 `ToolSet` 实例作为分组，直接通过 `Iterable[Tool]`（如 `ToolSet([*filesystem, *search])` 或 `itertools.chain`）组合，新集合成员独立并复用原 `Tool` 实例，修改源集合不影响组合结果。
- **动态修改与定义复用**：`definitions` 每次返回按当前注册顺序构造的新 `list[LLMToolDefinition]`，直接复用已有 `tool.definition` 对象引用，不重新生成 Schema 或深拷贝；修改集合不影响已构建 `LLMRequest.tools`，而调用方执行前按当前 `ToolSet.get(call.name)` 动态查找，移除后返回 `None`、同名替换后返回新实现，已取出的旧 `Tool` 引用仍可执行。
- **简化 Core 原生数据模型兼容**：Core 集成测试与 Example 直接使用简化后的 Core 原生对象传递（`LLMResponse`、`LLMToolResult`、`LLMRequest` 直接在 `InputMapping`/`Condition`/`Operator` 中流转），`ToolSet` 作为运行时资源由闭包捕获，不引入 `ValueContract`、冻结包装、DTO dump/validate 往返或内部序列化。
- **严格排除范围外内容**：未实现 `ainvoke`/`execute`、`ToolGroup`/Registry/命名空间/锁/版本/事件、Policy、审批、并行调度或 Codec。

---

## 3. 测试覆盖、Core 集成证据与示例

1. **包单元测试（`packages/autoagent-agent/tests/test_tools_toolset.py`，3 项用例）**：
   - 集合接口与自定义 `Tool` Protocol：覆盖空集合、生成器 `Iterable` 构造、插入顺序迭代、`len`、`get` 存在/缺失、`remove` 存在/缺失（`KeyError`）、`definitions` 返回新列表并复用原 `tool.definition` 实例，以及非 `FunctionTool` 的自定义 `Tool` Protocol 对象。
   - 冲突拒绝与显式替换：覆盖构造重复、单次 `add` 重复、同一实例重复及组合重复均抛 `ValueError` 且保持原注册项不变；独立 `ToolSet` 同名互不干扰；显式 `remove` + `add` 替换生效。
   - 分组组合与动态查找：覆盖独立分组通过展开 `[*a, *b]` 与 `itertools.chain` 组合后的成员独立性与实例共享；验证构建请求后增删改集合不改变已有请求列表、最新 `definitions` 即时反映变化、`get` 对已移除工具返回 `None`、已取出旧引用仍可执行、同名替换后返回新实现。
2. **真实 Core + Provider + `ToolSet` 跨包集成（`tests/test_tools_core_integration.py::test_toolset_definitions_and_dynamic_lookup_in_core_workflow`）**：
   - 在真实 `autoagent-core` `Workflow` / `Invocation` / `Operator` 中组合两个分组 `ToolSet`，经 `HTTPLLMProvider(ChatCompletionsAdapter())` + `httpx.MockTransport` 发送 `tools.definitions`。
   - Turn 1 模型返回对 `get_weather` 与 `lookup_note` 的两个并行 `ToolCall` 后，工作流按当前 `ToolSet` 动态查找前将 `get_weather` 显式替换为 v2 实现并移除 `lookup_note`：验证 `tools.get("get_weather")` 执行新实现 v2、`tools.get("lookup_note")` 返回 `None` 并由调用方构造 `is_error=True` 的 `LLMToolResult` 回传 Turn 2，最终模型返回完整答复。
3. **可运行离线 Example（`packages/autoagent-agent/examples/tools_core_workflow.py`）**：
   - 展示 `ToolSet` 分组与 `[*weather_tools, *math_tools]` 组合、通过 `tools.get("mul_ints")` 直接查找执行，以及在真实 Core Workflow 中经 `tools.definitions` 声明工具并在调用前动态替换 `get_weather`（v1 -> v2）的完整流程。

---

## 4. 实际验证结果

验证环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`httpx 0.29.0`、`pydantic 2.14.4`、`pytest 9.2.0`、`ruff 0.17.6`。

| 检查项 | 执行命令 | 结果 | 说明 |
| --- | --- | --- | --- |
| 合并基线复验（改动前） | `uv run pytest`（提交 `eba293a`） | 通过（713 passed, 0 warnings） | 37 项 agent + 7 项根集成 + 669 项简化 Core |
| 依赖同步 | `uv sync --all-packages` | 通过（exit 0） | 无依赖与 lockfile 变动 |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（40 passed, 0 warnings） | Phase 1 (9) + Phase 2.1 (10) + Phase 2.2 (7) + Phase 2.3 (5) + Phase 3.1 (6) + Phase 3.2 (3) |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（40 passed, 0 warnings） | 独立包依赖隔离验证通过 |
| 全量工作区测试 | `uv run pytest` | 通过（717 passed, 0 warnings） | 40 项 agent + 8 项根 `tests/` Core 集成 + 669 项简化 `autoagent-core` |
| Lint 检查 | `uv run ruff check .` | 通过（All checks passed!） | 全仓 0 lint 问题 |
| 本次变更格式检查 | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples tests/` | 通过（39 files already formatted） | 全部代码、测试与示例格式合规 |
| 全仓格式检查 | `uv run ruff format --check .` | 退出码 1（6 处既有只读文档差异） | 见下方披露，未修改任何只读文档 |
| 包构建 | `uv build --package autoagent-agent` | 通过（sdist + wheel） | 构建产物正常，验证后已清理 `dist/` |
| 可运行 Examples | `uv run python -W error` 运行全部 5 个示例 | 全部通过（exit 0, 0 warnings） | 含扩展后的 `tools_core_workflow.py` |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 6 处差异均来自既有只读 Markdown 文档的代码块格式（`packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md`、`packages/autoagent-core/docs/DESIGN.md`、`packages/autoagent-core/docs/requirements/PHASE4.2.md`、`packages/autoagent-core/docs/requirements/PHASE4.3.1.md`、`packages/autoagent-core/docs/reviews/CORE-SIMPLIFICATION-REVIEW-FIX.md`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md`），遵循 `AGENTS.md` 未作改动。

---

## 5. 已知限制与未验证事项

1. **阶段范围边界**：`ToolSet` 仅提供轻量集合管理与定义汇聚，不包含执行分发、未知工具错误封装、权限策略（`ToolPolicy`）、审批、并行调度、MCP/远程工具管理、事件通知或持久化/Codec。
2. **可变性与名称稳定性**：`ToolSet` 为普通单线程可变集合，不内置并发锁或请求期快照；工具注册期间的 `tool.definition.name` 稳定性由调用方保证，不在集合内冻结或重校验定义对象。
3. **未验证事项**：仓库未配置独立静态类型检查器（`mypy`/`pyright`），未运行独立静态类型检查；Core + Provider + `ToolSet` 集成测试及 Example 均基于 `httpx.MockTransport` 离线验证，未调用真实远端模型 API。
4. **验收状态**：本报告仅记录实际实现与验证证据，不代表 Phase 3.2 已验收；提交至 `agent-rebuild` 分支供代码评审与项目负责人确认。
