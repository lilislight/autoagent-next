# Phase 3.3 实现与验证报告 — 函数式 Tool Policy（`agent-rebuild`）

> 状态：已完成 `agent-rebuild` 分支 Phase 3.3 函数式 Tool Policy 实现、单元测试、真实 `autoagent-core` + `HTTPLLMProvider` 条件分支集成验证及可运行 Example，提交供代码评审与项目负责人验收（本报告不代表最终验收）。
>
> 需求基线：`2b02d85`（基于已验收 Phase 3.1 / Phase 3.2 提交 `b4d8c9b`）
>
> 依据文档：仓库根目录 `AGENTS.md`、`packages/autoagent-agent/AGENTS.md`、[DESIGN.md](../DESIGN.md) §6.2–6.4、§6.8、[DECISIONS.md](../DECISIONS.md) AD-007、[PHASE3.3.md](../requirements/PHASE3.3.md)。

---

## 1. 实际实现摘要

严格遵循 [DESIGN.md](../DESIGN.md) §6.2–6.4、§6.8、AD-007 与 [PHASE3.3.md](../requirements/PHASE3.3.md)，仅新增 `tools/policy.py` 并更新 `tools/base.py`、`tools/function.py`、`tools/__init__.py` 与对应测试/示例；未修改已验收的 `tools/toolset.py`、`models/`、`providers/`、`packages/autoagent-core/`、`pyproject.toml`、`uv.lock` 或任何只读文档，未新增任何依赖。

### 1.1 文件变更与代码规模

| 文件 | 变更类型 | 行数 | 说明 |
| --- | --- | ---: | --- |
| `packages/autoagent-agent/src/autoagent/agent/tools/policy.py` | 新增 | 118 | `ToolAction`、`ToolDecision`、`ToolOperation`、`PolicyContext`、`PolicyResult`、`ToolPolicy`、`OperationResolver` 与 `evaluate_tool_policy` |
| `packages/autoagent-agent/src/autoagent/agent/tools/base.py` | 更新 | 20 | `Tool` Protocol 增加 `policies`、`operation_resolver` 与 `parse_arguments(call)` |
| `packages/autoagent-agent/src/autoagent/agent/tools/function.py` | 更新 | 181 | `FunctionTool` 支持 `policies`/`operation_resolver` 绑定，提取 `parse_arguments` 供权限与 `ainvoke` 复用 |
| `packages/autoagent-agent/src/autoagent/agent/tools/__init__.py` | 更新 | 30 | 导出全部 12 个公开符号（原有 4 个 + 新增 8 个 Policy 契约符号） |
| `packages/autoagent-agent/tests/test_tools_policy.py` | 新增 | 555 | 6 组单元测试，覆盖参数解析、绑定、同步/异步 Resolver 与 Policy、合并/默认回退、快速路径/异常/取消及 JSON 往返 |
| `packages/autoagent-agent/tests/test_tools_toolset.py` | 更新 | 189 | 迁移 `_CustomTool` 测试辅助类以满足扩展后的 `Tool` Protocol |
| `packages/autoagent-agent/tests/test_tools_function.py` | 更新 | 350 | 仅更新导入隔离测试中 `tools.__all__` 预期符号集合，保留全部 Phase 3.1 行为测试 |
| `tests/test_tools_core_integration.py` | 扩展 | 589 | 保留 Phase 3.1/3.2 测试，新增真实 Core `Workflow`/`Condition` 分支下的 `ToolPolicy` 集成测试 |
| `packages/autoagent-agent/examples/tools_core_workflow.py` | 扩展 | 406 | 扩展展示 `ToolSet` + `ToolPolicy` + Core `Condition` 分支、默认回退与动态策略绑定 |

当前 `src/autoagent/agent/tools/` 全部源码合计 **390 行**（`base.py` 20 + `function.py` 181 + `policy.py` 118 + `toolset.py` 41 + `__init__.py` 30）。

### 1.2 核心契约落实

