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

## AD-009 — FileTools：原生实现、Workspace 绑定及能力范围（2026-12-13）

负责人确认 Phase 4.1 直接建设可生产使用的本地文件工具，独立 Environment 暂缓（细化 AD-008，不改变其他功能域规划）。FileTools 为普通 class，构造绑定 workspace，复用 FunctionTool 与 Iterable/ToolSet；不恢复 V2 FileService、Backend、ToolGroup、ToolOutput、文件版本、Cursor 或隐式 Context。工作目录是路径基准和后续权限依据，不是沙箱。Rule Policy/OperationResolver、审批及隔离另行设计，本阶段不实现。

评审后的最终工具集为 Read/Write/Edit/List/Glob/Grep/Manage 七项，而非草案十一项或评审六项；低频 stat/mkdir/copy/move/delete 合并为共性参数的 manage_files，不引入每操作独立联合模型，提供基本文件和目录操作，不追求事务性。Read 默认 2000 行，单行截断，取消 column；Edit 保留批量精确匹配、replace_all、合法 no-op（无实际变化不写入）。采用 Python 原生文件 API，明确“不依赖 CLI”不等于“不依赖第三方 Python 库”：直接参考 V2 regex（匹配超时）与 pathspec（Gitignore），不使用标准库 re 的协作超时冒充硬匹配超时。所有磁盘 I/O 通过 to_thread，协作取消、原子写入及跨实例进程内分片锁；不保证跨进程事务。必须借鉴 V2 正确性算法而非其重型架构。正式接口和验收见 DESIGN §7–8 与 PHASE4.1。

## AD-010 — 多模态 Tool Result 的标准协议映射与文本降级（2026-12-13）

负责人确认标准 Chat Completions 的工具结果不支持多模态时无需模拟支持，直接让 LLM 收到文本错误。保持原 tool_call_id 和已有文本内容，明确告知无法传输的多模态类型，不因该原因抛 ProviderProtocolError，不伪造 user 消息，不传 Base64 文本，不改历史 DTO/is_error 或引入可选兼容模式。工具执行成功与协议无法传输是不同事实。

ResponsesAdapter 对纯文本保持原字符串 output，对图片及文本混合结果使用原生 function_call_output 内容数组（input_text/input_image），音视频仍明确不支持。这是所有工具可复用的 Provider 前置增量，不在 FileTools 特判，不修改 Models 或 FunctionTool。细化 AD-003；历史 Phase 2.2/2.3 需求及验收原样保留，当前契约见 DESIGN §5.9.3/§5.10 和 PHASE4.1 §8。

## AD-011 — FileChange 回调分离 LLM 结果与业务变更（2026-12-13）

负责人确认方案 B：FileTools 通过可选同步 on_change(FileChange) 通知实际文件变更，必要时生成有界 Unified Diff；回调在提交成功和释放锁后由 I/O 工作线程调用，异常记录不改变已成功结果；无变化不通知。外部消费者自行记录、聚合和渲染，LLM 仅接收普通工具结果及紧凑有界编辑 Diff。相较完整 Diff 注入模型或恢复通用 ToolOutput/metadata，普通回调无需改变通用工具契约，亦不滥用 Provider native。

上层可使用线程安全队列，或用每次调用独立 ContextVar 收集后经 Operator Output 与 Core UserEvents.call_output 映射 type/data；业务数据可关联 tool_call_id，FileTools 本身不知晓 Core/Session/Invocation。集成仅提供示例和验证，不增加通用 ToolContext、EventBus 或 Agent Loop；不保证取消后 call_output 一定生成、事务一致性、全局顺序或可靠审计。Snapshot、Undo/Redo、Session 聚合及 UI 后续设计。详见 DESIGN §8.3 与 PHASE4.1 §9。

## AD-012 — Phase 4.1 撤回首次实现，以 V2 为起点简化重新实现（2026-12-13）

