# Phase 8 Agent Orchestration 实施报告

`agent-rebuild` 基线 `5f401ba`，实现提交 `9a43fc2`，待 Review。已确认 Core Runtime Bindings `0cdc526`、Tool Default Policy `b0c5b71`、Phase 7 `c32dde4` 均在基线历史中。

## 实现

`autoagent.agent.orchestration` 包含 4 个文件共 816 行，公开 14 个对象。未增加依赖、修改锁文件、Agent 包根、Core 源码或正式契约。新增根目录跨包测试 852 行、离线示例 96 行。三平台工作流均运行根测试与示例。

- `AgentDeps` 经 Core 的 `RuntimeAPI.current().bindings` 在 Operator 内解析，优先于 Builder 的 `defaults`。同步 Hook 只读取输入、输出与 Context。外部通过 `agent_initial_context` 和 `extract_agent_history` 衔接各 Turn，负责资源、会话并发与持久化。
- `build_agent_workflow` 产出六节点静态图。实测编译结果只有一个自然循环，包含 `prepare_request`、`llm_call`、`tools_execute` 和 `evaluate_completion`，唯一回边为 `evaluate_continue`。入口 `start` 先修复悬挂调用，再追加当前输入。出口 `finish` 生成 `AgentOutput`。
- **F3、F6**。准备阶段先窥视信箱，保护候选历史末尾的消息。基础指令含 Skill Catalog，稳定指纹与固定预算排除临时注入。完成注入、压缩及请求构造后，按窥视数量消费，直接返回同步绑定。压缩替换历史并清除旧锚点。独立模型节点复用已准备请求，流式以 `LLMStreamCompleted` 为准，按实际用量和本轮临时开销更新 `AgentState.token_anchor`。
- **F7、F8**。Core Map 按配置并发执行，按调用顺序一次写回结果。仅参数解析的普通异常转换为模型可读错误，权限求值异常交由 Core 记录。审批使用 `ToolApprovalRequest`、`ToolApprovalResponse` 与 `PendingToolApproval`。挂起保存调用及规范化定义的 SHA-256。批准后重新查找、校验定义、重算策略。等待工具期间使用内部 `AgentState` 子类携带完整模型响应，完成判断后恢复普通状态，不额外占用宿主 Context 键。
- **F9、F10**。统一完成判断优先处理步数上限并补齐未执行结果，其次检查待处理消息，再分别进入工具后检查或结构化输出与完成检查。`OutputContract` 控制 Schema 和修复次数，耗尽时抛出 `OutputValidationError`。`StopChecker` 支持同步或异步函数，通过 `StopCheckContext` 和 `StopDecision` 传递判断信息与反馈。
- **事件**。开启时映射输入、信箱或压缩、响应增量、完整响应、审批请求、审批回复、单工具结果、最终输出。信箱消费与压缩同时发生时用 `agent.compaction` 的 `mailbox` 字段携带消息。关闭时所有节点均不配置事件映射器。

## 本地验证

Linux，Python 3.12.16。已在仓库根目录执行 `uv sync --all-packages`。所有模型请求均通过 HTTPX MockTransport 离线完成。

| 验证 | 结果 |
| --- | --- |
| Agent 基础包 | 132 通过，43 跳过 |
| Agent 独立环境，附加 pytest 与 pytest-asyncio | 132 通过，43 跳过 |
| 根目录 `tests/test_agent_workflow.py` | 36 通过 |
| `uv run pytest` 全仓基础安装 | 1055 通过，43 跳过 |
| 同时启用 mcp 与 skills 的全仓回归 | 1097 通过，1 项 Windows 专项跳过 |
| `uv run ruff check .` | 通过 |
| Agent src、包内 tests 及根 tests 的 Ruff 格式检查 | 62 个文件通过 |
| `uv build --package autoagent-agent` | wheel、sdist 构建成功，逐一核对两个包均含 4 个编排文件 |

### 跨包场景

