# AutoAgent Agent — 设计决策

本文记录经负责人确认的重要设计选择及取舍，不替代 DESIGN 或阶段需求。不追溯编造 Phase 1 的历史决策。

## AD-001 — 原生 HTTPX 与组合式 Protocol Adapter

- 日期：2026-12-09
- 状态：已确认
- 决策：分别提供 LLM/Embedding Provider 接口；HTTP Provider 组合 AsyncClient 与无单次调用状态的 Protocol Adapter；独立 SSE 解析。允许非 HTTP 实现。
- 原因：Phase 1 已有统一 Models，直接控制 HTTP 请求和原始响应可减少 SDK 转换及复杂继承；HTTPX 已提供连接池、异步和超时能力。
- 取舍：相比厂商 SDK/LiteLLM，需要自行维护协议映射、SSE 和错误处理。暂不引入独立通用 Transport 层，等实际需求出现再评估。

## AD-002 — 原生 Options 是 JSON body 逃生口

- 日期：2026-12-09
- 状态：已确认
- 决策：公共字段 → 通用协议 Options → 连接专属 Options → 实际方法流式模式；同级后者优先，浅层合并。允许覆盖 model、input/messages、tools 等 body 字段。连接地址、认证、HTTP headers/query、timeout、Client 配置独立，不使用全局键名黑名单。
- 原因：让调用者使用尚未被统一模型覆盖的原生能力，避免协议演进时框架提前阻断合法请求。
- 取舍：原生覆盖可使实际请求不同于统一模型字段，调用者需承担该显式覆盖的语义；不能以统一 Request 直接推断实际 wire body。

## AD-003 — 方法决定调用模式，拒答保留在终态

- 日期：2026-12-09
- 状态：已确认
- 决策：ainvoke/astream 分别决定非流式/流式；LLMRequest.streaming 仅作上层提示。拒答片段累积进入最终 response.refusal，不新增 Delta kind。每次流状态独立，成功仅一个 Completed，不限定具体解码器内部接口。
- 原因：明确调用者的执行意图，避免字段冲突处理及额外模型类型。
- 取舍：当前统一流式事件不提供拒答文本实时观测。

## AD-004 — Provider 只执行已准备的模型请求

- 日期：2026-12-09
- 状态：已确认
- 决策：调用者负责资产解析、模型选择、重试与业务结果判断；Phase 2 不提供 AssetSource 解析注入钩子。未解析资产明确报告不支持。Provider 不自动解析业务结构化输出或将正常拒答/截断转换为调用错误。
- 原因：保持协议转换不依赖资源系统、业务状态或 Core；避免重复调度与宿主耦合。
- 取舍：调用者需提前准备有效来源；实际协议兼容缺口通过首批实现和 fixture 发现，Phase 1 不提前修改。

相关记录：[设计评审](reviews/PHASE2-DESIGN-REVIEW.md)、[正式需求](requirements/PHASE2.md)。

## AD-005 — Tool 是能力，函数输出与 LLM 交互结果分离

- 日期：2026-12-09
- 状态：已确认；对 Phase 1 ToolOutput、LLMToolResult 的定向变更，以及 Phase 2 对应编码逻辑的后续增量授权（历史验收仍有效）。
- 决策：统一 Tool 契约、隐式 FunctionTool 和可选 @tool；原生 Python 依赖绑定、同步直接执行/异步 await。删除 ToolOutput、LLMToolResult.structured_content 和 metadata；直接复用 LLMContent，保留 is_error 及原有交互身份/native 字段。参数错误与执行错误转为模型可读结果，不引入自定义业务异常体系。
- 原因：普通方法返回值就是输出，MCP 协议结果包装不应强加给所有本地 Tool。错误标志有真实厂商协议价值，工具开发者无需维护它。
- 取舍：不保留通用结构化/应用侧 artifact 双通道；MCP 扩展由未来适配层处理，原生结构化数据转换为内容。已验收 Provider 仅修改工具结果相关部分。

## AD-006 — ToolSet 是纯集合，Policy 绑定在 Tool 实例

- 日期：2026-12-09
- 状态：已确认
- 决策：名称唯一、动态增删替换的 ToolSet 不负责执行与权限；一个 Tool 至多一个 Policy，多个实例可共享。实例支持运行中更换或解除引用；声明式配置按不可变值使用，替换而非原地编辑共享对象。装饰器可提供默认绑定。保留声明式及普通同步/异步函数式决策。
- 原因：Agent App 需实时修改权限及工具绑定；按实例持有引用避免为不同 Agent 重复定义业务函数、避免共享配置被意外编辑。
- 取舍：共享实例的绑定变化对该实例的所有持有者可见；独立权限的使用者创建独立 Tool 实例。外部编排决定等待调用的重新授权与已发布工具绑定。

## AD-007 — 保留 V2 权限表达能力，移除 V2 运行环境耦合

- 日期：2026-12-09
- 状态：已确认
- 决策：保留 allow/ask/deny、全匹配优先级、Condition/Rule、默认值、explain、函数式 Policy；消费有效参数、定义、可信外部 Context、可选 Tool 自定义 Operation/Schema。权限判断独立入口，不给 Tool 增加 check_permission，不由 ToolSet 执行。参考 V2 同一准备结果生成执行参数与 JSON 权限事实；不得因重复解析改变被授权的实际参数。
- 原因：保留资源级及参数级权限、共享策略和 UI 配置能力，而不引入 ToolContext、ApprovalMode、宿主及 Runtime 耦合。
- 取舍：不实现审批或跨恢复边界授权协议；具体参数准备接口需要通过可执行示例验证。缺失 Operation 不表示安全；具体工具负责真实副作用和资源一致性。

相关记录：[Phase 3 正式需求](requirements/PHASE3.md)、[Phase 3 设计评审](reviews/PHASE3-DESIGN-REVIEW.md)。