负责人决定撤回首次实现及其修复（3515 → 4271 行 Built-in 源码），将 agent-rebuild 回到首次正式需求定稿 `25685f9`，原实现、测试及两轮报告保留于 agent-rebuild-filetools-first-attempt。不是继续修补旧代码，而是直接复用 V2 已成熟的文件操作和算法，移除旧架构，优先 Python 标准库与现有 regex/pathspec，少量私有 helper；不新建平台专用依赖或 CLI。V2 约千行作为规模参照，不设硬 LOC 门槛，以功能、正确性及可维护性为准。

AD-009–011 的七工具、Workspace、Provider、多模态降级、FileChange 回调和 Core 组合等公共设计不变；本决策调整实现要求：有界按需读取可复用标准 I/O 而非强制自行编写流式引擎；路径锁可复用 V2 或简单等价实现；标准库批量文件操作允许仅在调用/自然逐项边界协作取消，已开始的操作可能完成；Diff 优先复用 difflib，超预算或复杂比较明确省略/截断，不要求自定义算法或完整大文件 diff。保留原子写、匹配正确性、no-op、必要的链接与预算防护，不以简化为由删功能、限制合法操作。现行实现要求以修订后的 PHASE4.1.md 为准；旧设计及审查的内部算法建议不再具有约束力。

## AD-013 — 基础组件测试与示例独立化（2026-12-13）

负责人确认删除当前 agent-rebuild 根目录 tests/ 的全部六个 Agent 临时 Core Workflow 测试，移除六个旧 Core Workflow 示例，以少量独立 Models、Provider、Tools/Policy、FileTools 示例替代。保留 Core 与 Agent 包内测试，历史需求、报告及验收证据保留，不再要求每个基础组件重复真实 Core Workflow 测试。Phase 1–7 的测试验收以实际组件契约、包内组合及必要边界回归为准；Phase 8/Host 正式跨包功能再增加真正的端到端测试。此决策覆盖历史阶段的根 tests/、Core 示例交付要求及 AD-011/012 中 FileTools 的 Core 集成示例/测试要求，不改变 FileChange、Core 或其他公开接口，不改变历史验收状态。

## AD-014 — 优先实际工具能力：CommandTools 与权限规则暂缓（2026-12-14）

负责人确认暂缓 FileTools Rules、通用 RulePolicy 及内置工具 OperationResolver 的讨论和实施，先完成真正的内置工具能力。保留已验收的 Phase 3.3 函数式 Policy 契约，不修改 FileTools 或恢复 V2 声明式引擎。此决定替代 4.1 后立即讨论规则权限的原开发顺序；此前 FileRule、scope/path/递归策略及通用 RulePolicy 的讨论均未定稿，不作为正式需求。

Phase 4.2 合并命令与进程管理为普通 CommandTools，直接绑定 execute_command、manage_process 两个 FunctionTool，复用 ToolSet。确认 command: str | list[str]：字符串由实例 Shell 解释，列表直接 argv，删除 V2 mode/program/args/script 联合结构。cwd 为路径基准而非沙箱；执行环境默认完整继承当前进程并支持 env 覆盖，不修改父进程或保留白名单，敏感环境变量可随继承进入子进程。Shell 绑定、默认 Bash / Windows PowerShell，默认普通 Pipe，PTY 暂缓。

保留 V2 yield 与硬 timeout 的独立语义、read/wait/write/terminate/list，stdout 与 stderr 合并，显式非消费式 Cursor 优于隐式消费位置：同一缓冲仍保留时可重读，便于 Retry、多消费者及 UI 独立读取；不保证跨进程恢复、永久保存或命令副作用幂等。使用简单有界输出，不移植双流、Preview 或日志系统。CommandTools 实例独立拥有进程与记录，async with/aclose 负责清理，不需要 Session、Invocation、Host、Service/Backend/Environment 或持久化引擎。采用标准库与 V2 成熟启动、输出、取消、平台清理实现，不按 LOC 硬性验收，不增加依赖。默认值、具体参数、返回语义、必要边界及固定 V2 代码引用见 DESIGN §8.5 与 [PHASE4.2.md](requirements/PHASE4.2.md)。按 AD-013 独立测试及示例，不增加临时 Core Workflow。