1. 真实 WorkflowCompiler 与 Invocation 驱动 HTTPLLMProvider。覆盖 Chat Completions 的流式与非流式、Responses 的结构化请求、跨 Turn 接续、默认依赖与绑定覆盖、事件启停。
2. 同批即时完成、拒绝与双审批挂起，检查部分结果可见、整批有序提交。执行 checkpoint、unload、from_checkpoint、resume 并验证已完成工具未重跑。覆盖移除、替换、拒批、策略变更、重新绑定后的异常、非法 JSON、缺参、未知工具、并发及超时。
3. 注入或压缩失败、准备期间取消后消息保留。准备期间新消息留到下一轮。工具执行期间插话先于停止检查。挂起时硬取消后由下一 Turn 补齐中断结果。
4. 注入不入历史，核对锚点扣减和替换。长工具输出触发两级压缩，验证历史替换、旧锚点清除和 HTTP 503 重试不重复准备请求。工具定义在重试期间变化时请求保持一致。
5. 验证强类型输出、非法 JSON 或缺字段后的自动修复、耗尽失败、步数上限闭合调用、反馈打回与工具分支停止。
6. 同一 WorkflowIR 并发使用独立依赖，两个 SubWorkflow 共享历史、使用独立状态键并透传审批和流式事件。工具内嵌套独立 Invocation 验证内外 bindings 隔离与恢复。

### 离线示例

`uv run python packages/autoagent-agent/examples/agent_workflow.py` 实际输出如下。

```text
Approval requested: double {"value":21}
The result is 42. (2 model calls)
We doubled 21. (1 model calls)
```

## 验证边界

本次验证覆盖 Core 原生 Checkpoint 的卸载和重新绑定恢复，未引入跨进程存储或宿主级序列化方案。同 Schema 的工具实现替换需由宿主策略管理。信箱按准备成功后再消费的顺序执行，不保证进程在外部消费完成瞬间被强杀时的跨系统事务。未调用真实模型服务。

## 三平台 CI

