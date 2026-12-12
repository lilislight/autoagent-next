# Core External Interface Simplification — 外部数据交互边界简化

## 1. 范围与状态

负责人于 2026-12-13 确认设计，待实现。基线 main `e85a0dce73f586b83d3f0740a790d8297c6baae4`，开发分支 `core-external-interface`。遵守根 AGENTS.md。本需求及 DESIGN §12.2–12.4、DEC-038 优先于已验收历史需求中 Codec、EventSink、LoggingEventSink、JSON Checkpoint 相关条款；其他执行、控制、事件及恢复语义不变。不要重新实现旧 Recovery 原型或修改历史验收证据。

## 2. 数据职责

- Core 负责生产公开原生数据、将其自身私有运行结构转换成公开结构，以及 Checkpoint 校验和 Runtime 重建。外部负责全部序列化、反序列化、类型注册、存储、传输、分发及缓冲。Core 不依赖 Host。
- 删除 codec.py、Codec、默认实例、内部记录注册、相关编解码 API 和公开导出；不保留兼容代理，不迁移旧 JSON。删除 Event.to_json/from_json；不新增 to_record/from_record、Record 层、Codec Protocol 或 encode/decode 回调。Core 不需要新的序列化依赖。
- Input、Output、Context Value、Map 业务值、Suspension Request/Output/Response、Event data 等业务对象保持原生引用，不递归检查、转换、编码、深拷贝或强制可序列化。公开 Core 数据类型可以直接交付，不要求全部 JSON-compatible。禁止将 Core 私有运行对象、私有哨兵或内部索引解释责任交给外部。只转换框架拥有的结构，不扫描业务对象以猜测类型。
- 保留 ErrorInfo 等合法公开结构。针对缺失值、Map 空槽和复合 Key 使用无歧义公开表示，能区分缺失和显式 None；不使用可能与任意业务字典冲突的裸标记。具体布局由实现方决定；错误应归入 Checkpoint 结构/恢复错误而非序列化失败，可将 SerializationError 替换为 CheckpointError，检查实际消费者，不留死代码。

## 3. Checkpoint

```python
checkpoint = invocation.checkpoint()  # dict[str, Any]
invocation.unload()
invocation.load(checkpoint, runtime_event_handler=on_runtime)
restored = Invocation.from_checkpoint(
    workflow, checkpoint, user_event_handler=on_user
)
```

- checkpoint() 不接受 codec 或任何编码回调，直接返回原生公开结构化 dict；load/from_checkpoint 接收对应结构，不调用编解码。保留公开 Workflow/IR 参数及管理语义。Checkpoint 有独立结构版本，不是外部 wire format 或 Workflow Version；结构字段可读，不暴露内部 Occurrence、Unit、WaitingSegment、_NodeState、EventProgress、_NodeTiming 等私有实现。无需新增一套大量 DTO 或通用反射框架。
- 仅在 created/paused/suspended 完整稳定边界；不自动 Pause/Unload/drive，不支持运行中或终态 Checkpoint，不新增管理 Event。保留唯一 drive、owner、管理准入及原子失败；在恢复前完成必要结构/身份/引用一致性校验，恢复失败不发布部分状态。保留 Workflow ID + Version、Invocation/Suspension ID 及原执行进度；无新指纹、迁移或版本推断机制。
- 保留现有完整可恢复逻辑状态及派生索引重建，尤其 Map 已完成/未完成、固定 mapped input、Loop Scope/失败事实、Ready/Runnable（含合法冗余提示）、Retry 剩余时间和次序、Segment/Continuation、已接受未消费响应、输出/错误、独立事件序号及 timing。时间语义沿用 Phase 4.4，不重跑已结算业务代码。
- 不保证 Checkpoint 物理隔离或长期不可变；不为隔离额外复制框架容器或业务值。必要结构转换与正确重建仍由 Core 完成，外部遵循语义只读。外部需要稳定持久化时，在恢复执行/修改引用前同步完成序列化；延迟编码、共享/复用 Checkpoint 及隔离由外部负责。Core 不缓存额外 Checkpoint、Event 历史或物理资源。Unload 继续释放 Core 的全部运行状态。

## 4. Event Handler

```python
RuntimeEventHandler = Callable[[RuntimeEvent], None]
UserEventHandler = Callable[[UserEvent], None]

invocation = Invocation(
    workflow,
    input=data,
    runtime_event_handler=handle_runtime_event,
    user_event_handler=handle_user_event,
    runtime_event_level="full",
)
```

