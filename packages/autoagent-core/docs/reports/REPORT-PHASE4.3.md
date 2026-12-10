# Phase 4.3 实现报告 — User Event

## 交付行为

Node 通过 `user_events` 按阶段绑定同步 `UserEventMapper`。编译时校验阶段和同步签名，在 WorkflowIR 中保存只读配置，同一 Mapper 可以用于多个 Node 或多个阶段。Invocation 通过 `user_event_sink` 接入同步 Sink。User Event 和 Runtime Event 各自分配序号，支持单独使用和同时使用。

| 阶段 | 触发点与数据 |
| --- | --- |
| `chunk` | Stream Chunk 通过契约校验后交付当前 Chunk，随后交给 Reducer。已交付的进度在后续失败或 Retry 时有效。 |
| `call_output` | Attempt 的最后一段产生有效输出且被当前 Unit 接受。Stream 使用 Reducer 最终输出，Map 使用单个 Unit 输出，空 Map 跳过此阶段。 |
| `node_output` | Node 的最终输出、Aggregation 和 OutputBinding 成功提交后交付，先于出边 Condition。 |
| `suspended` | 挂起登记后提供 request、intermediate output 和真实 Call 身份。Sink 可以同步提交响应。 |
| `responded` | 整批响应通过校验并提交后，按批次接受顺序逐项映射。身份指向产生挂起的 Call，另带目标 Continuation 名称。 |
| `error` | Node 自身最终执行失败后提供安全的 ErrorInfo。Retry 中间失败、依赖传播、Condition 和 Scheduler 错误沿用现有执行结果。 |

列表可以直接作为 Sink。

```python
from autoagent.core import (
    Invocation,
    Node,
    Operator,
    UserEvent,
    UserEventContext,
    UserEventSpec,
    Workflow,
)


def double(value: int) -> int:
    return 2 * value


def result_message(ctx: UserEventContext) -> UserEventSpec:
    return UserEventSpec("result.ready", {"result": ctx.value})


node = Node(
    "calculate",
    Operator("double", double),
    user_events={"node_output": result_message},
)
messages: list[UserEvent] = []
invocation = Invocation(
    Workflow("example", (node,), ()), input=21, user_event_sink=messages
)
# await invocation.run()
```

Context 共享已校验的只读结果，DTO 可以由 Mapper 调用 `model_dump()` 转为业务消息。Spec 的 `None` payload 合法，Mapper 返回 `None` 时跳过该条消息。Payload 通过现有 JSON 值边界接管，复用已拥有的安全值，隔离 Mapper 后续对容器的修改。Mapper、无效 Spec 与 Sink 的普通异常独立报告。BaseException 与真正的记录器缺陷继续由既有执行及控制边界处理。

挂起与响应的回调读取已提交的数据。批量响应只暂存交付所需的身份，交付时使用已接管的批次响应。同步回调可以重入；如果 Runtime Sink 在挂起通知中立即接受响应，User Event 可以先收到 `responded`，再收到原挂起消息。两条消息保留同一挂起身份，User Event 序号反映实际生成顺序。Map 的不可重试失败先使待响应的挂起失效。

关闭 User Event 时跳过 Mapper 查找、计时、序号、业务 Context、快照和 Event 分配。无 chunk mapper 的 Stream 沿用正常迭代路径，只有启用 chunk mapper 的 Stream 才在每次校验后调用它。仅在有相关 Call 阶段的实际挂起或重试上维护分段身份。交付同步进行，慢交付计入已有执行预算。Sink 决定消息是否保留。

## 验证

- 工作区及 Core 隔离测试通过，均为 572 项，并将 `RuntimeWarning` 提升为错误。新增 38 项覆盖两类 Sink 的组合、来源身份、Map/Stream、Retry/Timeout、Loop、三种 Failure Policy、取消、批量响应及同步重入。
- 数据隔离测试验证 Mapper 只读业务值、payload 接管和容器修改隔离。驻存测试在 Invocation 仍运行时，通过弱引用验证最后一个消费者完成后，已交付过消息的中间 DTO 与 Core 快照均可回收。
- `uv run ruff check .`、变更文件格式检查和 Core sdist/wheel 构建通过。全仓格式检查仍报告三个既有 Markdown 代码示例，位于 `DESIGN.md`、`requirements/PHASE4.2.md` 和 `reviews/PHASE3.1-SEMANTICS-REVIEW.md`。

