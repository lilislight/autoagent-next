# User Event 逐事件持久化开关

2026-12-30 · [已验收](../reviews/USER-EVENT-PERSISTENCE-ACCEPTANCE.md)，实现 `cf0d79b`。开发分支 `core-dev`，需求基线 `9eff46a`。见 [DESIGN §12.3](../DESIGN.md#123-user-event) 与 [DEC-043](../DECISIONS.md#dec-043--user-event-逐事件持久化声明)。

## 目标与用法

流式 LLM 响应可能产生大量增量事件。UI 需要实时展示每一段，历史查询通常只需完整消息。由了解业务含义的 Mapper 决定每条事件是否允许进入 UserEvent 历史。

```python
UserEvents(
    chunk=lambda ctx: UserEventSpec("message.delta", ctx.value, persist=False),
    call_output=lambda ctx: UserEventSpec("message.completed", ctx.value),
)
```

## 公开契约

- 在 `UserEventSpec(type, data, persist=True)` 和 `UserEvent(invocation_id, sequence, timestamp, type, data, persist=True)` 尾部增加 `persist: bool = True`。保留原有位置参数、关键字调用、冻结语义和原生 data（含 None）。
- Mapper 返回 None 仍表示不产生事件。返回合法 Spec 时，Core 将 persist 原样传给最终事件，正常分配序号并同步调用 Handler。所有六个阶段均可使用，不能按 chunk、事件类型或节点隐式过滤。
- 在既有 Spec 校验路径检查布尔类型。非 bool 不做真值转换，按现有非法 Spec 机制隔离并报告，不交付、不消耗序号，不改变 Workflow 执行结果。延续现有 Mapper、Handler 异常边界。
- Core 只传递声明，不判断 Storage 是否启用，不编码、缓存或写入事件。无 Handler 的路径、RuntimeEvent、UserEventContext、Checkpoint 格式与恢复序号规则保持原样。

## 消费方约定（后续 Host 实现）

| Mapper 结果 | 实时交付 | Host 的 UserEvent 历史 |
| --- | --- | --- |
| None | 无 | 无 |
| persist=False | 正常 | 跳过历史编码、入队和写入 |
| persist=True 或省略 | 正常 | 允许按 Host 配置保存，不保证已落库 |

MemoryStorage 与数据库采用相同规则。历史保留原始 sequence，允许间隔，不补位、不重排。此开关只约束该条 UserEvent 的历史副本，不控制实时传输编码、第三方 Handler、RuntimeEvent、Result、Context、Session 或 Checkpoint 中的相同业务内容。

## 验收

1. 旧构造方法默认 True。显式 True、False 和 data=None 均正确透传。更新受字段扩展影响的精确字段断言，保留对其余字段的约束。
2. 真实流式节点连续产生两个临时增量和一个默认完整事件。Handler 按序收到三条，标记为 False、False、True。用测试消费者按标记筛选后只剩原序号的完整事件。无需引入 Host 依赖。
3. 验证 chunk 可以保存、非 chunk 可以跳过，同类型事件可逐条变化。覆盖 Mapper 返回 None、非法标记、Handler 异常及未安装 Handler。验证临时事件同样计入恢复前后的序号。
4. 按根 AGENTS.md 验证 Core 并记录实际结果。本次只实现 Core 公开字段、校验、透传和测试。Host、Agent、数据库与事件管线不在本次实现范围内。
