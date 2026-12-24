# AutoAgent Agent — 开发路线图

## 1. 定位与维护

`autoagent-agent` 是构建在 `autoagent-core` 之上的通用 Agent 基础设施包，与具体宿主应用（独立 Coding Agent、桌面/CLI 客户端、中心化平台）解耦。完整架构设计见 [DESIGN.md](DESIGN.md)，本文件只记录当前阶段范围、里程碑顺序、进度和验收状态。

仅 Plan Agent / Review Agent 在阶段设计、交付进度或验收状态有明确依据时更新；负责人确认后才标为已验收。Phase 编号仅用于组织开发顺序，不构成对外 API 概念。

## 2. 完整功能范围（九个部分）

完整 Agent SDK 吸收原 Harness 的通用能力，不再单独设置 Harness 包。包含 Models、Providers、Tools、Environment、Built-in Tools、MCP、Skills、Context Engineering、Agent Orchestration 九个功能域，具体架构见 DESIGN §2、§4–12 与 AD-008。产品/宿主职责仍排除在本包之外。

## 3. 里程碑总览

| Phase | 名称 | 是否依赖未完工 Core 能力 | 状态 |
| --- | --- | --- | --- |
| 1 | Models | 否 | 已验收（2026-12-10） |
| 2 | Providers | 否 | 2.1–2.3 已验收（2026-12-10） |
| 3 | Tools & Policy | 否 | 3.1–3.3 已验收（3.3：2026-12-14） |
| 4 | Environment & Built-in Tools | 否（基础能力） | 4.1 File Tools 已验收（2026-12-14）；4.2 CommandTools 已独立验收（2026-12-14）；Rules 与独立 Environment 暂缓 |
| 5 | MCP Integration | 否（基础接入） | 已独立验收（2026-12-14） |
| 6 | Skills | 否（独立资源访问） | 已独立验收（2026-12-14） |
| 3 / 5 增量 | Tool `default_policy` 归属调整 | 否 | 已验收（2026-12-24，提交 `b0c5b71`）：[最终验收](reviews/TOOL-DEFAULT-POLICY-ACCEPTANCE.md) |
| 7 | Context Engineering & Mailbox | 否 | 已验收（2026-12-24，提交 `c32dde4`）：[最终验收](reviews/PHASE7-ACCEPTANCE.md) |
| 8 | Agent Orchestration | 是（Core `RUNTIME-BINDINGS` 已验收） | 已验收（2026-12-24，最终提交 `73e7d2f`）：[最终验收](reviews/PHASE8-ACCEPTANCE.md) |

Phase 1–3 编号保持不变。此前尚未开始实现的 Phase 4 编排和 Phase 5 上下文已分别调整为 Phase 8 和 Phase 7；新的 Phase 4–6 对应 Harness 能力。历史文档保留当时编号与语义。

## 4. 阶段规划

### Phase 1 — 模型与多模态契约（`models`）

- **目标**：建立基础、精简、厂商中立且可扩展的统一数据契约，涵盖请求/响应、消息与工具调用/结果项、基础文本与多模态内容、流式 Discriminated Union、Embedding 模型与轻量结构化输出解析。
- **约束**：不依赖 `autoagent-core` 未完工能力，不绑定任何第三方 Provider SDK；使用 Pydantic JSON 往返与当前 Core 原生 Workflow/Stream 验证兼容；保持精简，不做过度防御性校验。
- **状态**：重建实现及真实 Core 集成验证已完成，代码审查通过，负责人于 2026-12-10 确认验收；代码基线 `07d49a0`。
- **资料**：[阶段需求](requirements/PHASE1.md) · [历史初版评审（仅参考）](reviews/PHASE1-REVIEW.md) · [重建实现报告](reports/REPORT-PHASE1-MODELS.md) · [重建最终验收](reviews/PHASE1-REBUILD-ACCEPTANCE.md)。

### Phase 2 — Provider 适配层（`providers`）

