# Phase 3.3 需求与验收 — 函数式 Tool Policy

> 状态：已验收（2026-12-14），见 [最终验收](../reviews/PHASE3.3-ACCEPTANCE.md)。历史跨包集成与 Example 要求按 AD-013 保留为历史证据，不再作为现行交付要求。

## 1. 目标与基线

基于 agent-rebuild `b4d8c9b`（已验收 Phase 3.1/3.2，简化 Core 合并后已复验），实现负责人确认的函数式权限模块，遵循 [DESIGN.md](../DESIGN.md) §6.2–6.4、§6.8、AD-007 及根/包 AGENTS.md。保留旧版有效权限能力，只删除声明式规则及过度防御性处理。先核对最新分支，不覆盖其他工作。

## 2. 公开接口

新增 `tools/policy.py`，公开以下类型和入口（类型定义与完整说明见 DESIGN §6.8）：

```python
ToolAction = Literal["allow", "ask", "deny"]

class ToolDecision(Model):
    action: ToolAction
    reason: str | None = None

class ToolOperation(Model):
    action: str
    resource: str | None = None
    attributes: dict[str, JsonValue] = Field(default_factory=dict)

@dataclass
class PolicyContext:
    tool: LLMToolDefinition
    args: dict[str, Any]
    operations: list[ToolOperation]
    context: Mapping[str, Any]

PolicyResult = ToolDecision | None
ToolPolicy = Callable[[PolicyContext], PolicyResult | Awaitable[PolicyResult]]
OperationResolver = Callable[
    [dict[str, Any], Mapping[str, Any]],
    list[ToolOperation] | Awaitable[list[ToolOperation]],
]

async def evaluate_tool_policy(
    tool: Tool,
    call: LLMToolCall,
    *,
    context: Mapping[str, Any] | None = None,
    default_policy: ToolPolicy | None = None,
) -> ToolDecision: ...
```

- Tool Protocol 增加 policies: list[ToolPolicy]、operation_resolver: OperationResolver | None、parse_arguments(call) -> dict[str, Any]；FunctionTool 构造增加 policies: Iterable[ToolPolicy] = () 与 operation_resolver=None。每个工具拥有独立的列表，函数实例共享。可动态增删/替换绑定。保留原有直接 @tool 写法，之后可通过属性设置；不增加参数化装饰器。
- parse_arguments 提取现有 JSON Object/Pydantic 校验、类型转换、默认值及实际 kwargs 获取逻辑，原生异常直接传播；ainvoke 复用它并保持原参数错误结果、同步/异步执行和输出转换语义。不增加 PreparedToolCall、缓存、重复 schema 校验或动态默认值一致性机制。
- ToolSet 不改实现；现有自定义 Tool 示例/测试按扩展协议实现新属性与解析方法，不添加运行时兼容探测或强制继承。使用正常类型引用方式避免 base/policy 循环导入，不引入额外抽象。

## 3. 权限求值

1. policies 为空且 default_policy 为 None：直接 Allow，不解析参数、不调用 Resolver。
2. 否则调用 parse_arguments 一次；context 为 None 使用空字典，否则复用调用方 Mapping。可选 Resolver 接收有效 args/context，返回整个 list[ToolOperation]，无 Resolver 则空列表。同步直调、异步 await；不逐 Operation 调用 Policy。
3. 构建一次 PolicyContext，依序调用所有绑定 Policy，共用上述原生输入，不额外复制或转换。同步直调，异步 await。None 未匹配；合并明确决定，优先级 deny > ask > allow。最高优先级的非空 reason 按绑定顺序用 "; " 拼接，无 reason 为 None。
4. 全部未匹配（含空列表）时执行调用方提供的 Default Policy 一次；它必须返回 ToolDecision，返回 None 抛 ValueError。无默认函数则回退 Allow。Default Policy 不参加已匹配决定的竞争。
5. 参数解析、Resolver、Policy、Default Policy 异常及取消直接传播；不得吞异常、错误时放行或在 evaluator 内执行工具。可信函数返回契约不重复验证；仅明确处理默认函数返回 None 的不合法回退。ainvoke 不隐式执行 Policy。
6. 随后判断读取当前绑定，不为在途修改建立锁、快照或版本机制。Policy/Resolver 只读使用本次输入。授权判断和实际执行可以分别解析，不处理动态默认值；实际资源一致性及审批后的重新授权由调用方保证。

