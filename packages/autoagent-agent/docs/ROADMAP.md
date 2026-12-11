# AutoAgent Agent — 开发路线图

## 1. 定位与维护

`autoagent-agent` 是构建在 `autoagent-core` 之上的通用 Agent 基础设施包，与具体宿主应用（独立 Coding Agent、桌面/CLI 客户端、中心化平台）解耦。完整架构设计见 [DESIGN.md](DESIGN.md)，本文件只记录当前阶段范围、里程碑顺序、进度和验收状态。

仅 Plan Agent / Review Agent 在阶段设计、交付进度或验收状态有明确依据时更新；负责人确认后才标为已验收。Phase 编号仅用于组织开发顺序，不构成对外 API 概念。

## 2. 当前总范围（5 个部分）

当前规划仅纳入以下 5 个部分，其余重型套件（如本地文件/命令执行、MCP、Skills、Workspace、Plan、多 Agent 协作）及宿主应用层功能暂不纳入：

1. 模型与多模态契约（`models`）
2. Provider 适配层（`providers`）
3. 工具与权限策略（`tools`）
4. 基于 `autoagent-core` 的能力与编排（具体内容暂不定义，待 `core` 推进后再定）
5. 长对话历史与上下文工程（具体内容待前序阶段完成后展开）

## 3. 里程碑总览

| Phase | 名称 | 是否依赖未完工 Core 能力 | 状态 |
| --- | --- | --- | --- |
| 1 | 模型与多模态契约（`models`） | 否（可并行推进） | 已验收（2026-12-10） |
| 2 | Provider 适配层（`providers`） | 否（可并行推进） | 2.1–2.3 已验收（2026-12-10） |
| 3 | 工具与权限策略（`tools`） | 否（可并行推进） | 3.1–3.2 已验收；3.3 设计已确认，待实现 |
| 4 | Core 集成与 Agent 编排 | 是（视 `core` 进度而定） | 待定义 |
| 5 | 长对话历史与上下文工程 | 视编排接口而定 | 待定义 |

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
- **Phase 3.3 — Tool Policy**：设计已确认，待实现；[需求](requirements/PHASE3.3.md)。函数式多 Policy、有效 Args、Operations、外部 Context、Default Policy 与独立判断入口；审批执行编排留上层。

### Phase 4 — Core 集成与 Agent 编排（待定义）

- **方向**：在 `autoagent-core` 稳定后，定义 Provider/Tool 与 Core `Operator` / `Stream` / `Suspension` 的桥接方式及可复用的 Agent 编排能力。当前暂不预设具体形态。

### Phase 5 — 长对话历史与上下文工程（待定义）

- **方向**：提供纯内存的对话历史表示、视图替换、Token 估算、上下文压缩与跨 Provider 历史投影等能力；具体设计待前序阶段完成后展开。

## 5. 下一步

1. Phase 1 已验收，保持已确认的精简 Models 契约。
2. Phase 2.1 已验收，保持组合式 Provider、共享 Client 与最小 Adapter 契约。
3. Phase 2.2/2.3 已验收，标准协议基础开发结束；模型/兼容服务差异后续按需适配。
4. Phase 3.1–3.2 已验收；简化 Core 合并基线复验 713 项通过，Phase 3.2 实现后 717 项通过（实现报告）。按 [PHASE3.3.md](requirements/PHASE3.3.md) 实现函数式 Tool Policy，验收后再讨论 Phase 4 编排。