- **目标**：统一 LLMProvider 接口，组合 HTTPX AsyncClient 与 Adapter，支持多模型、多协议连接复用；逐步实现实际协议。
- **约束**：使用当前已验收 Models 与 Core，不引入厂商 SDK、模型路由、Registry 或自动 Retry；Embedding Provider 暂缓。
- **Phase 2.1 — 基础设施**：已验收（2026-12-10），代码基线 `7c4f9ae`；[需求](requirements/PHASE2.1.md) · [实现报告](reports/REPORT-PHASE2.1-PROVIDERS.md) · [最终验收](reviews/PHASE2.1-ACCEPTANCE.md)。
- **Phase 2.2 — 标准 Chat Completions Adapter**：已验收（2026-12-10），代码基线 `b0c2cc6`；[需求](requirements/PHASE2.2.md) · [实现报告](reports/REPORT-PHASE2.2-CHAT-COMPLETIONS.md) · [最终验收](reviews/PHASE2.2-ACCEPTANCE.md)。仅标准必要子集，不要求全模型兼容。
- **Phase 2.3 — 标准 Responses Adapter**：已验收（2026-12-10），代码基线 `e511551`；[需求](requirements/PHASE2.3.md) · [实现报告](reports/REPORT-PHASE2.3-RESPONSES.md) · [最终验收](reviews/PHASE2.3-ACCEPTANCE.md)。
- **模型/兼容服务适配**：标准协议之后按实际接入需求处理，不预建扩展框架。
- **Embedding / SDK / 其他协议**：暂缓，按需另行确定，不预建实现。

### Phase 3 — 工具与权限策略（`tools`）

- **目标**：建立独立工具定义与执行、ToolSet 集合管理及独立权限策略。外部依赖优先使用普通 Python 机制，不预建 Context 注入框架。
- **约束**：不依赖 `autoagent-core` 未完工能力；不混入产品默认安全策略或宿主审批 UI 逻辑。先输出设计文档评审，确认后再实现。
- **Phase 3.1 — Tool 基础能力**：已验收（2026-12-10），代码基线 `85e2c46`；[需求](requirements/PHASE3.1.md) · [实现报告](reports/REPORT-PHASE3.1-TOOLS.md) · [最终验收](reviews/PHASE3.1-ACCEPTANCE.md)。Tool Protocol、FunctionTool、@tool，参数 Schema/解析校验、执行、结果转换；取消 PreparedToolCall。
- **Phase 3.2 — ToolSet**：已验收（2026-12-11），代码基线 `dba953f`；[需求](requirements/PHASE3.2.md) · [实现报告](reports/REPORT-PHASE3.2-TOOLSET.md) · [最终验收](reviews/PHASE3.2-ACCEPTANCE.md)。纯集合、同名拒绝、分组组合、动态增删与执行时查找。
- **Phase 3.3 — Tool Policy**：已验收（2026-12-14）；代码基线 `7cc297e`；[需求](requirements/PHASE3.3.md) · [实现报告](reports/REPORT-PHASE3.3-POLICY.md) · [最终验收](reviews/PHASE3.3-ACCEPTANCE.md)。函数式多 Policy、有效 Args、Operations、外部 Context、Default Policy 与独立判断入口；审批执行编排留上层。

### Phase 4 — Environment & Built-in Tools

- **目标**：补充实际可复用工具，先完成本地文件、命令及进程能力；独立 Environment 与 Rules 暂缓，不预建抽象。使用已有 Tool/ToolSet，按 AD-013 独立组件验证。
- **Phase 4.1 — File Tools**：已验收（2026-12-14），最终代码基线 `7555216`；首次实现撤回后按 AD-012 重新实现，按 AD-013 独立验证。七个工具（read/write/edit/list/glob/grep/manage_files）、Workspace 绑定、Python 原生文件操作与 regex/pathspec、FileChange/Diff 回调和独立使用示例。前置 Provider 小增量：Responses 图片工具结果编码及 Chat Completions 非文本结果转文本错误。参见 [正式需求](requirements/PHASE4.1.md)、[历史评审草案](requirements/PHASE4.1-FILE-TOOLS-DRAFT.md)、[实现报告](reports/REPORT-PHASE4.1-FILE-TOOLS.md)、[最终验收](reviews/PHASE4.1-ACCEPTANCE.md)、DESIGN §5.9–5.10/§7–8 与 AD-009–013。
- **Phase 4.2 — CommandTools**：已独立验收（2026-12-14），最终代码基线 `999e00c`。两个工具 execute_command/manage_process；str 或 argv 直接执行、可配置 Shell/env、yield 与硬超时、合并有界输出及显式 Cursor、实例持有进程及清理。以 V2 execution 固定源码为复用起点，删去旧 Host/Session/Backend/Service 等层。见 [正式需求](requirements/PHASE4.2.md)、[实现报告](reports/REPORT-PHASE4.2-COMMAND-TOOLS.md)、[复审](reviews/PHASE4.2-REVIEW.md)、[最终验收](reviews/PHASE4.2-ACCEPTANCE.md)、DESIGN §8.5、AD-014/015。当时 Agent 三平台包测试及五个示例通过，Windows Core 存在独立缺陷，按 AD-015 分离验收；后续同步 Core timing correctness，最新矩阵见 Phase 6。
- **后续**：负责人确认先进入 MCP；Web/HTTP、Python、Task 等其他 Built-in Tools 按实际需求再设计。Rule Policy、内置 OperationResolver、文件资源权限与独立 Environment 暂缓，讨论方案不作为实施要求。
- **状态**：4.1、4.2 已验收，当前 Phase 4 基础工具范围收口；其他工具按需增补。旧 FileTools 实现/审查保存在 agent-rebuild-filetools-first-attempt，不计入现行验收。

