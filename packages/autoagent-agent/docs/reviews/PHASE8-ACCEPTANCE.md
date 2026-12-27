# Phase 8 — Agent Orchestration 最终验收

- 日期：2026-12-24 初版验收；2026-12-27 合并前收口修复复审验收，负责人确认正式验收并授权同步最新 Core `main` 后将 `agent-rebuild` 合入 `main`。
- 分支：`agent-rebuild`；基线 `5f401ba`（已合入 Core Runtime Bindings `0cdc526`、Tool Default Policy `b0c5b71`、Phase 7 `c32dde4`）；初版实现 `9a43fc2`；审查修复 `73e7d2f`；合并前收口提交 `828142f`。
- 依据：[PHASE8.md](../requirements/PHASE8.md)、[PHASE7.md](../requirements/PHASE7.md)、[实施报告](../reports/REPORT-PHASE8-ORCHESTRATION.md)、DESIGN §11–12、AD-013/020/022–025、Core [RUNTIME-BINDINGS-ACCEPTANCE.md](../../../autoagent-core/docs/reviews/RUNTIME-BINDINGS-ACCEPTANCE.md)。
- **结论：Phase 8 及合并前收口修复已全部验收，`autoagent-agent` 计划内 Phase 1–8 v1 功能域正式收官。**

## 1. 源码与契约核对

`autoagent.agent.orchestration` 包含 4 个文件（`__init__.py`、`models.py`、`events.py`、`workflow.py`），公开 14 个符号，零新增第三方依赖，包根保持轻量，未触碰 Core 生产源码、锁文件或只读正式文档：

- **6 节点单回边拓扑**：`build_agent_workflow` 编译产出 6 个节点、唯一自然循环区域 `{prepare_request, llm_call, tools_execute, evaluate_completion}` 与唯一 Back Edge `evaluate_continue`，兼容跨会话并发复用与 `SubWorkflow` 嵌套组合。
- **状态与依赖分离（AD-023）**：Turn 内工作历史与 `AgentState` 存放在 `Invocation.context`，不可序列化活体能力经 `AgentDeps` + Core `Runtime Bindings` 注入；提供无状态 `agent_initial_context` / `extract_agent_history` 辅助函数，不内置宿主 Session 管理、并发锁、队列或持久化。
- **F3 / F6（稳定前缀锚点与防丢失消费）**：`prepare_request` 仅基于稳定前缀计算 `request_fingerprint` 与 `fixed_overhead_tokens`，采用 `mailbox.peek()` → 注入/压缩（保护 `peeked` 尾部项）→ 组装冻结请求 → 返回前最后一步 `mailbox.drain(limit=len(peeked))` 顺序，消除注入/压缩异常或取消时的消息丢失窗口；`llm_call` 独立重试不重跑压缩与信箱消费，按实际用量与本轮 `ephemeral_tokens` 更新 `TokenAnchor`。
- **F7 / F8（审批安全与异常分离）**：`tools_execute` 通过 Core `Map` 并发执行并按调用序原子写回；有策略配置时先独立 `parse_arguments` 仅将普通 `Exception` 转为错误 `LLMToolResult`，再传 `parsed_args` 调用 `evaluate_tool_policy` 使 Resolver/Policy 异常原样传播；`ask` 挂起保存可序列化 `PendingToolApproval(call, definition_hash)`，`after_approval` 恢复依次校验工具存在、规范化定义 SHA-256 一致且重算策略不为 `deny`。
- **F9 / F10（统一完成闸门优先级）**：`evaluate_completion` 统一按 ① `max_steps` 硬上限（未执行 `tool_calls` 自动补齐 `[Not executed: maximum step limit reached]` 确保正常终态历史通过 `validate_tool_history()`）→ ② 双分支统一先 `mailbox.has_pending()` 窥视 → ③ `OutputContract` 校验/紧凑错误自动修复/耗尽抛 `OutputValidationError` → ④ `StopChecker` 顺序裁决。
- **事件映射与示例**：`user_events=True` 完整映射 8 类呈现事件（压缩与信箱同时发生时通过 `agent.compaction` 携带 `mailbox`），关闭时零采集；新增离线可运行示例 `packages/autoagent-agent/examples/agent_workflow.py`。

## 2. 审查修复与合并前收口

### 2.1 首轮审查修复（`73e7d2f`，2026-12-24）

首轮 Review 指出初版 `9a43fc2` 在 `llm_call -> tools_execute` 路径使用未导出私有子类 `_AwaitingTools(AgentState)` 携带 `response`，会影响后续 `autoagent-host` 对 `suspended` Checkpoint 执行公开类型 JSON 编解码。实现方在 `73e7d2f` 于公开 `AgentState` 新增 `pending_response: LLMResponse | None = None`，移除 `_AwaitingTools`，并补充 `AgentState.model_validate_json(...)` 往返恢复回归。

### 2.2 合并前全量审查收口（`828142f`，2026-12-25 / 2026-12-27 复审验收）

依据外部全量审查报告，实现方在 `828142f` 完成 4 项合并前收口（不新增公开类型，不修改 Core 源码或只读文档），经逐行源码与测试复审确认全部通过：