## AD-015 — Agent 组件独立验收与 SDK 三平台 CI（2026-12-14）

负责人确认 CommandTools Phase 4.2 独立验收，沿用 AD-013 基础组件独立验证原则。GitHub Actions 长期矩阵覆盖 Linux/macOS/Windows Python 3.12 的 Core、Agent 包测试与独立示例；保留 Linux 全仓、隔离包、lint/format/build。Agent 三平台实际通过，但 Windows Core 有独立时钟、超时及 Stream 缺陷。组件验收与整个 SDK 跨平台验收分离；此决策仅解除 PHASE4.2-REVIEW §4.3/6.3 中独立 Core 失败对本次 CommandTools 验收的阻塞，不降低任何公共契约、平台测试或 SDK 整体通过要求。Core 问题由 core-dev 专项调查、修复验收后合 main，再同步 agent-rebuild 复验；不通过跳过测试掩盖失败。详见 [最终验收](reviews/PHASE4.2-ACCEPTANCE.md)。

## AD-016 — 官方 MCP Client 与薄工具适配（2026-12-14）

负责人确认当前 Phase 4 以已验收 FileTools/CommandTools 收口，其他内置工具按需增补，Rules、内置 OperationResolver、独立 Environment 暂缓，进入 Phase 5 MCP Integration。

直接借用官方 MCP Python SDK 2.x Client，不自建 MCPClient 或重复包装协议、Transport、Resources、Prompts、回调、OAuth 等能力。连接所有权、配置、用户交互、Token 持久化、断线重连、刷新、管理及权限由 Host/Agent App 或调用者控制。仅提供 MCPTool 与 load_mcp_tools，复用现有 Tool Protocol/ToolSet/Models/Policy，按远端 JSON Schema 离线校验及适配原内容，结构化结果使用 native，无普通 content 时转 JSON 文本；不增加公共 DTO、不隐式读取资源、不额外业务重试。支持官方 Stdio/Streamable HTTP/旧 SSE，不创建多服务 Registry、自动刷新、流式进度引擎或 Core Operator 包装。使用可选 mcp extra 与懒加载，复用 V2 适配、内容转换和分页源码。依据 AD-013/015 独立包测试及真实三平台 CI；具体契约见 DESIGN §9、[PHASE5.md](requirements/PHASE5.md)。

## AD-017 — Skill 统一资源访问 Protocol 与目录实现（2026-12-14）

负责人确认 Skills 是通用知识/指令/资源访问对象，而不是 LLM Tool 或执行系统。保留 SkillMetadata 及统一 Skill Protocol（metadata/name/description/location、read、list_resources、read_text、read_bytes），当前仅 DirectorySkill；未来 HTTP 等来源可直接实现相同接口，不预建双层 SkillSource 或其他 Backend。location 为通用字符串引用，本地实现额外提供 directory/path；资源路径相对 Skill，不与 FileTools workspace 或权限绑定。普通同步 Python 方法供任意自定义 Workflow 使用；ReAct/Coding Agent 可仅用显式目录发现和 Catalog 生成，将路径交给现有 FileTools/CommandTools，无需 Skill 专用工具。metadata 构造时解析，正文与资源实时读取，不实施 allowed-tools 等扩展语义。发现返回普通列表、错误回调，Catalog 返回纯文本而不自动注入 Prompt。删除 V2 SkillSet、Snapshot、Freeze、Runner、资源分页/DTO、Core Operator 及管理架构。可选 PyYAML extra、懒加载，按 AD-013/015 验证，完整契约见 DESIGN §10、[PHASE6.md](requirements/PHASE6.md)。

## AD-018 — Context Engineering 与 Agent Orchestration 联合推进，Workflow 优先（2026-12-15）

