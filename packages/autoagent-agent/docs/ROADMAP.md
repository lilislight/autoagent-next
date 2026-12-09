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
| 1 | 模型与多模态契约（`models`） | 否（可并行推进） | 已验收 |
| 2 | Provider 适配层（`providers`） | 否（可并行推进） | 已验收 |
| 3 | 工具与权限策略（`tools`） | 否（可并行推进） | 待设计 |
| 4 | Core 集成与 Agent 编排 | 是（视 `core` 进度而定） | 待定义 |
| 5 | 长对话历史与上下文工程 | 视编排接口而定 | 待定义 |

## 4. 阶段规划

### Phase 1 — 模型与多模态契约（`models`）

- **目标**：建立基础、精简、厂商中立且可扩展的统一数据契约，涵盖请求/响应、消息与工具调用/结果项、多模态内容与来源、流式 Discriminated Union、Embedding 模型与轻量结构化输出解析。
- **约束**：不依赖 `autoagent-core` 未完工能力，不绑定任何第三方 Provider SDK；保持代码精简，不做过度防御性校验与参数过滤。
- **状态**：已验收（提交 `c32ae69`，经评审与负责人确认验收）。
- **资料**：[阶段需求](requirements/PHASE1.md) · [实现与验证报告](reports/REPORT-PHASE1-MODELS.md) · [初版评审记录](reviews/PHASE1-REVIEW.md)。

### Phase 2 — Provider 适配层（`providers`）

- **目标**：实现独立的 LLMProvider / EmbeddingProvider 接口、原生 HTTPX 调用、可组合 Protocol Adapter、轻量 SSE 解析、错误与资源管理；首批覆盖 OpenAI-compatible Chat Completions、OpenAI Responses 和 OpenAI-compatible Embeddings。
- **约束**：不依赖未完工 Core 能力，不引入厂商 SDK/LiteLLM、独立 Transport 抽象、模型能力数据库、资产解析、路由、自动重试、持久化 Recording 或宿主功能。Phase 1 Models 暂不修改。
- **状态**：已验收（2026-12-09，提交 `b65e027`，经最终代码复审与负责人确认）。验收范围为当前阶段的实现及离线验证；已知边界和未验证风险见最终验收记录。
- **资料**：[正式需求](requirements/PHASE2.md) · [原始草案](requirements/PHASE2-PROVIDER-DRAFT.md) · [设计评审](reviews/PHASE2-DESIGN-REVIEW.md) · [设计决策](DECISIONS.md) · [实现与验证报告](reports/REPORT-PHASE2-PROVIDERS.md) · [第一轮实现评审](reviews/PHASE2-IMPLEMENTATION-REVIEW.md) · [第二轮实现评审](reviews/PHASE2-IMPLEMENTATION-REVIEW-2.md) · [最终验收记录](reviews/PHASE2-FINAL-ACCEPTANCE.md)。

### Phase 3 — 工具与权限策略（`tools`）

- **目标**：建立工具定义与装饰器、Schema 参数校验、`ToolSet` 执行边界、声明式权限策略引擎及运行时上下文注入机制。
- **约束**：不依赖 `autoagent-core` 未完工能力；不混入产品默认安全策略或宿主审批 UI 逻辑。先输出设计文档评审，确认后再实现。
- **状态**：待设计。

### Phase 4 — Core 集成与 Agent 编排（待定义）

- **方向**：在 `autoagent-core` 稳定后，定义 Provider/Tool 与 Core `Operator` / `Stream` / `Suspension` 的桥接方式及可复用的 Agent 编排能力。当前暂不预设具体形态。

### Phase 5 — 长对话历史与上下文工程（待定义）

- **方向**：提供纯内存的对话历史表示、视图替换、Token 估算、上下文压缩与跨 Provider 历史投影等能力；具体设计待前序阶段完成后展开。

## 5. 下一步

1. 进入 Phase 3（Tools）设计讨论，明确工具定义、执行、权限策略与运行时上下文边界，待负责人确认后更新 DESIGN 并编写阶段需求。
2. Phase 2 已验收，不再安排无具体需求的重复精简或协议扩展；后续实际集成中发现的缺陷或兼容性需求按正常增量流程处理。