1. **Checkpoint 全量可直接序列化（R1，`orchestration/workflow.py`、`events.py`）**：彻底移除节点间传递的 4 个私有 `@dataclass`（`_Start`、`_Prepared`、`_Reply`、`_Completion`）及对 `CompactionResult` dataclass 的内部持有，全部改用原生 `dict` 与公开 Pydantic `Model`；`StopCheckContext` 移至 `evaluate_completion` 算子内部构造。新增覆盖 `created`、多位置 `paused`（含压缩后、重试退避、回边前等）与 `suspended` 共 7 个稳定边界的递归类型检查与公开 `Model` JSON 往返恢复回归。
2. **单轮交错 `Reasoning` / `Assistant` / `ToolCall` 兼容（C1，`context/history.py`）**：调整 `_units()` 闭合条件，允许工具结果回填开始前在同一模型响应轮次内交错出现 `LLMReasoning`、`LLMMessage(role="assistant")` 与 `LLMToolCall`（适配真实 OpenAI Responses API 推理模型多工具输出），补充 `test_context.py` 与基于 `ResponsesAdapter` 的跨 Turn 端到端压缩回归。
3. **独立 `history_key` 多 Agent `SubWorkflow` 直连保护（C2，`orchestration/workflow.py`）**：新增 `_shared_history_has_output()` 校验，`start_input` 仅在目标历史确实已承接上游 `AgentOutput`（含 `max_steps` 闭合结果与工具后 `stop_checker` 场景）时忽略该输出；独立 `history_key` 直连未配桥接节点时明确抛出 `TypeError`，避免静默发送空消息列表。
4. **Ruff 格式检查对齐（C3，根 `pyproject.toml`）**：在 `[tool.ruff.format]` 排除 `**/docs/**/*.md`，使根目录 `uv run ruff format --check .` 与 CI 行为完全一致。

## 3. 验证证据与范围边界

Review 逐行核对了 `orchestration/`、`context/history.py`、`test_context.py`、根目录 `tests/test_agent_workflow.py`（39 项跨包端到端测试）、`examples/agent_workflow.py` 与实施报告；未在审查环境独立重跑测试或调用真实远端模型 API（根 `pyproject.toml` 变更结合报告与 CI 结果核验）。实现方报告的验证证据如下：

| 检查项 | 结果 |
| --- | --- |
| 最终收口本地验证（`828142f`） | Agent 基础与隔离各 **133 passed / 43 skipped**；隔离 `mcp` 139 / 37、`skills` 169 / 7；根 `tests/test_agent_workflow.py` **39 passed**；全仓基础 **1,059 passed / 43 skipped**；双 extra 全仓 **1,101 passed / 1 skipped**（Windows 专属） |
| 静态检查、构建与示例（`828142f`） | `uv run ruff check .`、`uv run ruff format --check .`（173 文件）、sdist/wheel 构建及全部 9 个独立离线示例均通过 |
| 最终收口三平台 CI（`828142f`） | [Run #51702946944](https://github.com/lilislight/autoagent-next/actions/runs/51702946944)（[Linux](https://github.com/lilislight/autoagent-next/actions/runs/51702946944/job/159828481033) / [macOS](https://github.com/lilislight/autoagent-next/actions/runs/51702946944/job/159828480714) / [Windows](https://github.com/lilislight/autoagent-next/actions/runs/51702946944/job/159828481026)）**全部通过** |
| 历史初版与首轮修复 CI（`9a43fc2` / `73e7d2f`） | 初版三平台 [Run #51487795410](https://github.com/lilislight/autoagent-next/actions/runs/51487795410) 与 Intel macOS [Run #51488066647](https://github.com/lilislight/autoagent-next/actions/runs/51488066647) 全绿；`73e7d2f` 经 [Run #51507421491](https://github.com/lilislight/autoagent-next/actions/runs/51507421491) / [#51507568459](https://github.com/lilislight/autoagent-next/actions/runs/51507568459) Linux 与 Windows 验证，后由 `828142f` 完整三平台全绿覆盖 |

**验证边界与联调提示**：
- 跨包测试全部基于 `httpx.MockTransport` 离线完成，真实远端 LLM API 联调与跨进程完整 Checkpoint Codec 持久化归后续真实联调及 `autoagent-host` 阶段验证（推理模型作摘要模型时建议配置轻量非推理 `summary_model` 或增大 `summary_max_output_tokens`；Responses API 无状态 `store=False` 时调用方按需传入 `include=["reasoning.encrypted_content"]`）。
- 共享 `history_key` 的多 `SubWorkflow` 接力由 `start_input` 校验历史承接后自动忽略上游 `AgentOutput`；使用独立 `history_key` 串联时须通过桥接节点提取 `AgentOutput.text`，否则入口抛出 `TypeError`。

## 4. 里程碑收口与集成授权

`autoagent-agent` 既定 Phase 1–8 v1 功能域及合并前收口（`828142f`）全部验收完成，转入稳定维护与按需增量模式（后续多厂商协议 Adapter、Embedding Provider、内置工具 Rules / Environment 等按需增补）。负责人授权在同步已验收 Core `main`（`5fde2e5`）后将 `agent-rebuild` 合入 `main`，统一冻结为后续 `autoagent-host` 与上层应用的稳定基线。