- 两个 Handler 独立可选，默认 None；runtime_event_level 默认 "standard"，仅 basic/standard/full，未绑定 Runtime Handler 不生效。无对应 Handler 不创建对应 Recorder、不生成 Event、不调用 User Mapper、不推进该序号；保留必要恢复身份和序号高水位。不默认开启。共享 Callable 合法，支持普通函数、绑定方法、Callable 对象等符合同步协议的形式。
- 构造、load、from_checkpoint 接口统一支持三参数；恢复可重新绑定，Checkpoint 不保存 Handler、Logger 或外部资源。关闭后再启用延续此前序号、按既有规则恢复有效 Timing；不补发历史。不改变 runtime_level 的 basic/standard/full 事件覆盖与 data 语义。
- 删除 EventSink、LoggingEventSink、event_sink 参数、runtime_event_enabled/user_event_enabled、append_* Sink 协议及仅服务于旧 Sink 的配置逻辑；不维护旧接口。保留内部 Recorder，使用两个同步 Callable 即时交付。保留既有合法重入、触发、顺序、异常隔离与报告；普通 Handler 异常不转为业务失败或 Retry，返回值不用于控制。不得因重构新增禁用合法重入、事件队列、ACK、重试、EventBus、动态订阅或后台任务。
- 当前公开 UserEventHandler 是 UserEventContext.handler 的 Literal["entry", "continuation"]，与新 Callable 名称冲突。将原 Literal 明确改名为 UserEventHandlerKind（不改变 handler 字段或取值），新 UserEventHandler 用于交付 Callable；更新公开导出和所有使用者。不将 Mapper 与外部 Handler 混为一谈。

## 5. 原生 Event 与 Logger

- RuntimeEvent 与 UserEvent 直接交付原生公开对象；不需要任何 to_record/from_record 或编解码方法。RuntimeEvent 在生成时处理 payload/timing 中 Core 私有结构；公开类型可保留。RuntimeEvent 的 has_data 公开语义必须继续区分缺失和显式 None，外部不应依赖 _NO_DATA 私有哨兵；可采用显式存在标记等轻量表达，不改变 Full/非 Full 的事实或额外引入业务转换。UserEvent 保留 invocation_id、sequence、timestamp、type、data；Mapper Context、Spec、六阶段触发保持不变。
- Core 不递归处理 data；开发者主动放入 data 的对象同样属于业务值。Event 生成时完成必要框架结构转换，保留既有事件事实及所有权契约；需要历史一致性的外部 Handler 同步编码或自行隔离后再缓冲。
- 删除 LoggingEventSink，提供可直接绑定的同步 log_runtime_event(event)、log_user_event(event) 函数并公开导出。标准 logging 保留原有结构化 extra（runtime_event/user_event 原生对象）、消息字段及 has_data 处理、Logger/严重级别可配置能力（可用 keyword-only 参数和 partial），不引入新的 Sink/Handler 类、工厂或配置对象。默认 INFO、保留既有默认 Logger；不默认绑定或强制编码。

## 6. 范围控制与验收

- 修改 Core 源码、公共导出、受影响的测试/示例/benchmark 调用与必要文档报告；不编辑其他包生产代码，不为兼容旧 API 保留双轨。搜索 workspace 实际消费者并报告迁移需求/阻塞。不要改 Scheduler/Executor/Compiler 算法、业务类型限制、生命周期、异常归属或既有恢复功能范围；如必要修正明确说明，不借机扩展。
- 删除过时 Codec 专属测试，保留并迁移所有仍有效的行为覆盖。直接原生 Checkpoint roundtrip（不编码）覆盖 created/paused/suspended、同对象 load、新对象 from_checkpoint、Map/Loop/Retry/Continuation、跨停驻时间、已接受响应、合法冗余 Runnable、失败及 Event 配置/序号/Timing。任意不可序列化对象原生传递，含 None、共享引用和循环业务值；不要求外部编码成功。外部序列化的跨进程测试可用测试专属简单编码或公开类型适配，不在生产 Core 新建 Codec；核对原生数据无私有框架类型与内部哨兵。验证非法结构/版本/身份、失败不发布状态、管理准入与卸载释放。
- Event 四种 Handler 组合及三级 Level；独立序号/采集/Mapper/Off、同步交付、合法重入与异常隔离、默认 logger functions 及结构化日志；公开 payload 语义、缺失 data vs None、UserEvent 自定义 data 引用。不得把旧 Codec 支持的业务类型变为执行或 checkpoint 限制。
- 执行 AGENTS.md 的 Core 定向、workspace、isolated（无 Pydantic 与必要的既有可选类型测试）、ruff check/format、build 及 diff check；与基线同环境对比 Off/Basic/Standard/Full/User、Chain/Map/Stream/Loop 等代表性负载，核对业务结果及 Event 数量，测量原生 checkpoint/load/unload 并区分历史 JSON 编码成本；不覆盖旧 benchmark 证据。记录实际命令、结果、基线及限制。
- 实现报告写入 docs/reports/REPORT-CORE-EXTERNAL-INTERFACE.md。Coding Agent 不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews 或 AGENTS.md；发现契约问题报告。提交开发分支，等待 Review 及负责人验收；不自行合并 main。

## 7. 非目标

Host Codec 的实现、Storage、数据库、Buffer、EventBus、多 Worker、Session，以及运行中 Checkpoint/State Operation/Commit Point/Replay/Fork/自动恢复均不属于本轮。Core 仅提供原生数据及交付时机。