负责人确认 Phase 7 与 Phase 8 不再严格串行：先设计实际 Agent Workflow，再根据具体数据流与执行需求确定 Context、Conversation、Request 组织及后续压缩等能力，联合迭代。不以高级 Context Engineering 全部完成作为编排前置条件。保留 Phase 7/8 编号以维持历史文档引用，具体交付子阶段、节点及公开契约待后续确认。此决定替代先完成 Context 再设计编排的原顺序，不改变已验收 Phase 1–6、Core Runtime 与 Host/产品层边界；Session 生命周期与持久化仍由外部负责，正式编排使用真实跨包测试（AD-013）。

## AD-019 — 可选 Session 与 Local 历史模式（2026-12-16）

*Session 绑定方式及 Workflow 内直接读写外部 Session 的部分已由 AD-021、AD-023 替代；Local 内存工作历史与宿主边界原则保留。*

负责人确认 Agent Workflow 构建时以是否传入 session 对象选择历史模式：不传则默认 Local，在 Invocation Context 记录当前 Turn 的聊天历史，不需要外部对象即可完成多轮 LLM/Tool/审批交互；默认不跨 Invocation 自动延续历史。传入外部 session 则使用其历史，执行过程中实时记录，支持跨 Invocation 连续聊天，不同时维护两份完整历史。两种模式复用同一 Agent Workflow 业务编排，不额外要求 history_mode 参数。SDK 提供历史能力及默认实现，但不接管宿主 Session 生命周期、持久化、并发调度。具体 Session/Conversation Protocol、写入节点与幂等/恢复/Fork 处理待设计。先研究实际压缩实现（触发、范围、摘要复用及状态归属），再确定压缩和 session 是否拆分；本决策不确认任何压缩接口、内部数据结构或策略。继续 AD-018 联合设计，不进入实现。

## AD-020 — 实时工作历史直接压缩替换，与用户历史分离（2026-12-16）

负责人确认 Conversation 是供后续 LLM 调用使用的实时工作历史，不负责完整聊天归档；压缩成功后直接替换当前历史，后续交互继续追加。Local 由 Invocation Context 保存当前工作历史，Session 使用外部对象。完整用户展示与历史回顾独立使用 User Events 记录，可靠持久化由外部负责，不将当前 Core 尽力投递语义解释为完整归档保证。无需维护原始历史与压缩视图的双份 Conversation、历史范围替换映射或压缩版本系统；不限制外部自行保存历史或既有 Checkpoint/Fork 语义。沿用 AD-019，两种模式的具体写入与恢复边界、Session/Compaction 是否分离、预算、触发、范围选择、算法及 Protocol 尚待确认。

## AD-021 — Invocation 级 Session 绑定与独立 ContextPolicy（2026-12-17）

*本决策中将 Session 对象通过 Runtime Bindings 传入 Workflow 及由 Session 提供历史/资源读写的部分已由 AD-023 替代；保留“Workflow 不绑定 Session/SessionStore、通过 Core 通用 Runtime Bindings 在 Invocation 创建时注入外部依赖、ContextPolicy/Compactor 独立于历史存储”的核心方向。*

负责人确认 Workflow 不绑定 Session 或 SessionStore，Builder 直接接受默认资源，不要求 AgentResources 容器。Session 与 Invocation 在创建时关联，可由 session.create_invocation(workflow, ...) 提供便利入口。采用 Core 通用 Invocation bindings / RuntimeAPI.bindings 传递外部对象引用，Agent 仅需绑定 Session 对象；Workflow 不接触 SessionStore、Session ID 或外部存储实现，不将绑定身份写入可变 Invocation Context。未绑定 Session 时为 Local 模式，绑定则使用 Session 历史。Session 提供历史与资源访问，运行中按需读取当前覆盖值，未指定项使用 Workflow 默认值；外部决定更新时间。ContextPolicy 独立于历史存储，可由 Workflow 默认配置或 Session 资源覆盖，Local 同样支持压缩；沿用 AD-020 直接替换工作历史。Runtime Bindings 属 Core 通用能力，目前尚未实现，具体生命周期及恢复/Fork 契约由 Core 设计确认，不引入 Agent 专用 Core 机制。Session/ContextPolicy 详细签名、节点边界、资源一致性及外部写入幂等仍待讨论。本决策仅替代 AD-019 的构建时 Session 绑定方式，不改变历史所有权或宿主生命周期边界。

