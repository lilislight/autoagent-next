# Phase 3 最终收口评审 — Tools 与 Provider 基础能力

- 评审日期：2026-12-10
- 收口代码基线：`agent @ 2eea8df431767db0ca099d58f49ee654b14be3fd`
- 结论：**通过本阶段范围内的最终代码复审，建议负责人验收；不再安排额外修复或重构轮次。**
- 状态：待负责人正式确认；本文不是负责人验收记录。
- 依据：[阶段需求](../requirements/PHASE3.md)、[设计](../DESIGN.md)、[第一轮评审](PHASE3-IMPLEMENTATION-REVIEW.md)、[第二轮评审](PHASE3-IMPLEMENTATION-REVIEW-2.md)、[最新实现与验证报告](../reports/REPORT-PHASE3-TOOLS.md)。历史评审保留，是否继续处理以本文收口分类为准。

## 1. 收口原则

负责人已明确：先实现简单、可用的初始版本，在后续 Agent 编排和真实使用中逐步完善边界，不在基础设施阶段追求穷尽所有特殊情况。

本轮以实际核心功能、已确定的公开契约和已发现的真实回归为审查范围。不是对任意 Python 类型、任意第三方 Schema 或任意厂商兼容协议的完备性证明。不能因为一个尚未支持的边界场景而自动开启下一轮修复。

保留已验证的正确修复，删除不必要的自动推断，不整体回退代码，也不为追求更少行数再次重构 Tools。

## 2. 当前实现复审

最新代码相对 `94dff63` 仅修改四个 Provider 源文件、Provider 回归测试及实现报告。Tools、Models、Core、依赖和公开接口未在第五轮修改。

| 范围 | 收口结论 |
| --- | --- |
| Models 与 Tool Result | 保留统一模型和 Phase 3 content/is_error 输出契约 |
| Tool / FunctionTool | 支持普通函数、可选装饰器、同步直接执行、异步 await；Pydantic 参数校验与实际执行分离 |
| ToolSet | 纯集合，无执行或权限管理职责 |
| Policy / Operation | 声明式和函数式策略、实例级动态绑定、可选 Operation、独立判断、deny > ask > allow |
| PreparedToolCall | 单次准备复用；需要权限事实时惰性生成；无 Policy 不依赖事实投影 |
| 外部 Tool | 最小 Tool 契约，默认 JSON Schema 校验；需要自定义准备时与执行成对 |
| Provider | 维持 HTTPX 与协议适配层，普通匿名回放、连接专属数据身份限制、原生配置覆盖与有限的 Strict Schema 适配 |
| Examples | 六个可执行公开 API 示例保留 |

### 2.1 第五轮 R23–R25

| 编号 | 代码复审 | 结论 |
| --- | --- | --- |
| R23 | Chat 与 Responses 提前 collect_provider_options，跳过已被完整替换的 tools / response_format / text 的 Strict Schema 编码，再浅合并原生覆盖；stream 仍由调用方法决定。测试覆盖协议级/连接级优先级、非匹配作用域、部分覆盖。 | 关闭 |
| R24 | HTTPConnection 使用去除 Query 后的 raw_path 拼接编码路径，保持 %2F / %25 语义，Query 使用既有合并方式。MockTransport 回归覆盖相对、前导斜杠、空及绝对路径和外部 Client。 | 关闭 |
| R25 | 删除 _allows_null、引用追踪、可选 nullable 自动提升 required 和 default 删除逻辑。保留对象节点基础适配和明确不兼容错误。必填可空字段仍可用，默认值与 Default Factory 不被擅自改变。 | 关闭；以有限转换边界收口，不继续扩展 |

源码依据（相对包 src/autoagent/agent）：providers/openai_chat.py、providers/openai_responses.py 的 build_request / _encode_output_options；providers/http.py 的 _HTTPConnection.build_request；providers/_openai_common.py 的 prepare_strict_json_schema / _prepare_schema_node。

