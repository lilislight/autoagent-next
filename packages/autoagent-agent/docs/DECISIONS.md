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
