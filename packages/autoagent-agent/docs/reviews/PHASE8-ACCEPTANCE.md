# Phase 8 — Agent Orchestration 最终验收

- 日期：2026-12-24；负责人确认正式验收，并授权将 `agent-rebuild` 合入 `main`。
- 分支：`agent-rebuild`；基线 `5f401ba`（已合入 Core Runtime Bindings `0cdc526`、Tool Default Policy `b0c5b71`、Phase 7 `c32dde4`）；初版实现 `9a43fc2`；审查修复 `73e7d2f`。
- 依据：[PHASE8.md](../requirements/PHASE8.md)、[实施报告](../reports/REPORT-PHASE8-ORCHESTRATION.md)、DESIGN §11–12、AD-013/020/022–025、Core [RUNTIME-BINDINGS-ACCEPTANCE.md](../../../autoagent-core/docs/reviews/RUNTIME-BINDINGS-ACCEPTANCE.md)。
- **结论：Phase 8 已验收，`autoagent-agent` 计划内 Phase 1–8 功能域全部收口。**

## 1. 源码与契约核对

`autoagent.agent.orchestration` 包含 4 个文件（`__init__.py`、`models.py`、`events.py`、`workflow.py`），公开 14 个符号，零新增第三方依赖，包根保持轻量，未触碰 Core 生产源码、锁文件或只读正式文档：

- **6 节点单回边拓扑**：`build_agent_workflow` 编译产出 6 个节点、唯一自然循环区域 `{prepare_request, llm_call, tools_execute, evaluate_completion}` 与唯一 Back Edge `evaluate_continue`，兼容跨会话并发复用与 `SubWorkflow` 嵌套组合。
- **状态与依赖分离（AD-023）**：Turn 内工作历史与 `AgentState` 存放在 `Invocation.context`，不可序列化活体能力经 `AgentDeps` + Core `Runtime Bindings` 注入；提供无状态 `agent_initial_context` / `extract_agent_history` 辅助函数，不内置宿主 Session 管理、并发锁、队列或持久化。
- **F3 / F6（稳定前缀锚点与防丢失消费）**：`prepare_request` 仅基于稳定前缀计算 `request_fingerprint` 与 `fixed_overhead_tokens`，采用 `mailbox.peek()` → 注入/压缩（保护 `peeked` 尾部项）→ 组装冻结请求 → 返回前最后一步 `mailbox.drain(limit=len(peeked))` 顺序，消除注入/压缩异常或取消时的消息丢失窗口；`llm_call` 独立重试不重跑压缩与信箱消费，按实际用量与本轮 `ephemeral_tokens` 更新 `TokenAnchor`。
- **F7 / F8（审批安全与异常分离）**：`tools_execute` 通过 Core `Map` 并发执行并按调用序原子写回；有策略配置时先独立 `parse_arguments` 仅将普通 `Exception` 转为错误 `LLMToolResult`，再传 `parsed_args` 调用 `evaluate_tool_policy` 使 Resolver/Policy 异常原样传播；`ask` 挂起保存可序列化 `PendingToolApproval(call, definition_hash)`，`after_approval` 恢复依次校验工具存在、规范化定义 SHA-256 一致且重算策略不为 `deny`。
- **F9 / F10（统一完成闸门优先级）**：`evaluate_completion` 统一按 ① `max_steps` 硬上限（未执行 `tool_calls` 自动补齐 `[Not executed: maximum step limit reached]` 确保正常终态历史通过 `validate_tool_history()`）→ ② 双分支统一先 `mailbox.has_pending()` 窥视 → ③ `OutputContract` 校验/紧凑错误自动修复/耗尽抛 `OutputValidationError` → ④ `StopChecker` 顺序裁决。
- **事件映射与示例**：`user_events=True` 完整映射 8 类呈现事件（压缩与信箱同时发生时通过 `agent.compaction` 携带 `mailbox`），关闭时零采集；新增离线可运行示例 `packages/autoagent-agent/examples/agent_workflow.py`。

