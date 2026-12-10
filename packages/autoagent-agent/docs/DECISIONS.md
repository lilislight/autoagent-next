# Agent 设计决策

## AD-001 — 重建 Phase 1：最小数据契约与 Core 对齐（2026-12-10）

负责人确认在 agent-rebuild 上从 Phase 1 验收前重新开发，旧 agent 保留参考。Core → main → agent-rebuild 单向同步；不将 Agent 反向合入 Core 开发分支。

采用普通可变 Pydantic DTO、list/dict、Core JsonValue、普通类型别名、validate_default=True。移除自定义业务校验、非空限制、重复 Tool 名检查和输出角色限制；信任开发者遵守契约。将框架正确性与用户错误编程区分，不为全部误用承担 SDK 复杂度。Core 的所有权机制优化另行讨论，不在本分支改动。

统一 LLMItem，删除 ToolOutput、结构化工具结果副本及厂商专用模型。媒体直接使用 data/mime_type，暂缓 Source 与 FileContent；保留 Content/Item/Response 的开放 native 字典以承载正常多轮推理需要的原生信息，不定义厂商回放逻辑。保留 provider_options 字典，明确不为 tool_choice、parallel_tool_calls、stop_sequences 提供通用字段。结构化输出使用 output_schema，模型不转换 strict schema。

保留最小 Streaming 与文本 Embedding 契约，以实际 Core ValueContract、Workflow 与 Stream 集成证据验收，而不是再进行无实际用例的多轮离线穷举。具体字段以 DESIGN §4 为准。旧 Phase 1 评审及旧 agent 分支保留历史参考，不代表新契约要求。