[实现提交的推送运行](https://github.com/lilislight/autoagent-next/actions/runs/51487467846) 中，[Linux](https://github.com/lilislight/autoagent-next/actions/runs/51487467846/job/159114744031) 和 [Windows](https://github.com/lilislight/autoagent-next/actions/runs/51487467846/job/159114743809) 均通过。核对两平台日志，Agent 基础包 132 通过、43 跳过，跨包编排 36 通过，MCP 专项 7 通过，Skills 专项 40 通过，Core 887 通过。两平台示例输出与本地一致。Linux 另通过三组隔离安装、两组全仓测试、lint、格式检查、构建和可选依赖元数据验证。

**[同一实现提交的完整三平台运行 51487795410](https://github.com/lilislight/autoagent-next/actions/runs/51487795410) 通过**。使用默认矩阵与 Python 3.12，[Linux](https://github.com/lilislight/autoagent-next/actions/runs/51487795410/job/159115817078)、[macOS](https://github.com/lilislight/autoagent-next/actions/runs/51487795410/job/159115817583)、[Windows](https://github.com/lilislight/autoagent-next/actions/runs/51487795410/job/159115817550) 均成功。macOS 日志确认 Agent 基础包 132 通过、43 跳过，包含 Phase 7 回归，Phase 8 根测试 36 通过，示例输出符合预期，MCP、Skills 与 Core 分别 7、40、887 通过。

默认 macOS 任务排队期间，另用仅调整手动运行选项的提交 `f228787` 执行了[Intel macOS、Linux 与 Windows 复验](https://github.com/lilislight/autoagent-next/actions/runs/51488066647)，全部通过。交付时移除临时选项，工作流与已通过默认矩阵的 `9a43fc2` 一致。

## 审查修复 · 2026-12-24

`73e7d2f` 删除上文提到的私有子类 `_AwaitingTools`，改用公开 `AgentState.pending_response` 保存等待工具批次的模型响应。完成判断时将清空该字段与修复计数更新合并提交，新 Turn 默认从空值开始，未新增 Context 键。

并行审批回归在原实现上复现了类型不符。修复后将挂起 Checkpoint 的状态经 `AgentState.model_validate_json(state.model_dump_json())` 往返并替换，恢复双审批成功，下一轮准备请求时及终态均确认字段为空。验证范围为该状态字段所在的公开模型，未测试整个 Checkpoint 的跨进程传输。

本地基础包与隔离包各 132 通过、43 跳过，全仓 1055 通过、43 跳过。启用 mcp 和 skills 后全仓 1097 通过、1 跳过。Ruff lint、格式检查（62 个文件）、wheel 与 sdist 构建、离线示例均通过。 [GitHub Actions](https://github.com/lilislight/autoagent-next/actions/runs/51507421491) 与[同提交复验](https://github.com/lilislight/autoagent-next/actions/runs/51507568459) 的 Linux、Windows 均通过，记录时 macOS 仍在排队。

## 合并前收口修复 · 2026-12-25

完成合入 `main` 前的四项收口修复，未新增公开类型，未修改 `packages/autoagent-core/`、`uv.lock` 或只读设计/需求/验收文档：

1. **Checkpoint 全量可直接序列化（R1）**：移除 `orchestration/workflow.py` 中节点间传递的私有 `@dataclass`（`_Start`、`_Prepared`、`_Reply`、`_Completion`），将准备阶段的压缩摘要元数据就地展开为原生 `dict`（消除内部引用的 `CompactionResult` dataclass），并将 `StopCheckContext` 移至 `evaluate_completion` 算子内部按需构造；同步更新 `events.py` 读取原生字典载荷。在 `tests/test_agent_workflow.py` 新增跨 `created`、`paused`（覆盖 `prepare_request` 信箱+压缩后暂停、`llm_call` 重试退避暂停、回边前暂停、`llm_call` 后暂停及 `finish` 前暂停）与 `suspended` 三类稳定边界的递归类型检查及公开 `Model` JSON 往返恢复回归，确认任意稳定边界 `checkpoint()` 不含任何私有类或 Agent `@dataclass`。
2. **单轮交错 `Reasoning` / `Assistant` / `ToolCall` 兼容（C1）**：调整 `context/history.py` 中 `_units()` 的闭合条件，允许工具结果回填开始前在同一模型输出轮次内交错出现 `LLMReasoning`、`LLMMessage(role="assistant")` 与 `LLMToolCall`。补充 `test_context.py` 切分/校验/悬挂修复回归及 `tests/test_agent_workflow.py` 基于 `ResponsesAdapter` 的跨 Turn 端到端回归。
3. **独立 `history_key` 多 Agent `SubWorkflow` 直连保护（C2）**：`start_input` 仅在确认目标 `history_key` 已包含上游 `AgentOutput` 提交内容（含步数上限闭合工具结果场景）时才忽略该 `AgentOutput`；独立 `history_key` 直连且未承接上游输出时由入口明确抛出 `TypeError`，避免静默发送空消息列表。补充空历史报错、陈旧历史报错、桥接节点接力及共享历史步数上限交接回归。
4. **Ruff 格式检查对齐（C3）**：在根 `pyproject.toml` 配置 `[tool.ruff.format] exclude = ["**/docs/**/*.md"]`，使直接执行 `uv run ruff format --check .` 与 CI 行为一致且不触碰只读文档。

本地验证（Linux, CPython 3.12.16）：Agent 基础包与隔离基础安装各 133 通过 / 43 跳过，隔离 `mcp` 139 通过 / 37 跳过，隔离 `skills` 169 通过 / 7 跳过，根 `tests/test_agent_workflow.py` 39 通过；全仓基础安装 1059 通过 / 43 跳过，双 extra 全仓 1101 通过 / 1 跳过；`uv run ruff check .`、`uv run ruff format --check .`（173 个文件）、`uv build --package autoagent-agent` 及全部 9 个独立离线示例均通过。收口提交 `828142f` 的[三平台 GitHub Actions CI #51702946944](https://github.com/lilislight/autoagent-next/actions/runs/51702946944)（[Linux](https://github.com/lilislight/autoagent-next/actions/runs/51702946944/job/159828481033)、[macOS](https://github.com/lilislight/autoagent-next/actions/runs/51702946944/job/159828480714)、[Windows](https://github.com/lilislight/autoagent-next/actions/runs/51702946944/job/159828481026)）全部通过。未发起真实远端 LLM 网络请求。
