# Agent 设计决策

## AD-001 — 重建 Phase 1：最小数据契约与 Core 对齐（2026-12-10）

> 历史决策：其中 Core JsonValue、ValueContract 及旧数据所有权约定已由 AD-005 替代；其他 Agent 业务 DTO 决策保留。

负责人确认在 agent-rebuild 上从 Phase 1 验收前重新开发，旧 agent 保留参考。Core → main → agent-rebuild 单向同步；不将 Agent 反向合入 Core 开发分支。

采用普通可变 Pydantic DTO、list/dict、Core JsonValue、普通类型别名、validate_default=True。移除自定义业务校验、非空限制、重复 Tool 名检查和输出角色限制；信任开发者遵守契约。将框架正确性与用户错误编程区分，不为全部误用承担 SDK 复杂度。Core 的所有权机制优化另行讨论，不在本分支改动。

统一 LLMItem，删除 ToolOutput、结构化工具结果副本及厂商专用模型。媒体直接使用 data/mime_type，暂缓 Source 与 FileContent；保留 Content/Item/Response 的开放 native 字典以承载正常多轮推理需要的原生信息，不定义厂商回放逻辑。保留 provider_options 字典，明确不为 tool_choice、parallel_tool_calls、stop_sequences 提供通用字段。结构化输出使用 output_schema，模型不转换 strict schema。

保留最小 Streaming 与文本 Embedding 契约，以实际 Core ValueContract、Workflow 与 Stream 集成证据验收，而不是再进行无实际用例的多轮离线穷举。具体字段以 DESIGN §4 为准。旧 Phase 1 评审及旧 agent 分支保留历史参考，不代表新契约要求。

## AD-002 — Provider 组合与连接复用（2026-12-10）

负责人确认组合式方案 A：LLMProvider 为结构化调用接口，HTTPLLMProvider 是标准 HTTP 实现，组合一个 Adapter 和一个 HTTPX AsyncClient。其他 SDK/本地 Provider 可直接实现 LLMProvider。Adapter 与实际协议对应，不与模型厂商强绑定。一个 Provider 可调用多个同协议模型；多个不同协议 Provider 可共享同一 AsyncClient 与认证/连接池。不新增 Connection 包装、自动 Adapter Resolver 或模型 Registry，调用方自行选择 Provider，路由可在未来以 LLMProvider 组合扩展。

自有 Client 由 Provider 关闭，借用 Client 由所有者管理。HTTP 执行、SSE 通用解析和协议语义分离；可信 Adapter 不需要二次业务校验，外部协议错误及资源释放仍须正确处理。采用最小异常体系，不提前设置 Retry 策略。Phase 2.1 只实现基础设施和测试 Adapter；具体 Chat/Responses 分阶段设计，Embedding Provider 暂缓。保留已验收 Phase 1 Models 不变。

## AD-003 — 标准协议优先，模型差异按需处理（2026-12-10）

负责人确认方案 C：先实现基础协议 Adapter，实际服务/模型差异按需扩展，不提前建立适配框架或厂商子类。Phase 2.2 限定标准 Chat Completions 必要子集，覆盖文本、图片输入、多轮 Function Tool Calling、标准 Usage、结构化输出和 Streaming；不要求覆盖所有模型。请求特殊参数通过 provider_options 原生透传，不做模型能力判断或 Schema 改写。

采用顺序 Assistant Message 分组，不增加 group_id；native 仅保留必要响应元数据，不定义通用回放。暂缓非标准 Reasoning、Gemini 签名及其他厂商特性，实际接入后再决定实现方式。保持已验收 Models、Provider 基础设施及 Core；以标准协议 fixture 和真实 Core 多轮集成验收。

## AD-004 — Tool 基础执行与权限分离（2026-12-10）

负责人确认 Phase 3.1 基础工具范围，取消 PreparedToolCall。Phase 3 分为基础 Tool、ToolSet、独立 Policy 三阶段。Tool 采用结构化 Protocol（definition / ainvoke），FunctionTool 包装普通 Python 函数，@tool 为便捷方式；复用现有 LLMToolDefinition / LLMToolCall / LLMToolResult。参数模型构造时生成，单次调用内完成 JSON 解析、Pydantic 校验、执行与结果转换，不暴露预处理对象或二阶段执行 API。

同步直接调用、异步 await，普通工具异常转为错误 ToolResult，取消正常传播。外部资源由闭包或绑定方法等普通 Python 机制提供；不预建 ToolContext、权限入口、调度或映射框架。权限参数的有效值语义留待 Phase 3.3 明确，不能假定原始参数与实际生效参数一致。具体设计见 DESIGN §6 与 PHASE3.1。

## AD-005 — 适配已验收的简化 Core

负责人确认简化 Core 已确定，并要求在 agent-rebuild 完成兼容迁移。以 main 合并 Core Simplification 的提交 07fe940b、agent-rebuild 合并后的 0852991 为基线。Core 不再提供 JsonValue、ValueContract、递归 Frozen 代理和执行层隐式业务数据转换。OperatorContract 保留调用协议/类型元数据。新业务值所有权、Live Context/ContextPatch 与原生对象传递以 Core 当前 DESIGN 和已验收实现为准。