## AD-022 — Tool.default_policy 归属工具本身与求值边界（2026-12-23）

负责人确认工具的默认兜底权限（例如对动态加载的 MCP 工具默认要求 `ask`）应与工具规则一起直接绑定在具体 `Tool` 对象上，而不是配置在 Agent 编排依赖（`AgentDeps`）中。运行期间外部如需调整工具权限，直接修改 `ToolSet` 中具体 `Tool` 实例的 `policies` 或 `default_policy` 即可生效。

为此对 Phase 3.3 与 Phase 5 做出最小增量调整（并经实施前审查对齐 F1、F2、F8）：`Tool` Protocol、`FunctionTool` 与 `MCPTool` 新增可变属性 `default_policy: ToolPolicy | None = None`；`load_mcp_tools` 在入口一次性物化 `policies`（兼容生成器与跨分页）并批量绑定至各工具（每个工具持有独立列表）；`evaluate_tool_policy(..., default_policy=..., parsed_args=...)` 保留单次调用覆写参数，缺省时通过 `getattr(tool, "default_policy", None)` 安全读取以向后兼容旧自定义 `Tool`，并支持传入预解析 `parsed_args` 使上层可准确区分模型参数错误与策略异常。`ToolSet` 保持纯集合不变。历史 `PHASE3.3.md`、`PHASE5.md` 保留原貌，增量契约见 [TOOL-DEFAULT-POLICY.md](requirements/TOOL-DEFAULT-POLICY.md)。已于 2026-12-24 验收（提交 `b0c5b71`，见 [最终验收](reviews/TOOL-DEFAULT-POLICY-ACCEPTANCE.md)）。

## AD-023 — 工作历史归 Invocation.context，活体依赖归 Core Runtime Bindings（2026-12-23）

*部分替代 AD-019、AD-021 中关于在 Workflow 内部绑定并读写外部 Session 对象的设想。*

负责人确认彻底分离「Turn 内工作状态」「进程内运行期依赖」与「跨 Turn 会话管理」三类职责：

- **Turn 内工作历史归 `Invocation.context`**：每次 Turn 开始时由外部将当前 `history: list[LLMItem]`（及可选 `last_usage`/`token_anchor`）浅拷贝传入 `Invocation.context`，执行过程中由各节点 `OutputBinding` 通过 `ContextPatch` 原地原子推进，结束或到达稳定边界后从 `InvocationResult.context` 读回。消除无缓存 DB Session 的 O(N^2) 重复读盘开销，并使 `checkpoint()` 与工作历史天然原子一致，彻底消除外部 DB 与 Core Checkpoint 撕裂风险。
- **活体运行期依赖归强类型 `AgentDeps` + Core `Runtime Bindings`**：通过 Core 新增的通用 `Invocation(..., bindings={"agent": deps})` 与 `RuntimeAPI.current().bindings` 注入 `AgentDeps`（涵盖 `provider`、`model`、`instructions`、`tools`、`skills`、`tool_policy_context`、`mailbox`、`context_injectors`、`compactor`、`max_steps`、`output_contract`、`stop_checker`），替代字符串键异步资源查询，保持 `WorkflowIR` 可跨会话并发复用且不污染 Checkpoint。
- **Session 管理、运行驱动、单会话并发防重入与持久化归还 Host**：SDK 不提供内置 `AgentSession.run()` 或内存并发锁，仅提供无状态的 Context 读写辅助函数（`agent_initial_context`/`extract_agent_history`）。

详见 DESIGN §11–12、[PHASE8.md](requirements/PHASE8.md) 及 Core [RUNTIME-BINDINGS.md](../../autoagent-core/docs/requirements/RUNTIME-BINDINGS.md)。已于 2026-12-24 随 Phase 8 验收（最终提交 `73e7d2f`，见 [最终验收](reviews/PHASE8-ACCEPTANCE.md)）。

