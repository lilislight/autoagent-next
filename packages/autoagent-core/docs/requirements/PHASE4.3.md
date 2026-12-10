# Phase 4.3 — User Event

## 1. 目标与边界

基于 7c5eeeeb（Phase 4.2 已验收，含可选 LoggingRuntimeEventSink），沿用 V2 的 Node 声明式 UserEventMapper。User Event 是业务/UI 消息，不是 Runtime Event、Watch、State Operation 或恢复记录。遵守 AGENTS.md 与既有执行契约。不实现 Session、存储、Recovery、UI、跨 Invocation 消息或通用 emit API。

## 2. 配置与触发

Node 可选配置 user_events，按阶段分别绑定统一的 UserEventMapper 类型；同一 Mapper 可用于多个阶段。配置随 Workflow/IR 使用，不绑定 Operator，不侵入 Operator、Reducer、InputMapping、OutputBinding、Condition 或 Aggregation。Mapper 接收 UserEventContext，返回 UserEventSpec 或 None。采用同步 Mapper，以下阶段名为本轮建议命名：

| 阶段 | 触发边界 | value |
| --- | --- | --- |
| chunk | 每个通过契约的有效 Stream Chunk，按实际消费顺序 | 当前 Chunk |
| call_output | 每个 OperatorCall 最终成功，有效结果已接受 | Call 输出（Stream 为 reducer 最终结果，Map 为单 Unit 输出） |
| node_output | Node 最终输出有效，聚合及 Binding 成功提交后、路由前 | Node 输出 |
| suspended | 有效 Suspension 已登记且可观察/响应 | request、intermediate output 及挂起身份 |
| responded | 整个 respond/resume 批次原子接受后，按实际接受项分别映射 | 已接受的 response，关联原 Suspension |
| error | Node 自身最终失败已确认 | 安全的 ErrorInfo |

不为普通开始、取消、每次 Retry 失败、失效挂起、非法回复或 Edge/Scheduler 错误增加阶段。普通 Node 可同时配置 call_output 与 node_output；空 Map 无虚构 Call；返回 Suspension 不是最终 Call Output。Map+Stream 可同时触发三个输出阶段。Chunk 是已验证的部分进度，不保证 Reducer 或整个 Call 成功；具体映射插入位置不改变现有消费、关闭、Retry/Timeout 语义。后续失败不撤回已发出的真实进度，重试产生的新 Chunk 按实际 Attempt 区分。

## 3. Context、Spec 与交付接口

- UserEventContext 只提供当前输出/结果 value 与执行身份，不提供原始 Operator/Node/Invocation Input、完整 Invocation Context 或历史数据。建议包含 phase、invocation_id、node_id、scope；适用时附 unit_index、attempt、segment_index、handler/handler_name、suspension_id。身份沿用现有 Occurrence/Call；Node 阶段不伪造 Call，响应接受不代表 Continuation 已开始。
- UserEventSpec 包含用户自定义非空 kind 和 payload（沿用 JsonValue）；None 表示不生成事件，Spec 的 payload 为 None 是有效数据。Mapper 可将已有合法 DTO 输出转换为业务消息。Context 数据安全只读或等价隔离，不允许修改 Runtime。
- UserEvent 为独立不可变或等价隔离的事件，携带 invocation_id、独立 Invocation-local sequence、绝对 timestamp（Unix µs）、kind、payload 和适用的来源身份。有效事件实际生成时分配序号；不与 Runtime Event 共用计数，不新增 Event UUID、Call ID、persist、Level 或数据库字段。
- Invocation 增加可选 user_event_sink，UserEventSink.append(event: UserEvent) -> None 同步交付。与 Runtime Event Sink 独立，可任意组合；没有 Sink 或对应阶段没有 Mapper 就跳过相关工作。公开类型从 autoagent.core 导出。

示例（具体 API 字段命名可按现有风格整理）：

    def mapper(ctx: UserEventContext) -> UserEventSpec | None:
        return UserEventSpec(kind="assistant.delta", payload=ctx.value)

    Node(
        id="llm",
        operator=llm_operator,
        stream=Stream(reducer),
        user_events={"chunk": mapper, "call_output": call_mapper},
    )

## 4. 语义保护与性能

同步映射、校验和即时交付，不引入额外 Task、缓冲、历史、ACK、重试、flush 或持久化协议。普通 Mapper 异常、非法 Spec/payload、普通 Sink 异常尽力独立 logging，不改变业务 Retry、FailurePolicy、已提交结果或后续交付；不吞掉 Core 缺陷与 BaseException/控制信号。慢 Mapper/Sink 可以阻塞真实执行，不调整既有时钟或预算。

先完成对应事实的状态提交，再调用外部 Mapper/Sink。有效挂起允许立即同步 respond；批量响应完整提交后才映射；不可重试 Map 失败先失效挂起。保留合法控制与原子性，不因重入暴露部分提交或读已释放数据，不对其他合法工作增加限制。部分进度与业务结果独立，无 exactly-once、去重或回放承诺。

关闭时无专用时钟、序号、Context/Spec/Event、快照、历史状态；未配置 chunk mapper 不为每个 Chunk 调用或构造上下文。仅按需保留真实在途的最小身份元数据，不能依赖 Runtime Event 开启、预分配全部 Unit 或延长输入/输出驻存。允许安全共享现有不可变值；交付后释放临时引用。外部 Sink 自行决定是否存储 Chunk 或其他消息。

## 5. 验证与交付

- 测试分阶段配置、Mapper 复用、None、非法返回/载荷、独立 Sink 与序号、无 Sink/无对应 Mapper 跳过，以及与 Runtime Event 任意组合。
- 覆盖普通同步/异步 Operator、Map/空 Map、同步/异步 Stream、Map+Stream、聚合/Binding 失败、Retry/Timeout、Loop、挂起/Continuation、批量 respond/resume、三种 FailurePolicy 与取消。验证真实输出、来源身份、触发顺序、无虚构事件及同步重入状态一致性。
- 覆盖 Mapper/Sink 普通异常隔离、控制异常传播、数据隔离与释放、慢交付，不为映射保留历史数据。
- 按 AGENTS.md 执行 Core 全量、isolated/workspace、lint/format/build。以本阶段基线同环境对照 Off、仅 User Event、仅 Runtime Event、同时开启，重点普通链、大 Map、100K Chunk Stream、未配置 chunk mapper 的快路径及代表性载荷，记录事件数量、耗时、内存及局限，不设任意性能阈值。
- 保存 benchmarks/phase4.3-user-event/ 脚本和原始测量，新增 docs/reports/REPORT-PHASE4.3.md，提交并 push core 交审查。Coding Agent 不修改设计/需求或自行验收。契约冲突先报告确认。