### Phase 5 — MCP Integration

- **目标**：借用官方 MCP Python SDK 2.x Client，只实现 MCPTool 与 load_mcp_tools，将远端定义、参数及结果适配既有 Tool Protocol/ToolSet/Models。官方 Client 负责传输、协议与回调；连接、认证交互、重连、刷新及持久化由外部所有者控制。
- **约束**：可选 mcp extra、懒加载；不自建 Client/Registry/Backend，不新增业务重试或 Core Operator 包装。Resources/Prompts 等直接使用官方 API。复用 V2 适配/分页代码，按 AD-013/015 独立测试及三平台 CI。
- **状态**：负责人确认独立验收（2026-12-14），最终代码基线 `81bea5c`，三平台 MCP 各 7 passed；Windows Core 既有问题按 AD-015 独立处理。参见 [正式需求](requirements/PHASE5.md)、[实现报告](reports/REPORT-PHASE5-MCP.md)、[复审](reviews/PHASE5-REVIEW.md)、[最终验收](reviews/PHASE5-ACCEPTANCE.md)、DESIGN §9、AD-016。

### Phase 6 — Skills

- **目标**：统一 Skill Protocol、SkillMetadata、DirectorySkill 本地实现、显式目录发现与 Catalog 文本渲染。普通 Python 资源访问接口可供任意 Workflow 使用；ReAct 复用 FileTools/CommandTools。
- **约束**：仅实现目录来源；不新增 SkillSource/SkillSet/Snapshot/Runner/专用 LLM Tool/Operator，外部负责安装、选择、权限、Prompt 注入。可选 PyYAML extra，独立测试与三平台 CI。
- **状态**：负责人确认独立验收（2026-12-14），最终代码基线 `a388abb`；三平台 Skills 各 40 passed、Core 各 845 passed，Linux 双 extra 全仓 976 passed, 1 skipped。参见 [正式需求](requirements/PHASE6.md)、[实现报告](reports/REPORT-PHASE6-SKILLS.md)、[复审](reviews/PHASE6-REVIEW.md)、[最终验收](reviews/PHASE6-ACCEPTANCE.md)、DESIGN §10、AD-017。

### Phase 3.3 / 5 增量 — Tool `default_policy` 归属调整