## AD-024 — 上下文工程分离 ContextInjector、两级 ContextCompactor 与 Mailbox（2026-12-23）

负责人确认 Phase 7 拆分为三项职责正交的独立能力，并对齐 V2 成熟实践及实施前审查（F3–F6）：

- **`ContextInjector`**：同步/异步函数式扩展点，负责每轮动态上下文（时间、Todos、检索结果等）临时注入，只拼入本次 `LLMRequest` 而不写入长期工作历史，保护 KV Prompt Cache。
- **`DefaultContextCompactor`**：采用记录 `ephemeral_tokens` 的 `TokenAnchor` 增量估算（$O(\Delta)$ 且不重复计费临时注入），支持窗口预算、绝对预算与关闭模式，区分软目标（`target_ratio=0.30`）与硬上限（`input_limit`）；采用两级压缩——Level 1 零 LLM 成本裁剪保护窗口之外的大段旧工具输出/媒体；Level 2 沿用 V2 `DEFAULT_COMPACTION_PROMPT` 与分批增量滚雪球摘要，保护末尾最新用户消息与 `protected_tail_items`，以每轮模型输出及其闭合工具批次切分原子交互单元（绝不拆散 `tool_call`/`tool_result` 与 `LLMReasoning.native`），压缩后直接替换工作历史（`AD-020`）。
- **`Mailbox`**：借鉴 V2 Signal 语义提供有界多通道收件箱（`Mailbox` Protocol 含非破坏性 `peek()` + `InMemoryMailbox`），统一承接运行中用户 Steering 插话与多 Agent 异步通信，不入侵 Core `SystemCommand`。

详见 DESIGN §11、[PHASE7.md](requirements/PHASE7.md)。已于 2026-12-24 验收（提交 `c32dde4`，见 [最终验收](reviews/PHASE7-ACCEPTANCE.md)）。

## AD-025 — 六节点单回边 Agent Workflow、结构化输出修复与统一完成闸门（2026-12-23）

负责人确认 Phase 8 标准 Agent Workflow 采用 6 节点单回边拓扑：`start -> prepare_request -> llm_call -> (tools_execute?) -> evaluate_completion -> (prepare_request | finish)`，并经实施前审查明确边界（F6–F10）：

- `start` 负责在追加本轮用户输入前自动执行 `repair_dangling_tool_calls`，修复硬打断（`cancel()`）或异常留下的未闭合 `LLMToolCall`；
- `prepare_request` 采用 `Mailbox.peek()` → 注入/压缩 → 成功后 `Mailbox.drain(limit=len(peeked))` 顺序，消除注入/压缩失败或取消时的消息丢失窗口，并与 `llm_call` 分离以确保模型重试不重跑压缩与消息消费；
- `tools_execute` 复用 Core `Map` 与 `Suspension/Continuation` 完成并发执行与工具级审批；先独立解析参数分离模型参数错误与策略异常，审批挂起保存可序列化 `PendingToolApproval(call, definition_hash)`，恢复时校验工具存在、定义哈希未变且当前策略不为 `deny`；
- `evaluate_completion` 作为全图唯一循环闸门与唯一 Back Edge 起点，按统一优先级依次处理：① `max_steps` 上限（未执行 `tool_calls` 自动补齐 `[Not executed: maximum step limit reached]` 后正常路由至 `finish` 返回 `AgentOutput(parsed=None, stop_reason="max_steps")`，确保正常终态历史闭合）；② 两条分支统一先非消费窥视 `mailbox.has_pending()`；③ 工具分支自定义 `StopChecker`；④ 无工具分支 `OutputContract` 结构化输出校验与有限次自动打回修复（耗尽抛 `OutputValidationError`）及自定义 `StopChecker`。

详见 DESIGN §12、[PHASE8.md](requirements/PHASE8.md)。已于 2026-12-24 验收（初版 `9a43fc2`，审查修复 `73e7d2f` 将等待工具的模型响应收敛为公开 `AgentState.pending_response`，见 [最终验收](reviews/PHASE8-ACCEPTANCE.md)）。
