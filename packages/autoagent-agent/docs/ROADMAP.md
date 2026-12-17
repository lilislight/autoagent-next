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
| 7 | Context Engineering | 视实际接口而定 | 与 Phase 8 联合设计，按 Workflow 需求推进 |
| 8 | Agent Orchestration | 视 Core 进度及前序模块而定 | 联合阶段，优先设计 Agent Workflow |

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

### Phase 7 — Context Engineering（待设计）

- **目标**：Conversation 与 Prompt/Request 组织、Token 预算、上下文压缩、工具输出管理、信息源、记忆及 Cache 策略；不承担宿主 Session 和持久化管理。
- **状态**：负责人确认与 Phase 8 联合推进（2026-12-15）；优先设计 Agent Workflow，按实际编排需求确定最小 Conversation、Context 与 Request 契约，再逐步设计压缩、预算、缓存、记忆等能力。不要求先完成全部 Context Engineering。Session 生命周期与持久化仍属宿主。参见 DESIGN §11、AD-018。

### Phase 8 — Agent Orchestration（与 Phase 7 联合推进，Workflow 优先）

- **目标**：复用 Core 运行能力，将 Provider、Tool、Policy、Context 等组合为实际 Agent Workflow；后续讨论审批、Agent Loop、ReAct、Plan 与多 Agent 交互。
- **状态**：进入 Agent Workflow 设计；与 Phase 7 联合推进，不等待高级 Context 能力。基础组件继续独立验证；实际编排产生后增加真实跨包端到端测试（AD-013）。已确认 Local/Session 历史模式、工作历史替换与 Invocation 级 Session 绑定（AD-019/020/021）；Core 通用 Runtime Bindings 为待实现依赖。具体节点、状态、公共接口和实施子阶段待确认。参见 DESIGN §11–12。

## 5. 下一步

1. Phase 1–2 已验收，保持精简 Models 与组合式 Provider；其他协议/模型差异按需适配。
2. Phase 3.1–3.2 已验收；简化 Core 合并基线 713 项通过，3.2 实现后 717 项通过（实现报告）。Phase 3.3 已验收（2026-12-14）；实现报告记录原基线 724 项通过，最新 FileTools 报告记录 896 项通过。
3. Phase 4.1 已验收（代码基线 7555216，报告 896 项全量测试通过）；Phase 4.2 已独立验收（代码基线 999e00c，三平台 Agent 各 84 passed, 1 skipped）；当前 Phase 4 基础工具范围已收口，其他工具按需增补。Core timing correctness 已同步；最新 Skills 修复矩阵三平台通过，但历史 Windows Stream 间歇性超时仍由 Core 负责人独立分析，不以重跑通过代替根因修复。Rules、内置 OperationResolver、独立 Environment 均暂缓（AD-014）。
4. Phase 5 已独立验收（代码基线 81bea5c）；Phase 6 已独立验收（代码基线 a388abb），当前 Phase 1–6 基础范围已收口。最新三平台矩阵 Run 49319764080 全部通过；Linux 双 extra 全仓 976 passed, 1 skipped。
5. Phase 7/8 联合推进（AD-018），保留原编号以维持历史引用。先设计最小可用 Agent Workflow，再由实际数据流与执行需求反推 Context；逐步完善高级上下文能力。当前处于 Workflow 设计讨论，不预设未确认的契约或进入实现。