- **目标**：将 `default_policy` 属性直接归属至 `Tool` Protocol、`FunctionTool` 与 `MCPTool`，`load_mcp_tools` 在入口一次性物化 `policies` 并为各工具独立复制列表，`evaluate_tool_policy` 保留显式覆写、通过 `getattr` 向后兼容旧工具并支持预解析 `parsed_args`。
- **状态**：**已验收（2026-12-24，负责人确认）**，代码基线 `b0c5b71`；本地基础/隔离各 91 passed、双 extra 全仓 997 passed，[三平台 CI #51408097743](https://github.com/lilislight/autoagent-next/actions/runs/51408097743) 全部通过。详见 [TOOL-DEFAULT-POLICY.md](requirements/TOOL-DEFAULT-POLICY.md)、[实施报告](reports/REPORT-TOOL-DEFAULT-POLICY.md)、[最终验收](reviews/TOOL-DEFAULT-POLICY-ACCEPTANCE.md)、DESIGN §6/§9、AD-022。

### Phase 7 — Context Engineering & Mailbox

- **目标**：实现历史结构工具（`TokenAnchor`、每轮工具批次闭合原子单元切分、工具配对校验与 `repair_dangling_tool_calls`）、函数式 `ContextInjector`、两级 `DefaultContextCompactor`（Level 1 旧工具结果裁剪 + Level 2 V2 分批增量 LLM 摘要，`target_ratio=0.30`）以及统一多通道 `Mailbox` / `InMemoryMailbox`（含非破坏性 `peek()`）。
- **约束**：不依赖未完工 Core 能力，不承担宿主 Session 生命周期、并发控制或数据库持久化；按 AD-013 独立包测试。
- **状态**：**已验收（2026-12-24，负责人确认）**，代码基线 `c32dde4`；Context 专项 41 passed、Agent 基础/隔离各 132 passed、双 extra 全仓 1038 passed，`examples/context.py` 与构建通过；Linux/Windows 经 [CI #51409545242](https://github.com/lilislight/autoagent-next/actions/runs/51409545242) 通过，macOS 随后经 Phase 8 完整三平台 [CI #51487795410](https://github.com/lilislight/autoagent-next/actions/runs/51487795410) 全绿复验。详见 [PHASE7.md](requirements/PHASE7.md)、[实施报告](reports/REPORT-PHASE7-CONTEXT.md)、[最终验收](reviews/PHASE7-ACCEPTANCE.md)、DESIGN §11、AD-024。

### Phase 8 — Agent Orchestration

- **目标**：基于已验收 Core `Runtime Bindings`（`0cdc526`）与 6 节点单回边拓扑（`start -> prepare_request -> llm_call -> (tools_execute?) -> evaluate_completion -> finish`）交付 `AgentDeps`、`OutputContract` 自动修复、`StopChecker`、并发工具审批挂起/恢复（含 `PendingToolApproval` 定义哈希与策略重检）、`UserEvents` 映射与 `SubWorkflow` 组合能力，在根 `tests/` 建立完整跨包端到端测试（AD-013）。
- **状态**：**已验收（2026-12-24，负责人确认）**，初版实现 `9a43fc2`，审查修复 `73e7d2f`（移除私有 `_AwaitingTools` 子类，收敛为公开 `AgentState.pending_response` 并补充 JSON 往返恢复回归）。本地 Agent 基础/隔离各 132 passed、根编排 `tests/test_agent_workflow.py` 36 passed、全仓基础 1055 passed、双 extra 全仓 1097 passed / 1 skipped，`examples/agent_workflow.py`、Ruff lint/format 与 sdist/wheel 构建通过；初版 [完整三平台 CI #51487795410](https://github.com/lilislight/autoagent-next/actions/runs/51487795410)（Linux/macOS/Windows）与 Intel macOS [Run #51488066647](https://github.com/lilislight/autoagent-next/actions/runs/51488066647) 全绿，审查修复 [Run #51507421491](https://github.com/lilislight/autoagent-next/actions/runs/51507421491) / [#51507568459](https://github.com/lilislight/autoagent-next/actions/runs/51507568459) Linux 与 Windows 通过（macOS 排队中，因纯 Pydantic 公开字段收敛获负责人验收）。详见 [PHASE8.md](requirements/PHASE8.md)、[实施报告](reports/REPORT-PHASE8-ORCHESTRATION.md)、[最终验收](reviews/PHASE8-ACCEPTANCE.md)、DESIGN §12、AD-023/025。

## 5. 下一步

1. Phase 1–2 已验收，保持精简 Models 与组合式 Provider；其他协议/模型差异按需适配。
2. Phase 3.1–3.2 已验收；简化 Core 合并基线 713 项通过，3.2 实现后 717 项通过（实现报告）。Phase 3.3 已验收（2026-12-14）；实现报告记录原基线 724 项通过，最新 FileTools 报告记录 896 项通过。
3. Phase 4.1 已验收（代码基线 7555216，报告 896 项全量测试通过）；Phase 4.2 已独立验收（代码基线 999e00c，三平台 Agent 各 84 passed, 1 skipped）；当前 Phase 4 基础工具范围已收口，其他工具按需增补。Core timing correctness 已同步；最新 Skills 修复矩阵三平台通过，但历史 Windows Stream 间歇性超时仍由 Core 负责人独立分析，不以重跑通过代替根因修复。Rules、内置 OperationResolver、独立 Environment 均暂缓（AD-014）。
4. Phase 5 已独立验收（代码基线 81bea5c）；Phase 6 已独立验收（代码基线 a388abb），当前 Phase 1–6 基础范围已收口。最新三平台矩阵 Run 49319764080 全部通过；Linux 双 extra 全仓 976 passed, 1 skipped。
5. 2026-12-24 负责人确认正式验收 `TOOL-DEFAULT-POLICY`（`b0c5b71`）、Phase 7（`c32dde4`）与 Phase 8（`9a43fc2` / 审查修复 `73e7d2f`），`autoagent-agent` 计划内 Phase 1–8 v1 功能域全部收口，授权将 `agent-rebuild` 合入 `main`。
6. 后续开发重心转入 `autoagent-host` 与上层应用集成；`autoagent-agent` 转入稳定维护与按需增量模式（真实远端模型联调、更多协议 Adapter、Embedding Provider、内置工具 Rules / Environment 等按实际需求推进）。