## 4. 最小使用示例

```python
def resolve_operation(args, context):
    return [ToolOperation(action="note.write", resource=args["title"])]

def note_policy(ctx):
    if any(op.action == "note.write" for op in ctx.operations):
        return ToolDecision(action="ask", reason="Note modification")
    return None

def default_policy(ctx):
    return ToolDecision(action="ask")

write_tool = FunctionTool(
    write_note,
    policies=[note_policy],
    operation_resolver=resolve_operation,
)
tools = ToolSet([write_tool])
selected = tools.get(call.name)
if selected is not None:
    decision = await evaluate_tool_policy(
        selected, call, context={"role": "editor"}, default_policy=default_policy
    )
    if decision.action == "allow":
        result = await selected.ainvoke(call)
```

## 5. 范围与数据边界

仅新增 policy.py、调整 tools/base.py、function.py、__init__.py 与必要测试、Example。工具绑定不是执行时隐式权限检查；调用方负责未知工具、权限异常、allow/ask/deny 分支及实际执行。不实现声明式规则、Facts Builder、OperationSchema、权限解释/管理、审批/Suspension 框架、并发调度、Codec 或序列化 Python 函数。ToolDecision/Operation 具备 Pydantic 原生往返能力，PolicyContext/args 为临时原生数据，运行时 Tool/Policy/Resolver/ToolSet 重新绑定。保持现有 Models、Provider、ToolSet、Core、依赖与 lockfile 不变。

## 6. 验收证据

| 验收项 | 最小证据 |
| --- | --- |
| 参数解析与既有执行 | 默认值、类型转换、嵌套 Model/Enum 原生值；非法 JSON、非 Object、参数错误不执行，parse_arguments 抛错、ainvoke 返回原有错误结果；保留 Phase 3.1 所有仍有效行为 |
| 工具绑定 | 独立列表、共享函数、动态修改/移除/替换；无强制继承；保留 @tool 与 ToolSet |
| 权限输入 | 同步/异步 Resolver，0/1/多 Operations，args/context 原生引用及完整列表，Resolver 一次、每个 Policy 一次；无 JSON 投影 |
| 多 Policy 与默认 | allow/ask/deny 任意组合、None、同级 reason 顺序、全部规则执行；空列表/全 None 回退同步及异步 Default；无 Default 回退 Allow；默认不参与匹配优先级、返回 None 抛错 |
| 快速路径及异常 | 无任何权限配置跳过解析/Resolver；仅默认函数也能获得正确输入；解析/Resolver/Policy/Default 异常及取消传播，不执行工具；直接 ainvoke 不隐式评估 Policy |
| 数据往返 | ToolDecision/ToolOperation 及必要业务组合 Pydantic JSON 往返，恢复具体类型；不要求临时上下文、函数可序列化 |
| 真实集成与 Example | 当前 ToolSet + 实际 FunctionTool/Policy + 真实 Core Workflow/Invocation/Operator/Condition；沿用已有 Provider + MockTransport 集成或扩展，验证模型发出调用后独立权限判断，allow 才执行，ask/deny 由上层示意处理（不要求实现审批系统）；结果可交给后续节点或回传模型。至少验证默认回退及动态绑定在真实组合中的效果 |

测试不为未来 Phase 4 引入编排框架。允许复用/扩展既有 Tools 集成和示例；保留原阶段测试，不以删除旧有效行为换取通过。

## 7. 验证与交付

遵守 AGENTS.md，使用 uv：

```bash
uv sync --all-packages
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --package autoagent-agent
```

运行受影响 Example。报告实际测试、代码规模、既有 Markdown 格式问题、限制及未验证事项；不假设旧 717 项测试结果等于本次结果。不做真实远端请求。新增 `docs/reports/REPORT-PHASE3.3-POLICY.md`，提交并 push agent-rebuild 后停止，等待审查/验收。不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews 或 AGENTS.md；不推进 Phase 4。