## Benchmark

测量脚本和原始数据位于 [phase4.3-user-event](../../benchmarks/phase4.3-user-event/)。每种配置预热一次、计时七次，另以 `tracemalloc` 单独测量跨单次 Invocation 的 Python 分配峰值和结束并 GC 后的驻存。测试 Python 3.12.16、Pydantic 2.14.4、Linux x86-64，Runtime Event 使用 Standard 级别，两类 Sink 仅计数。计时含 Invocation 创建、执行、回调和结果校验，编译在计时区间之外。

- 基线提交 `7c5eeeeb`，Core 源码树 `7a42bd04ff4e524abeb1f6c925e85951b3890917`。[baseline.json](../../benchmarks/phase4.3-user-event/baseline.json)
- 最终实现 Core 源码树 `27950cff073b7d177bd6febf4cb582ed40d0ed0b`。[candidate.json](../../benchmarks/phase4.3-user-event/candidate.json)
- 前一版测量的源码树为 `1f384ebbe2946589d97a8fae58f7310cc3d54975`。最终版在每次 Stream 初始化时绑定固定的 Chunk 校验方法。未配置 chunk mapper 的 Stream 在 Off 下从 117.00 ms 降至 115.60 ms。[candidate-before-stream-capture.json](../../benchmarks/phase4.3-user-event/candidate-before-stream-capture.json)

| 工作负载 | 基线 Off / Runtime（ms） | Off（ms） | 仅 User（ms） | 仅 Runtime（ms） | 两者（ms） | Runtime / User 事件数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 2,000 Node 同步链 | 68.79 / 118.90 | 69.61 | 86.07 | 118.87 | 135.94 | 10,002 / 2,000 |
| 2,000 Node 异步链 | 73.44 / 124.30 | 73.46 | 90.19 | 123.50 | 140.57 | 10,002 / 2,000 |
| 50,000 Unit Map，并发上限 16 | 133.98 / 411.09 | 133.75 | 413.45 | 402.61 | 704.82 | 100,005 / 50,001 |
| 100,000 Chunk，仅映射 Node 输出 | 114.53 / 121.01 | 115.60 | 114.89 | 123.89 | 125.10 | 7 / 1 |
| 100,000 Chunk，逐 Chunk 映射 | 114.96 / 120.55 | 115.56 | 625.60 | 123.38 | 635.14 | 7 / 100,002 |
| 16 MiB 中间文本输出 | 0.868 / 0.961 | 0.870 | 0.894 | 0.929 | 0.966 | 12 / 2 |

Off 中位数相对基线变化为 −0.17% 至 +1.20%。100,000 Chunk 的 Stream 只映射 Node 输出时，在仅 User 模式只生成 1 条消息，耗时接近 Off。逐 Chunk 映射的成本随实际交付条数增加，包含 Context、Mapper、Spec 接管、Event 和同步交付。仅 Runtime 的 Stream 中位数比基线增加约 2.4%。

只计数时，逐 Chunk 交付在两类 Sink 同时开启的情况下分配峰值约为 29.75 KiB，结束并 GC 后测得 432 B。50,000 Unit Map 的 Off 与两类 Sink 峰值分别为 1,263,189 B 和 1,266,309 B。16 MiB 中间文本在两类 Sink 开启时比分别测得的 Off 峰值多 2,092 B，复用已拥有的文本。

结果来自单机顺序测量。百分比用于描述本次采样，尤其是亚毫秒工作负载。内存统计覆盖 Python 分配，外部序列化、网络、持久化及保留历史的 Sink 未纳入此测量。
