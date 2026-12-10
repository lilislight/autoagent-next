# Agent 设计决策

## AD-001 — 重建 Phase 1：最小数据契约与 Core 对齐（2026-12-10）

负责人确认在 agent-rebuild 上从 Phase 1 验收前重新开发，旧 agent 保留参考。Core → main → agent-rebuild 单向同步；不将 Agent 反向合入 Core 开发分支。

采用普通可变 Pydantic DTO、list/dict、Core JsonValue、普通类型别名、validate_default=True。移除自定义业务校验、非空限制、重复 Tool 名检查和输出角色限制；信任开发者遵守契约。将框架正确性与用户错误编程区分，不为全部误用承担 SDK 复杂度。Core 的所有权机制优化另行讨论，不在本分支改动。

统一 LLMItem，删除 ToolOutput、结构化工具结果副本及厂商专用模型。媒体直接使用 data/mime_type，暂缓 Source 与 FileContent；保留 Content/Item/Response 的开放 native 字典以承载正常多轮推理需要的原生信息，不定义厂商回放逻辑。保留 provider_options 字典，明确不为 tool_choice、parallel_tool_calls、stop_sequences 提供通用字段。结构化输出使用 output_schema，模型不转换 strict schema。

保留最小 Streaming 与文本 Embedding 契约，以实际 Core ValueContract、Workflow 与 Stream 集成证据验收，而不是再进行无实际用例的多轮离线穷举。具体字段以 DESIGN §4 为准。旧 Phase 1 评审及旧 agent 分支保留历史参考，不代表新契约要求。

## AD-002 — Provider 组合与连接复用（2026-12-10）

负责人确认组合式方案 A：LLMProvider 为结构化调用接口，HTTPLLMProvider 是标准 HTTP 实现，组合一个 Adapter 和一个 HTTPX AsyncClient。其他 SDK/本地 Provider 可直接实现 LLMProvider。Adapter 与实际协议对应，不与模型厂商强绑定。一个 Provider 可调用多个同协议模型；多个不同协议 Provider 可共享同一 AsyncClient 与认证/连接池。不新增 Connection 包装、自动 Adapter Resolver 或模型 Registry，调用方自行选择 Provider，路由可在未来以 LLMProvider 组合扩展。

自有 Client 由 Provider 关闭，借用 Client 由所有者管理。HTTP 执行、SSE 通用解析和协议语义分离；可信 Adapter 不需要二次业务校验，外部协议错误及资源释放仍须正确处理。采用最小异常体系，不提前设置 Retry 策略。Phase 2.1 只实现基础设施和测试 Adapter；具体 Chat/Responses 分阶段设计，Embedding Provider 暂缓。保留已验收 Phase 1 Models 不变。