- **数据与协议解耦**：`ToolDecision` 与 `ToolOperation` 继承既有 Pydantic `Model` 并使用 `pydantic.JsonValue`，支持原生 JSON 往返；`PolicyContext` 为单次判断的普通临时 `@dataclass`，直接传递原 `LLMToolDefinition`、原生 `args`（含嵌套 `BaseModel`/`Enum`/默认值，不做 JSON 投影或深拷贝）、完整 `operations` 列表及调用方原 `context` Mapping（`None` 时为空字典）。`policy.py` 仅在 `TYPE_CHECKING` 块引用 `Tool`，避免与 `base.py` 循环导入。
- **工具绑定与参数解析**：`FunctionTool.__init__` 对 `policies` 做一次 `list(policies)`，保证每个工具拥有独立列表且共享函数对象；保留 `@tool` 直接装饰写法与动态增删/替换属性能力。`parse_arguments(call)` 复用原有 JSON Object 解析、Pydantic 校验（`extra="forbid"`）和真实 Python kwargs 提取逻辑，解析失败直接传播原生异常（`JSONDecodeError`、`ValidationError`、`ValueError`）；`ainvoke` 调用 `parse_arguments` 并将上述异常保持为原有 `is_error=True` 的可读 `LLMToolResult`，不隐式评估 Policy。
- **权限求值与默认回退**：
  - 快速路径：`tool.policies` 为空且 `default_policy is None` 时直接返回 `ToolDecision(action="allow")`，跳过 `parse_arguments` 与 `operation_resolver`。
  - 其他路径：调用一次 `parse_arguments` 与可选 `operation_resolver`（通过 `inspect.isawaitable` 统一支持同步返回值与异步 Awaitable），构造一次 `PolicyContext`，按绑定顺序串行执行全部 `policies`（不短路、不逐 Operation 重复调用）。
  - 决策合并：忽略 `None`（未匹配），所有显式决策按 `deny > ask > allow` 合并，仅将最高优先级决策的非空 `reason` 按绑定顺序以 `"; "` 拼接（无非空理由则为 `None`）。
  - 默认回退：仅当全部绑定 Policy 未匹配（或为空列表）时调用一次 `default_policy`；若返回 `None` 抛出 `ValueError`；未提供 `default_policy` 则回退 `allow`。`default_policy` 不参与已匹配决策的优先级竞争。
  - 异常与取消边界：参数解析、Resolver、Policy 与 Default Policy 中的异常及 `asyncio.CancelledError` 直接传播，不吞异常、不回退 `allow`，且不在 evaluator 内执行工具。
- **严格排除范围外内容**：未实现声明式规则引擎、`PreparedToolCall`、JSON Facts 投影、`OperationSchema`、动态默认值一致性缓存、审批/挂起系统、并发锁/快照或 Codec。

---

## 2. 测试覆盖、Core 集成证据与示例

1. **包单元测试（`packages/autoagent-agent/tests/test_tools_policy.py`，6 组用例）**：
   - `parse_arguments` 原生值与错误边界：验证嵌套 `BaseModel`、`Enum`、类型转换与默认值保留；验证非法 JSON、非 Object、额外字段均在 `parse_arguments` 抛出原生异常且不执行工具函数，而 `ainvoke` 保持既有错误 `LLMToolResult`。
   - 工具绑定与自定义 Protocol：验证生成器构造独立 `policies` 列表、函数共享、动态 `append`/`remove`/替换、`@tool` 后绑定 `policies` 与 `operation_resolver`，以及非 `FunctionTool` 的 `_CustomProtocolTool` 直接配合 `ToolSet` 与 `evaluate_tool_policy` 使用。
   - 权限输入与同步/异步 Resolver：验证异步多 Operation、同步空列表及无 Resolver 场景，断言 Resolver 仅调一次、Policy 仅调一次并收到完整 `operations`、`tool.definition` 同一对象、原生 `args` 及原 `context` 引用（`None` 时为空字典）。
   - 多 Policy 合并与默认回退：验证 `deny`/`ask`/`allow`/`None` 混合及全部顺序执行（`deny` 不短路）、同级非空 `reason` 按序拼接、低优先级 `reason` 不混入、空理由归一为 `None`、已匹配 `allow` 不触发 `default_policy`、全 `None` 触发同步/异步 `default_policy` 或回退 `allow`、`default_policy` 返回 `None` 抛 `ValueError`。
   - 快速路径、异常、取消与 `ainvoke` 隔离：验证无配置时跳过解析（即使非法 JSON）与 Resolver；验证仅配置 `default_policy` 时正常解析并调用 Resolver；验证解析/Resolver/Policy/Default 异常与 `CancelledError` 均直接传播且不执行工具；验证直接调用 `ainvoke` 不隐式评估 `deny` Policy。
   - Pydantic JSON 往返：验证 `ToolDecision`、`ToolOperation`（含嵌套 `JsonValue` `attributes`）及包含 `LLMToolCall`/`LLMToolResult` 的组合模型完成 `model_dump_json()` -> `model_validate_json()` 往返并恢复具体类型。
2. **真实 Core + Provider + `ToolSet` + `ToolPolicy` 跨包集成（`tests/test_tools_core_integration.py::test_tool_policy_branching_default_fallback_and_dynamic_binding_in_core_workflow`）**：
   - 使用真实 `autoagent-core` `Workflow`/`Invocation`/`Node`/`Edge`/`Operator`/`Condition` 与 `HTTPLLMProvider(ChatCompletionsAdapter())` + `httpx.MockTransport`，组合 `ToolSet` 与带 `OperationResolver`/`policies` 的 `FunctionTool`。
   - 依次验证 3 条真实工作流分支：（1）仅绑定 `block_secret_policy` 时普通笔记触发 `default_ask_policy` 走 `ask` 分支且不执行工具；（2）动态追加 `allow_editor_policy` 后同一流程走 `allow` 分支执行真实 `ainvoke` 并将结果回传 Turn 2 LLM；（3）写入 `"secret"` 时 `deny` 覆盖 `allow` 走 `deny` 分支且不执行工具。
