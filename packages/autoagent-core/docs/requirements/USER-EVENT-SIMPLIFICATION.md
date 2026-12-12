# Core Maintenance — User Event Simplification

## 1. 背景与范围

负责人在 Host Storage 设计中确认：User Event 面向产品 UI 与业务消费者，不是 Runtime Trace。业务事件的类型和内容由开发者决定；Core 不应强制把执行来源信息附加到每条业务事件。需要来源信息时，由 Mapper 从现有 Context 按需选取并放入业务数据。

本次基于 `3d3dcffc88be571a520f7c4ceed18a9bc721c50d`，在 `core-simplification` 分支进行定向公开契约调整，不新设功能 Phase。遵守根 AGENTS.md；保留已验收执行语义。完成实现和 Review 后由负责人验收，之后另行合并 main。不得直接向 Host 或 Agent 开发分支合并 Core。

本需求仅替代 Phase 4.3/4.3.1 等历史文档中最终 UserEvent 字段与 UserEventSpec 字段的相关契约，其余有效语义保持不变。

## 2. 公开契约

```python
@dataclass(frozen=True, slots=True)
class UserEventSpec:
    type: str
    data: Any

@dataclass(frozen=True, slots=True)
class UserEvent:
    invocation_id: str
    sequence: int
    timestamp: int
    type: str
    data: Any
```

- `type` 替代 `kind`，由 Mapper 自定义，保留现有非空字符串校验和字符串规范化行为；不引入枚举、命名约定或业务类别限制。
- `data` 替代 `payload`，由 Mapper 自定义。None、任意原生 Python 业务对象及语义只读共享引用仍合法；仅显式序列化时要求 Codec 支持。
- Core 自动添加 invocation_id、独立 User Event sequence 和 timestamp（Unix epoch 微秒），保留既有语义。
- 最终 UserEvent 不再包含 phase、node_id、scope、unit_index、attempt、segment_index、handler、handler_name、suspension_id、continuation_name；不新增 source/details/metadata 等替代容器或可选自动附加选项。
- 不要求 data 为 Mapping；不注入任何保留字段，不包装或深拷贝开发者 data。
- 此次直接替换公开字段，不保留 kind/payload 别名或双构造协议。RuntimeEvent 的 event_type、payload、data、timing 和所有行为不变。

## 3. 保留 Mapper 输入和执行语义

UserEventContext 的全部现有字段及含义保持不变，包括 value、phase、invocation_id、node_id、scope、unit_index、attempt、segment_index、handler、handler_name、suspension_id、continuation_name、request。UserEventMapper 类型、UserEvents 六个触发位置（chunk、call_output、node_output、suspended、responded、error）、编译校验、触发次数和时机不变。

```python
def message(ctx: UserEventContext) -> UserEventSpec:
    return UserEventSpec(type="message", data=ctx.value)

def parallel_message(ctx: UserEventContext) -> UserEventSpec:
    return UserEventSpec(
        type="agent_output",
        data={"unit_index": ctx.unit_index, "scope": ctx.scope, "content": ctx.value},
    )

def approval(ctx: UserEventContext) -> UserEventSpec:
    return UserEventSpec(
        type="approval_required",
        data={"suspension_id": ctx.suspension_id, "request": ctx.request},
    )
```

保留现有同步 EventSink、独立开关、同步即时交付、Mapper 返回 None 跳过、普通 Mapper/Spec/Sink 异常隔离及报告。Sequence 在合法事件生成时推进（含交付失败），未生成事件不推进。保留重入 respond 的现有行为与实际顺序，不建立事件队列或额外因果保证。内部仍需真实执行身份构建 Context；不能因为最终事件删除字段而删除恢复或调度所需的身份信息。

## 4. 实现影响与序列化

重点检查但不限于：
- `src/autoagent/core/user_events.py`：公开 dataclass、显式 JSON 编解码。
- `src/autoagent/core/_user_event_recording.py`：读取新 Spec 字段、构造精简 Event；失败诊断仍可使用内部 Context。
- `src/autoagent/core/events.py`：LoggingEventSink 的 User Event 格式与字段访问，保留 structured user_event 对象；Runtime Event 路径不变。
- 全仓调用者、公开导出、当前示例和测试；区分 UserEvent 与 RuntimeEvent/ErrorInfo/其他对象的同名字段，禁止机械全局替换。

继续使用 Core Codec 与现有 user-event envelope，不引入新 Codec、持久化框架或存储引用。UserEvent.to_json/from_json 对新字段无损往返，保留 None、原生类型、自定义已注册类型及现有受支持的 Core 业务值（例如开发者主动将 Context 的 LoopIteration/scope 或 ErrorInfo 放入 data）；不因移除自动来源字段而丧失相应的编码能力。调整针对旧字段的结构校验；不要求向后迁移旧 UserEvent JSON，不得将旧格式误读为新格式。无需为本次局部变更升级其他 Codec envelope、Checkpoint 格式或改变 Checkpoint 逻辑字段与独立 sequence 高水位；若发现必须改变其他格式或契约，报告后另行确认。

## 5. 回归与验收

1. 公开 Spec/Event 字段、关键字构造、不可变结构、任意原生 data、None、无附加来源信息，独立序号与时间。
2. Mapper 自主选择 type/data，显式传递来源信息；分别验证 Loop、Map、Retry、Continuation、Stream、Suspend/Respond 和 Error 的原有 Context 身份、值、触发次数与顺序。原来在 Event 上检查身份的有效测试迁移至 Context 断言或 Mapper 主动映射的 data；不得简单删除对应覆盖。
3. 保留无 Sink/关闭开关、Mapper None、无效 Spec/type、Mapper/Sink 异常及合法重入 respond 回归；需要事件驱动响应的测试由 Mapper 主动提供 suspension_id 等字段。
4. JSON round trip、非法输入、原生与注册类型、显式来源结构、缺少 Codec 的失败行为；LoggingEventSink 不访问已删除字段。
5. Checkpoint/Load 恢复前后 User Event 独立 Sequence、Mapper Context 的真实执行身份及更换 Sink/开关的行为保持；RuntimeEvent、执行结果、FailurePolicy、调度和恢复逻辑无回归。

重点覆盖 `tests/test_user_events.py`、`tests/test_serialization.py`、`tests/test_checkpoint.py`、LoggingEventSink 测试及其他实际引用。按 AGENTS.md 使用 uv 执行定向测试、Core 全量/Workspace/隔离测试及相关 lint、format；验证 Package 构建。如发现性能敏感路径变化，进行与变更相称的对照测试。已有历史 Benchmark 和报告保留；如需新测量，使用新目录与可复现基线，不改写历史证据。

在 `docs/reports/REPORT-USER-EVENT-SIMPLIFICATION.md` 记录实际提交、变更、旧/新契约影响、回归证据、测试命令与结果、未执行项和限制。不由 Coding Agent 修改 DESIGN、DECISIONS、ROADMAP、需求或历史审查。不得自行标记验收或合并分支。

## 6. 非目标

不改 Runtime Event，不改六种触发点、Context 契约、Runtime/调度/控制、同步 EventSink、Checkpoint 恢复语义。不实现 Host Storage、Content Store、Artifact、UI、主动 emit、订阅、异步交付或历史迁移框架。