## 2. 审查修复（`73e7d2f`）

首轮 Review 指出初版 `9a43fc2` 在 `llm_call -> tools_execute` 路径使用未导出私有子类 `_AwaitingTools(AgentState)` 携带 `response`，会导致未来 `autoagent-host` 基于公开类型表对 `suspended` Checkpoint 执行跨进程 JSON 序列化/反序列化时产生耦合或校验失败。

实现方在 `73e7d2f` 完成定向收口：
- 在公开 `AgentState` 新增 `pending_response: LLMResponse | None = None`，彻底移除 `_AwaitingTools`；
- `bind_response` 仅在进入 `tools_execute` 路径写入 `pending_response`，`completion_input` 直接读取，`bind_completion` 合并清空为 `None`，新 Turn 经 `start` 默认归零；
- `tests/test_agent_workflow.py` 补充回归：校验 `suspended` Checkpoint 中 `type(state) is AgentState`、经 `AgentState.model_validate_json(state.model_dump_json())` 完整 JSON 往返替换后恢复双审批成功，且下一轮 `prepare_request` 与终态 `pending_response` 均为 `None`。

## 3. 验证证据与范围边界

Review 逐行核对了 `orchestration/` 全部 4 个生产文件、根目录 `tests/test_agent_workflow.py`（36 项跨包端到端测试）、`examples/agent_workflow.py` 与实施报告；未在审查环境独立重跑测试或调用真实远端模型 API。实现方报告的验证证据如下：

| 检查项 | 结果 |
| --- | --- |
| 本地验证（`73e7d2f`） | Agent 基础与隔离各 132 passed / 43 skipped；根 `tests/test_agent_workflow.py` 36 passed；全仓基础 1055 passed / 43 skipped；双 extra 全仓 1097 passed / 1 skipped（Windows 专属） |
| 静态检查、构建与示例（`73e7d2f`） | Ruff lint、62 文件格式检查、sdist/wheel 构建及 `examples/agent_workflow.py` 均通过 |
| 初版完整三平台 CI（`9a43fc2`） | [Run #51487795410](https://github.com/lilislight/autoagent-next/actions/runs/51487795410)（Linux / macOS / Windows）与 Intel macOS 复验 [Run #51488066647](https://github.com/lilislight/autoagent-next/actions/runs/51488066647) 全部通过：各平台 Core 887、Agent 基础 132、根编排 36、MCP 7、Skills 40 与全部示例通过 |
| 审查修复 CI（`73e7d2f`） | [Run #51507421491](https://github.com/lilislight/autoagent-next/actions/runs/51507421491) 与 [Run #51507568459](https://github.com/lilislight/autoagent-next/actions/runs/51507568459) 的 Linux 与 Windows 全部通过；记录时 macOS 处于 GitHub Runner 排队，因本次仅为纯 Python/Pydantic 公开字段收敛无平台相关逻辑，负责人确认接受验收 |

**验证边界与非阻塞说明**：
- 跨包测试全部基于 `httpx.MockTransport` 离线完成，真实远端 LLM API 联调与跨进程完整 Checkpoint Codec 持久化归后续真实联调及 `autoagent-host` 阶段验证。
- 共享 `history_key` 的多 `SubWorkflow` 接力由 `start_input` 自动忽略上游 `AgentOutput` 避免重复写入；使用独立 `history_key` 串联时由调用方通过桥接节点提取 `AgentOutput.text`。

## 4. 里程碑收口与集成授权

`autoagent-agent` 既定 Phase 1–8 v1 功能域全部验收完成，转入稳定维护与按需增量模式（后续多厂商协议 Adapter、Embedding Provider、内置工具 Rules / Environment 等按需增补）。负责人授权将 `agent-rebuild` 合入 `main`，供后续 `autoagent-host` 与上层应用直接消费。