Agent Models/Provider 的 JSON 字段改用已有 Pydantic JsonValue，保持当前 DTO 与协议接口；不恢复 Core 别名、旧校验器、兼容双轨或中间包装层。Tools 的外部参数校验及 HTTP Adapter 的协议转换仍属于各自业务边界。Workflow 内部使用真实对象与属性/方法，不做为旧 Frozen 代理服务的序列化转换。已发布对象按 Core 新契约只读使用，必要修改由业务代码负责。当前包依赖关系保持不变，后续编排直接采用新 Core API。

历史需求、报告及验收保留原基线证据，后续集成验证使用当前 Core；合并后的测试状态另行记录，不把旧验收通过数当成新基线的测试结果。

## AD-006 — ToolSet 纯集合、名称唯一与组合

负责人确认 ToolSet 内同名工具必须拒绝重复添加，不采用覆盖语义；支持分组组合，执行时使用当前集合查找，不冻结 LLM 请求时的集合。采用普通 dict[str, Tool] 与 Iterable[Tool] 构造/迭代，使独立 ToolSet 可作为分组通过 Python 展开或 chain 组合，新集合拥有独立成员关系并共享实际 Tool 实例；组合冲突同样拒绝。不引入专用分组树、命名空间、Registry、锁、版本或执行管理器。

ToolSet 只管理运行时资源，definitions 提供当前定义列表，get 返回当前 Tool 或 None。动态移除不取消已经获取的引用或在途执行；调用方处理找不到的工具。保持工具定义/调用/结果的可序列化业务契约，ToolSet 与函数实例不纳入持久化，恢复时由外部重新绑定。具体接口及缺失/重复行为见 DESIGN §6.7 与 PHASE3.2。

## AD-007 — 函数式 Tool Policy、有效参数与默认回退（2026-12-11）

负责人确认仅取消旧版声明式规则引擎，不删除权限业务语义。Tool/FunctionTool 持有可变 policies 列表和可选 OperationResolver，多工具可复用同一普通同步/异步 Policy 函数；PolicyContext 直接提供 Tool Definition、有效 Args、完整 Operations 列表及外部 Context。不需要 JSON Facts 投影或中间准备对象。每个 Tool 独立持有列表，ToolSet 保持纯集合。

从 ainvoke 提取 parse_arguments，权限阶段与执行阶段分别解析，不恢复 PreparedToolCall，不特殊处理动态默认值或预建缓存。有效参数直接使用 Pydantic 解析所得的原生 Python 值。OperationResolver 接收 args/context，可同步或异步，完整操作列表交给每个 Policy，而非逐 Operation 重复调用。

Policy 返回 ToolDecision 或 None（未匹配）；依次评估全部工具绑定的 Policy，匹配决定按 deny > ask > allow 合并。未匹配时使用调用方提供的 Default Policy（必须作出明确决定）；没有 Default Policy 时 Allow，无任何权限配置时跳过解析与 Resolver。权限异常传播，不吞掉为 Allow；ainvoke 保持原错误结果契约且不隐式执行权限判断。真实授权与执行目标一致性及审批期间变更由业务和上层编排处理。PolicyContext/解析 kwargs 临时使用；Decision/Operation 支持按需序列化，运行时函数和工具重新绑定。

不引入声明式规则、条件表达式、OperationSchema、Explain、PolicyManager、审批状态或 Codec。AD-004 中待定的权限参数与策略绑定由本决策明确，Phase 3.1 的独立执行语义保留。接口与验收见 DESIGN §6.8、PHASE3.3。

## AD-008 — 完整 Agent SDK：合并 Harness 能力与重新规划开发顺序（2026-12-11）

负责人确认不再独立规划 Harness 包，通用 Harness 能力由 autoagent-agent 统一提供。Core 保持通用 Workflow Runtime；Agent 是完整、可组合、宿主无关的 Agent SDK；具体产品及宿主管理 Session、存储、用户配置、UI、服务接口、租户治理等。此决定替代早期仅五部分的范围规划，不改变已确认的 Models、Provider、Tool、ToolSet、Policy 契约。

Agent 规划为 Models、Providers、Tools、Environment、Built-in Tools、MCP、Skills、Context Engineering、Orchestration 九个功能域，保持一个 Package、唯一工作区依赖 Core，重型 SDK 按需可选。先开发实际环境与预定义工具，再规划 MCP、Skills、Context，最后设计 Agent Orchestration。Context 放在编排之前以避免先建立临时 Agent Loop 接口再重构；Phase 4 重新定义为 Environment & Built-in Tools，原 Phase 4/5 尚无实现的编排/上下文分别调整为 Phase 8/7，新增 Phase 5 MCP、Phase 6 Skills。Phase 1–3 的历史编号、需求及验收证据保留。

本次确认架构范围和开发顺序，不批准 Environment 后端抽象、预定义工具清单的具体契约、MCP/Skills/Context/Orchestration API 或立即开发所有模块。Phase 4 首先讨论 Environment 与 Built-in Tools 边界和本地文件、搜索、终端的最小可用范围，不提前创建目录、依赖或抽象；具体要求另行确认后再实现。
