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
| 1 | 模型与多模态契约（`models`） | 否（可并行推进） | 重建设计已确认，待实现与 Core 集成验证 |
| 2 | Provider 适配层（`providers`） | 否（可并行推进） | 待设计 |
| 3 | 工具与权限策略（`tools`） | 否（可并行推进） | 待设计 |
| 4 | Core 集成与 Agent 编排 | 是（视 `core` 进度而定） | 待定义 |
| 5 | 长对话历史与上下文工程 | 视编排接口而定 | 待定义 |

## 4. 阶段规划

### Phase 1 — 模型与多模态契约（`models`）

- **目标**：建立基础、精简、厂商中立且可扩展的统一数据契约，涵盖请求/响应、消息与工具调用/结果项、基础文本与多模态内容、流式 Discriminated Union、Embedding 模型与轻量结构化输出解析。
- **约束**：不依赖 `autoagent-core` 未完工能力，不绑定任何第三方 Provider SDK；使用当前 Core 公开 ValueContract/Workflow/Stream 验证兼容；保持精简，不做过度防御性校验。
- **状态**：agent-rebuild 重建设计已确认；待按新契约调整 Models 并完成真实 Core 集成验证，尚未验收。
- **资料**：[阶段需求](requirements/PHASE1.md) · [历史初版评审（仅参考）](reviews/PHASE1-REVIEW.md)。

### Phase 2 — Provider 适配层（`providers`）

- **目标**：定义统一的 `LLMProvider` / `EmbeddingProvider` 抽象接口与错误分类，提供懒加载的 Provider 适配实现（首批实现 1–2 个核心测试所需协议）。
- **约束**：不依赖 `autoagent-core` 未完工能力；Provider SDK 走可选依赖与懒加载；不内置全局配置中心或密钥存储。先输出设计文档评审，确认后再实现。
- **状态**：待设计。

### Phase 3 — 工具与权限策略（`tools`）

- **目标**：建立工具定义与装饰器、Schema 参数校验、`ToolSet` 执行边界、声明式权限策略引擎及运行时上下文注入机制。
- **约束**：不依赖 `autoagent-core` 未完工能力；不混入产品默认安全策略或宿主审批 UI 逻辑。先输出设计文档评审，确认后再实现。
- **状态**：待设计。

### Phase 4 — Core 集成与 Agent 编排（待定义）

- **方向**：在 `autoagent-core` 稳定后，定义 Provider/Tool 与 Core `Operator` / `Stream` / `Suspension` 的桥接方式及可复用的 Agent 编排能力。当前暂不预设具体形态。

### Phase 5 — 长对话历史与上下文工程（待定义）

- **方向**：提供纯内存的对话历史表示、视图替换、Token 估算、上下文压缩与跨 Provider 历史投影等能力；具体设计待前序阶段完成后展开。

## 5. 下一步

1. 由 Coding Agent 依据新版 [PHASE1.md](requirements/PHASE1.md) 与 [DESIGN.md](DESIGN.md) §4 调整 Phase 1（`models`）并验证真实 Core Workflow/Stream。
2. 以代表性测试与实际集成为依据验收 Phase 1，通过后进入 Phase 2（`providers`）设计；不开展无实际需求的重复修复。
