# Phase 4.3.1 — EventSink 统一、User Event 配置与审查修复

## 1. 目标

以 `d0d0098fc8213188e5c98813f19765fe4390eaed` 为基线，统一事件交付公开接口、改善 Node 的类型化 Mapper 配置，并修复 Phase 4.3 Review 发现的问题。遵守 AGENTS.md、DESIGN 及既有执行契约。仅替代 Phase 4.2/4.3 中相关 Sink 和 Mapper 配置接口；其余 Event 类型、记录级别、触发点、Context、Spec、数据所有权与执行控制语义继续有效。不引入 Recovery 或存储机制。

## 2. 统一 EventSink

公开接口如下（具体内部实现自由）：

```python
class EventSink(Protocol):
    @property
    def runtime_event_enabled(self) -> bool: ...

    @property
    def user_event_enabled(self) -> bool: ...

    @property
    def runtime_level(self) -> RuntimeEventLevel: ...

    def append_runtime_event(self, event: RuntimeEvent) -> None: ...
    def append_user_event(self, event: UserEvent) -> None: ...
```

- Invocation 仅接收可选 event_sink: EventSink | None。直接替代 RuntimeEventSink/UserEventSink 双接口和 user_event_sink 参数，不长期维护兼容双轨；迁移现有测试、示例及有效消费者，不删减测试覆盖。
- 两个 enable 独立，在 Invocation 创建时确定采集策略；无 Sink 或均关闭时两者均 Off。RuntimeEventLevel 仅 basic/standard/full，不包含 None/off；仅 Runtime Event 启用时读取、校验和使用 runtime_level。User Event 无 Level。未启用的一方不创建 Recorder、不采集专用时间、身份或业务数据，不调用其交付方法。
- 两类 Event 的对象、Recorder、Invocation-local sequence、触发边界及异常隔离仍独立；只共享外部 Sink 对象。保留同步即时交付、合法重入与共享 Sink 能力，不增加全局排序、队列、锁或后台任务。
- 提供内置可选 LoggingEventSink，实现两个方法；建议默认 runtime_event_enabled=True、user_event_enabled=True、runtime_level="basic"，支持 logger 和 log_level（默认 INFO）。默认值为本轮落地选择，不代表 Invocation 自动启用。复用已有 Runtime Logger 的实际行为与日志级别过滤；User Event 同样输出身份、kind、payload 等信息，LogRecord 可访问原始 user_event（Runtime 仍为 runtime_event）。不强制 Core 序列化或持久化；Logger 自己处理所需编码。默认无 Sink 的行为保持不变。
- 公开类型及内置实现从 autoagent.core 导出。外部可显式继承 Protocol 或结构化实现，例如分别将 Runtime Event 写到 trace、User Event 发给 UI。

## 3. Node 的类型化 UserEvents 配置

```python
@dataclass(frozen=True, slots=True)
class UserEvents:
    chunk: UserEventMapper | None = None
    call_output: UserEventMapper | None = None
    node_output: UserEventMapper | None = None
    suspended: UserEventMapper | None = None
    responded: UserEventMapper | None = None
    error: UserEventMapper | None = None

Node(
    id="llm",
    operator=llm_operator,
    user_events=UserEvents(
        chunk=chunk_mapper,
        node_output=output_mapper,
    ),
)
```

Node.user_events 为 UserEvents | None，替代旧字符串字典配置，不保留双套 authoring API。公开字段支持 IDE 补全、静态类型检查；WorkflowCompiler 继续校验配置对象、每个已配置 Mapper 的同步性和调用签名，避免将配置错误推迟至执行阶段。不限制原有合法 Mapper 复用与组合，不因某阶段当前不可达就禁止配置。IR/执行路径使用适当的不可变配置，不要求特定内部布局。

UserEventMapper、UserEventContext、UserEventSpec、UserEvent 的既有结构与六阶段语义不变；只给当前结果及身份，绝不增加 Input 或完整 Invocation Context。无相应 Mapper 时跳过采集；空配置等效于未配置。无新 emit API、persist 或业务级别。

## 4. Review 问题修复

先复现再做针对性修复，避免为了满足审查意见改变正确行为。

- **R1 — 已接受响应的 Driver 唤醒（中-高）。** runtime/runtime.py 的 _accept_responses() 提交完整批次、发布 Observation 并交付 Runtime/User Event 后，respond()/resume() 才唤醒已有 Drive。若外部 Mapper/Sink 抛出控制异常或其他应传播的异常，已接受的 Continuation 可能失去必要唤醒。将已有 Drive 所需的唤醒纳入响应提交边界，不依赖后续日志成功；检查两类 Event 单独及同时启用、并行挂起、批量响应、重入及异常传播。保留停驻状态 respond 不启动执行、resume 驱动/等待、拒绝批次不产生提交的既有语义。不吞掉控制异常或新增后台 Driver。
- **R2 — UserEventSpec 载荷错误隔离（中-低）。** _user_event_recording.py 的 spec 提取已隔离普通异常，但 kind/payload 校验与 freeze 仅捕获 ContractError/RecursionError；检查用户可提供的畸形对象、访问器或容器行为引起的普通异常是否逸出并影响业务。复现后在恰当的外部数据边界隔离非法 Spec/载荷，报告并丢弃当前消息、继续正常执行。不要扩大捕获范围掩盖真实 Core 缺陷、native cancellation 或其他 BaseException；不放宽现有 JsonValue 契约或增加重复遍历。
- **R3 — Stream 路径一致性（待验证风险）。** executor/unit.py 的 _reduce() 在有 chunk mapper 时使用 _consume_mapped()，无 Mapper 时使用原有迭代路径。对照 Off/未绑定/已绑定 Mapper 的 sync/async iterator、异常分类、Reducer 失败、Timeout、Retry、close/aclose 和 native cancellation，检查是否有额外 iter/aiter 行为或异常传播差异。仅修复实际语义偏差；保留普通 Mapper/Sink 异常隔离、真正记录器缺陷传播及未启用快路径，不强制合并代码路径。

## 5. 验证与交付

- 增加统一 Sink 四种开关组合、无 Sink、三种 Runtime Level、关闭 Runtime 不读取 Level、共享 Sink、独立序号、内置 Logger 过滤和结构化记录测试；验证某类事件禁用时不发生对应采集/回调。迁移旧 API 消费者。
- 验证 UserEvents 配置和静态可发现性、编译期错误、六阶段映射、Map+Stream、None/非法载荷、同步重入及数据释放。补充 R1–R3 复现/对照测试，保留原有合法使用及全部有效回归。
- 按 AGENTS.md 与实际变更范围执行 Core 全量、isolated/workspace、lint/format/build 等验证，报告未执行项。复用 Phase 4.3 Benchmark，在同环境对照 d0d0098 与本轮候选的 Off/仅 Runtime/仅 User/两者开启；关注普通链、大 Map、无 Chunk Mapper 和逐 Chunk Stream 的耗时、数量与驻存，不要求额外性能优化或任意阈值。原始测量保存至 benchmarks/phase4.3-user-event/review-fixes/，不覆盖历史结果。
- 新增 docs/reports/REPORT-PHASE4.3.1.md，说明 API 迁移、复现与修复、实际验证结果及局限。提交并 push core 分支交审查。Coding Agent 不修改 AGENTS.md、DESIGN、DECISIONS、ROADMAP、requirements 或 reviews，不自行验收、不启动后续阶段。