3. **可运行离线 Example（`packages/autoagent-agent/examples/tools_core_workflow.py`）**：
   - 在既有 Phase 3.1/3.2 演示基础上增加真实 Core `Condition` 分支的 `ToolPolicy` 演示，完整输出默认 `ask` 回退、动态绑定后 `allow` 执行与 `deny` 拦截结果。

---

## 3. 实际验证结果

验证环境：Ubuntu Linux x86_64、`CPython 3.12.16`、`uv 0.13.12`、`httpx 0.29.0`、`pydantic 2.14.4`、`pytest 9.2.0`、`ruff 0.17.6`。

| 检查项 | 执行命令 | 结果 | 说明 |
| --- | --- | --- | --- |
| 依赖同步 | `uv sync --all-packages` | 通过（exit 0） | 无依赖与 lockfile 变动 |
| 包单元测试 | `uv run pytest packages/autoagent-agent/tests` | 通过（46 passed, 0 warnings） | Phase 1 (9) + Phase 2.1 (10) + Phase 2.2 (7) + Phase 2.3 (5) + Phase 3.1 (6) + Phase 3.2 (3) + Phase 3.3 (6) |
| 隔离包测试 | `uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests` | 通过（46 passed, 0 warnings） | 独立包依赖隔离验证通过 |
| 全量工作区测试 | `uv run pytest` | 通过（724 passed, 0 warnings） | 46 项 agent + 9 项根 `tests/` Core 集成 + 669 项简化 `autoagent-core` |
| Lint 检查 | `uv run ruff check .` | 通过（All checks passed!） | 全仓 0 lint 问题 |
| 本次变更格式检查 | `uv run ruff format --check packages/autoagent-agent/src packages/autoagent-agent/tests packages/autoagent-agent/examples tests/` | 通过（41 files already formatted） | 全部代码、测试与示例格式合规 |
| 全仓格式检查 | `uv run ruff format --check .` | 退出码 1（7 处既有只读文档差异） | 见下方披露，未修改任何只读文档 |
| 包构建 | `uv build --package autoagent-agent` | 通过（sdist + wheel） | 构建产物正常，验证后已清理 `dist/` |
| 可运行 Examples | `uv run python -W error` 运行全部 5 个示例 | 全部通过（exit 0, 0 warnings） | 含扩展后的 `tools_core_workflow.py` |

> **已有无关格式问题披露**：`uv run ruff format --check .` 报告的 7 处差异均来自既有只读 Markdown 文档的代码块格式（`packages/autoagent-agent/docs/requirements/PHASE3.3.md`、`packages/autoagent-agent/docs/reviews/PHASE1-REVIEW.md`、`packages/autoagent-core/docs/DESIGN.md`、`packages/autoagent-core/docs/requirements/PHASE4.2.md`、`packages/autoagent-core/docs/requirements/PHASE4.3.1.md`、`packages/autoagent-core/docs/reviews/CORE-SIMPLIFICATION-REVIEW-FIX.md`、`packages/autoagent-core/docs/reviews/PHASE3.1-SEMANTICS-REVIEW.md`），遵循 `AGENTS.md` 未作改动。

---

## 4. 已知限制与未验证事项

1. **阶段范围边界**：本阶段仅提供函数式权限判断与工具策略绑定，不包含声明式规则引擎、审批/挂起运行时（`Suspension` 编排）、并行调度或持久化 Codec；`ask`/`deny` 分支处理、审批后重新授权及未知工具错误封装由上层调用方或后续 Phase 4 编排负责。
2. **两次解析与并发修改语义**：`evaluate_tool_policy` 与 `ainvoke` 各自调用一次 `parse_arguments`，不缓存有效参数，也不处理含动态默认值的非确定性参数差异；`tool.policies` 与 `operation_resolver` 为普通可变属性，无并发锁或评估期快照，调用方不应在单次在途评估期间原地修改其依赖的策略列表。
3. **未验证事项**：仓库未配置独立静态类型检查器（`mypy`/`pyright`），未运行独立静态类型检查；Core + Provider + `ToolPolicy` 集成测试与 Example 均基于 `httpx.MockTransport` 离线运行，未发起真实远端 API 请求。
4. **验收状态**：本报告仅记录实际实现与验证证据，不代表 Phase 3.3 已验收；提交并推送至 `agent-rebuild` 后停止，等待代码评审与项目负责人确认，不推进 Phase 4。