回归依据：tests/test_providers_review_regressions.py 中 test_r23_provider_options_override_bypasses_strict_schema_validation、test_r24_http_url_joining_preserves_percent_encoding、test_r19_r25_openai_strict_schema_conservative_boundary 与更新后的 strict schema 回归。

### 2.2 历史问题处置

- R1、R3/R4、R6–R9：原复审的明确缺陷已按历轮要求修复。保留真实正则超时、参数绑定一致性、外部工具准备契约、原生 typed extras 等机制。
- R10–R16：权限事实惰性转换、常见 Alias/RootModel/Dataclass、敏感值、有限数校验及 Schema 错误反馈等已完成主要场景修复。剩余特殊类型表达边界见第 4 节，不继续穷举。
- R17–R22：保留标量归一化、匿名普通 Reasoning 回放、HTTP Query 组合、bool 索引排除、空 instructions 一致性；R19 以本轮 R25 的保守转换策略为最终边界。
- R2 保留 V2 数值比较语义，不擅自改为数学相等；R5 保留局部注解解析 fallback，非阻塞。
- 此次在已约定范围内未发现新的验收阻塞项。上述关闭是针对已有问题和代表性场景的复审判断，不是宣称消除所有潜在缺陷。

## 3. 保留的最小职责

### 3.1 Tool 与权限

Pydantic 定义和校验参数；Tool 执行同一次校验得到的有效参数；Policy 只消费可信的 JSON 事实并返回决定；外部编排负责按 allow/ask/deny 决定是否调用执行入口。

- 保留现有单次准备、惰性投影、基础字段与标量归一化、事实隔离，不回退到可能改变实际值的展示 serializer。
- Tool 的合法参数范围不要求等于 JSON 权限事实的可表达范围。没有 Policy 时不要求投影；绑定 Policy 后不能忠实表示的值应明确失败，不能以丢字段、伪造值或默认 allow 代替。
- 事实是可信内部输入，不默认发给 LLM 或日志。自定义策略、handler 的主动日志及异常内容由其作者负责；框架不是敏感信息管理或资源沙箱系统。
- PreparedToolCall 是一次调用的临时准备结果，不是审批令牌或持久化恢复点；调用方不应修改准备结果、底层参数或其身份来规避权限。直接 ainvoke 是可信低层执行入口，不自动授权。
- 不再新增自定义类型转换分支、通用 Mapper、Context、Manager 或 Executor 来追求全面兼容。实际编排遇到具体需求再决定是否需要扩展。

### 3.2 Provider 与 Strict Schema

Provider 是协议 Adapter，不是 Schema Compiler。

当前保留的适配：在 strict=True 的对象节点补缺失的 additionalProperties=false（这是严格模式的显式封闭对象约束，不应称为对任意 JSON Schema 的语义无损变换）；对根对象、显式 additionalProperties 冲突、非空 properties 缺 required 成员进行基础检查。明确拒绝自动把可选字段转必填，即使可空字段或 default_factory；不静态推断任意引用、组合约束和厂商支持子集。

strict=False 和匹配作用域的原生 provider_options 可用于明确控制 Schema；不应为通用模型或 FunctionTool 增加 OpenAI 专属参数限制。剩余厂商协议校验由目标服务承担，通过已有 Provider 错误契约反馈。R23 保证上述 Schema 对应字段的覆盖路径，不额外承诺所有通用字段的所有无效组合均可绕过各自协议检查。

普通可表示的响应可以匿名回放；需要连接身份的 native 数据仍要求匹配连接。真实厂商扩展在实际集成时增量处理，不自动删除必要的原生数据。

## 4. 已知边界与后续处理（均不阻塞当前阶段）

