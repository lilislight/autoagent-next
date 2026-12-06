# AutoAgent Agent — 当前设计

## 1. 文档定位与适用范围

本文档描述 `autoagent-agent` 包的当前目标架构与功能边界，按功能模块组织，而非按开发阶段罗列历史。当前处于初始化框架阶段：已确认的部分写入本文档，尚未进入设计阶段的部分明确标注为“待设计”或“待定义”，不提前假设未确认的契约细节。

开发里程碑与验收进度见 [ROADMAP.md](ROADMAP.md)，包级协作与代码组织规范见 [AGENTS.md](../AGENTS.md)。

## 2. 定位、目标与职责边界

### 2.1 定位与目标

`autoagent-agent` 是 `autoagent-next` 体系中的通用 Agent 基础设施包，提供构建 Agent 及 Agent 应用所需的核心抽象与可复用能力：

- **唯一工作区依赖为 `autoagent-core`**：不依赖任何宿主服务、Web 框架或特定产品外壳。
- **宿主无关、可多端复用**：同一套 Agent 能力可被独立客户端/CLI、独立 Agent 产品（如 Coding Agent）或中心化 Workflow 平台共同复用，宿主只需在外部接入各自的 Session 管理、持久化、队列和绑定关系。
- **轻重依赖隔离**：重型第三方 Provider SDK 通过 `optional-dependencies` 按需安装并懒加载，导入 `autoagent.agent` 本身不触发外部 SDK 初始化或网络连接。

### 2.2 当前纳入的功能范围（5 个部分）

1. **模型与多模态契约（`models`）**：与具体 SDK 解耦的统一 LLM / Embedding / 多模态 / 流式 / 结构化输出数据模型。
2. **Provider 适配层（`providers`）**：统一调用与流式接口、错误分类与具体模型协议适配。
3. **工具与权限策略（`tools`）**：工具定义、参数校验、执行边界、声明式权限策略与运行时上下文注入。
4. **Core 集成与 Agent 编排**：基于 `autoagent-core` 的能力组合与编排（具体范围待定义）。
5. **长对话历史与上下文工程**：长对话表示、视图管理、估算与压缩（具体范围待定义）。

> 说明：如本地文件系统工具、命令/进程执行、Workspace 管理、MCP、Skills、Plan、子 Agent 协作等扩展能力，现阶段暂不纳入当前设计范围，待上述核心能力稳定后再评估是否引入。

### 2.3 明确的非目标（宿主/产品层职责）

以下能力明确排除在 `autoagent-agent` 之外，由上层应用或平台自行实现：

- Session 生命周期管理（创建、列表、分页、重命名、Fork、单会话串行控制）
- 数据库/持久化存储（对话表、配置表、图片存储、Workspace/资源配置落库）
- 宿主侧消息队列（FIFO 排队、运行中插话、失败阻塞与恢复、重启清理）
- HTTP / WebSocket / SSE 服务路由及前端专用适配接口
- 多租户治理、凭证库/密钥管理及特定平台的动态工作流注册
- V2 风格的 `AgentRuntime` / `Host Extension` 强绑定继承体系

## 3. 模块组织与依赖原则

- **按职责清晰拆分子模块与文件**：不同功能域（`models`、`providers`、`tools`、后续的 Core 集成与上下文工程）各自维护独立目录和清晰文件边界，不把无关职责混入同一文件。
- **自然、清晰的依赖方向**：
  - 基础契约（`models`）保持自包含，不依赖 `providers`、`tools` 或上层编排。
  - `providers` 与 `tools` 聚焦各自职责，避免不必要的交叉引用。
  - 上层编排与上下文工程组合下层能力，不将宿主假设向下渗透。
- **务实约束而非机械禁令**：不设置硬性的 L1/L2/L3 机械导入禁令；依靠清晰的模块划分与代码审查维护结构整洁，确有合理特殊依赖时保持局部可控并显式说明。
- **克制的顶层导出**：`src/autoagent/agent/__init__.py` 保持简洁，不做全量 `import *`。

## 4. 模型与多模态契约（`models`）

*状态：待设计（Phase 1）。*

待细化内容：
- 统一请求/响应模型（`LLMRequest`、`LLMResponse`、`LLMStreamChunk`）
- 对话与工具交互项（Message、ToolCall、ToolResult、Reasoning、Provider 原生透传项）
- 多模态内容与来源抽象（Text、Image、Audio、Video、File 等）
- Embedding 请求与响应契约
- 结构化输出解析与校验边界

## 5. Provider 适配层（`providers`）

*状态：待设计（Phase 2）。*

待细化内容：
- `LLMProvider` 与 `EmbeddingProvider` 抽象协议（`ainvoke` / `astream` / `aclose`）
- 统一错误体系与可重试语义分类
- 具体协议适配器（如 OpenAI Responses / Chat Completions 等）与懒加载边界
- 生命周期归属原则（调用方拥有客户端生命周期，适配器不擅自持有全局状态）

## 6. 工具与权限策略（`tools`）

*状态：待设计（Phase 3）。*

待细化内容：
- 工具定义模型（`ToolDefinition`）与声明式注册（`@tool`）
- 参数解析、JSON Schema 校验与错误归一化
- `ToolSet` 集合边界、子集选择与执行钩子
- 声明式权限策略（`ToolPolicy`：`allow` / `ask` / `deny`）与审批模式
- 运行时上下文（`ToolContext`）与外部权限事实注入方式

## 7. Core 集成与 Agent 编排

*状态：待定义（Phase 4，等待 `autoagent-core` 演进后确定）。*

- 本节暂不定义具体接口与图结构，待 `autoagent-core` 稳定且 Phase 1–3 完成后再结合 Core 公开契约设计。

## 8. 长对话历史与上下文工程

*状态：待定义（Phase 5）。*

- 本节暂不定义具体数据结构与压缩策略，待前序阶段完成后再设计。