| 事项 | 当前使用边界 / 后续处理 |
| --- | --- |
| 任意 Python 对象的权限事实表达 | 不保证所有 Validator 产物可投影为 JSON；无 Policy 正常执行，有 Policy 且不能忠实表达时明确失败。实际需求出现再扩展。 |
| 特殊 Alias / 局部前向注解 | 已知内部保留名加多段 AliasPath、stdlib Dataclass 的局部前向注解存在 Pydantic Schema/别名解析局限。依赖权限路径时使用已验证的模块级定义、普通 alias 或 Pydantic Dataclass，并核对实际 Schema/Facts；不能假定未支持的路径会命中规则。 |
| Strict Schema 厂商差异 | 有限基础适配，不保证任意 Schema / 模型 / 兼容网关接受；可使用必填 nullable、strict=False 或原生覆盖。真实服务集成时验证。 |
| HTTPX 外部 Client 带 Query 的上游行为 | 外部 Client 的 base_url 初始化可能改写 query；优先使用 client.params 或显式 Provider base_url。无需自行实现 URL 系统。 |
| Schema 校验重复构造、Definition 双重复制 | 保留现状。没有实际性能数据不新增缓存、失效机制或改变数据所有权契约。 |
| 静态类型、第三方类型特殊组合 | 不引入额外限制或全量兼容专项；基于具体使用反例迭代。 |
| 审批、资源安全、TOCTOU、并发同步、持久化 | 仍属于后续编排/宿主阶段；当前不把工具权限判断视为完整安全沙箱。 |

这些记录是能力边界或后续候选事项，不是新的 Coding Agent 待修复清单。真正出现已支持正常调用的错误、权限绕过、数据损坏或明确协议/契约回归时，仍按正常缺陷流程修复；不能以收口为理由忽略已知核心正确性问题。

## 5. 验证与代码量

以下执行结果来自 Coding Agent 最新 [实现报告](../reports/REPORT-PHASE3-TOOLS.md) §4–5；本次 Review Agent 通过 GitHub 读取实际源码差异、回归测试和报告，未独立执行完整仓库测试或真实模型 API，不将报告结果表述为独立复跑。

| 项目 | 实现报告结果 |
| --- | --- |
| uv sync --all-packages | 通过 |
| Agent 包测试 | 151 passed |
| Agent 隔离测试 | 151 passed |
| 全 Workspace | 480 passed（Core 329 + Agent 151） |
| 六个 Examples | 6/6，-W error 通过 |
| ruff check / 包源码测试示例 format | 通过 |
| Agent build | sdist + wheel 通过 |
| 全仓 format | 仍有六个已披露的既有文档格式差异，非本阶段阻塞 |

代码量采用实现报告 wc -l 口径（含空行与注释）：Tools 1,740 行，第五轮未增加；相对第一轮修复的 1,771 行少 31 行。四个本轮 Provider 文件由 2,958 行减至 2,898 行，净减 60；Strict Schema 区域由 185 行减至 109 行。不以行数单独判断质量，不继续设定精简指标。

## 6. 阶段结束与后续原则

1. 以 2eea8df 为 Phase 3 收口基线。**不再发起新的全模块补丁轮次、全面精简或特殊类型兼容性专项。**
2. 负责人确认后正式标记 Phase 3 已验收；已知边界随版本保留。下一阶段优先用最小可执行 Agent 编排验证 Models、Provider、Tools 的真实组合，具体 Core 集成设计另行讨论，不在本文预设。
3. 后续开发默认先实现核心用法和清晰的职责边界；通过少量代表性端到端示例证明正确性，在实际需求出现后完善能力。
4. Review 应区分：明确契约/正确性缺陷（阻塞与否依据实际影响）、尚未定义的设计问题（先讨论）、明确能力限制（记录，不默认阻塞）、可选优化（有实际收益再做）。
5. 同一机制反复产生问题时，先审查职责和设计，不继续逐个特殊情况加补丁。允许删除不必要的机制，不能为了简单或性能限制已确认合法用法，也不能为了穷尽边界而重复实现成熟库。
6. 不新增功能或修改已批准的公开契约来完成验收。本次仅记录收口结论和路线图进度；不修改 AGENTS.md、DESIGN.md、DECISIONS.md、requirements 或任何源码。通用开发规则如需写入 AGENTS.md，由负责人另行确认。

**最终建议：保留当前实现，结束 Phase 3 修复循环，进入实际 Agent 集成与开发。**
