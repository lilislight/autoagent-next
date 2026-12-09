# Phase 3 实现评审 — 工具与权限策略（`tools`）

- 日期：2026-12-09
- 评审范围：`agent` 分支 `e5d97e5`（设计）与 `da37d0e`（实现），对应 `packages/autoagent-agent/src/autoagent/agent/{models,providers,tools}/`、`examples/`、`tests/` 及 `docs/reports/REPORT-PHASE3-TOOLS.md`。
- 初轮结论（历史）：设计与主路径实现通过，建议清理以下小问题（R1–R4）后进入最终验收。
- **合并复审结论：架构方向通过，存在阻塞验收的权限/参数契约缺陷；待修复并复审。执行以 §4–6 的合并修复清单为准，原 §2–3 保留为历史评审，不作为冲突时的实施指令。**

## 1. 验证复核（第一位 Review Agent 的记录）

本地复跑结果均通过，与实现报告一致：

- `packages/autoagent-agent/tests`：`129 passed`（包隔离模式同样 `129 passed`）
- 全工作区测试：`458 passed`（`autoagent-agent` 129 + `autoagent-core` 329）
- `ruff check` 与 `ruff format --check`（Agent 源码/测试/示例 40 文件）：全过
- 6 个 `examples/*.py`（`-W error`）：全部退出码 `0`
- 边界检查：零新增第三方依赖，未修改 `packages/autoagent-core/`

整体架构克制：`ToolOutput` 与 `LLMToolResult` 冗余字段清理彻底，`ToolSet` 保持纯集合，`Policy` 实例绑定与 `PreparedToolCall` 单次准备复用清晰，与 `autoagent-core` 完全解耦。

## 2. 初轮评审发现与修改建议（历史，见 §4 合并结论）

| 编号 | 级别 | 位置 | 问题描述 | 建议处理 |
| --- | --- | --- | --- | --- |
| R1 | 建议修复 | `src/autoagent/agent/tools/policy.py:444-452` | `ToolPolicy._evaluate_with_details` 残留 `except TimeoutError:` 返回 `deny`，但当前使用标准库 `re.Pattern.search`，永远不会抛出 `TimeoutError`，属于从 V2 `regex` 库迁入的死代码，易造成“已有正则超时保护”的误解。 | 删除死代码分支；不可信正则的 ReDoS 防护继续保留在文档/报告的风险说明中。 |
| R2 | 建议修复 | `src/autoagent/agent/tools/policy.py:99-105` | `_same_json` 使用 `json.dumps` 字符串比对，导致 `1` 与 `1.0`（以及 `-0.0` 与 `0.0`）在 `equals` / `not_equals` / `in` / `not_in` / `contains` 中判定为不等，而同文件 `lt`/`lte`/`gt`/`gte` 按数值比较（`1 <= 1.0` 为 `True`），同一引擎内 JSON 数值语义不一致。 | 改为按 JSON 值递归比较：严格区分 `bool` 与 `int`/`float`，`int`/`float` 之间按数值相等比较（`1 == 1.0`），并补对应单测。 |
| R3 | 轻度 | `src/autoagent/agent/tools/tool.py:289-313` | `_build_input_model` 处理 `_` 前缀或 `BaseModel` 保留名参数时，若用户通过 `Annotated[T, Field(alias="custom")]` 指定了别名，因 `parameter.default` 非 `FieldInfo`，会走 `else` 分支附加 `Field(alias=parameter.name)` 覆盖掉 `Annotated` 中的自定义 `alias`。 | 检查 `Annotated` 元数据中是否已含带 `alias` 的 `FieldInfo`，已有则不覆盖，并补单测。 |
| R4 | 轻度 | `src/autoagent/agent/tools/tool.py:595-611` | `prepare_tool_call` 对自定义非 `FunctionTool` 的 `tool_obj.prepare(call)` 返回值只校验了 `_tool` 身份，未校验 `prepared.tool_name == tool_name` 与 `prepared.call == call`。 | 补齐一致性校验，避免自定义 `prepare` 返回错位调用。 |
| R5 | 备注（不强制修改） | `src/autoagent/agent/tools/tool.py:218-231` | `_resolve_param_type_hints` 在 `NameError` 时沿 `frame.f_back` 向上扫调用栈收集 `f_locals` 以兼容 `from __future__ import annotations` 下的局部类。当前仅作 fallback 可接受，后续留意避免意外拾取外层无关同名变量即可。 | 保持现状，无需改动。 |

## 3. 初轮回归要求（历史，由 §6 取代）

修复 R1–R4 并补充对应单元测试后，复跑 `uv run pytest`、`uv run ruff check .`、`uv run ruff format --check`（Agent 代码/测试/示例）及全部 `examples/*.py` 即可进入 Phase 3 最终验收。

## 4. 合并复审（2026-12-09）

- 最新分支核对：`ccebcb6b2cb4da767d8790d6bb36d02daf79a9ea` 相对于实现 `da37d0e2af671d010dbdfcca656ed3f6addbb955` 仅新增本评审文件，所有 Tools 源码、测试、examples 与实现报告未变化。因此先前发现的代码问题仍存在。
- 依据：[PHASE3.md](../requirements/PHASE3.md) §3.2、§5、§6.3、§7–9，[DESIGN.md](../DESIGN.md) §6，以及 V2 固定提交 `63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f`。
- 本轮复审通过 GitHub 对照源码及既有测试，并核对 V2 的比较与正则保护实现。未重新独立运行仓库测试或 examples；§1 的实跑结果属于第一位 Review Agent，报告中的测试数字属于实现者。以下是基于代码路径的审查发现，不将尚未新增/运行的反例测试写成已通过。
- 保留已实现的 ToolOutput 迁移、纯 ToolSet、原生依赖绑定、单次准备与三个组合函数、可选 Operation、动态 Policy、声明式/函数式策略的总体架构。无需重做设计；只修复真实行为问题。

### 4.1 原 R1–R5 的复核与统一处理

| 编号 | 合并结论 | 最终要求 |
| --- | --- | --- |
| R1 | 需修复；原“删除 TimeoutError 分支”建议被取代 | 恢复 V2 有实际作用的 regex/glob 匹配时间保护或等价机制，见 §5.1。不能只删除异常分支而保留不受控匹配。 |
| R2 | 已确认行为，非本轮缺陷修复；原修改建议暂缓 | V2 的 `_same` 同样使用 JSON dump 字符串相等，区分 1 与 1.0、-0.0 与 0.0。调整为数学数值相等会改变已有 allow/ask/deny 规则行为，尤其否定比较。按 AGENTS.md 保留既有语义；如确需修改，另提交例子、影响与取舍，先获负责人批准。可补测试记录现状，不擅自改比较语义。 |
| R3 | 确认；需修复 | `_build_input_model` 为下划线/保留名参数生成内部名时不得覆盖 Annotated 中的有效 alias；与 R9 一起处理参数映射，覆盖 schema、校验、真实 kwargs 与权限事实的对应。 |
| R4 | 确认；并入 R8 | 对自定义准备结果与原调用、工具名称和实际实例的一致性进行最小契约校验。不要只检查实例引用，见 §5.4。 |
| R5 | 保留非阻塞备注 | 局部前向注解解析的调用栈 fallback 暂不要求修改；不因为精简而移除已支持的合法用法。 |

### 4.2 新增发现及统一优先级

| 编号 | 优先级 | 位置（相对 agent/tools） | 问题 |
| --- | --- | --- | --- |
| R6 | 高，阻塞验收 | tool.py:473–488 | 权限事实使用 Pydantic 输出序列化值，可能与实际 handler 参数不一致 |
| R7 | 高，阻塞验收 | tool.py:473–480 | alias 与额外 kwargs 冲突时可静默覆盖已校验参数 |
| R8 | 高，阻塞验收 | tool.py:588–627、714–725 | 独立 Tool 的准备/执行配对及默认参数校验不完整（含原 R4） |
| R9 | 中，需修复 | tool.py:280–324 | 内部字段名冲突、Annotated alias 覆盖（原 R3）、带注解的 **kwargs 被忽略 |
| R1 | 中，需修复 | policy.py:211–246、444–452 | regex/glob 实际超时保护退化 |

本轮交付需关闭 R1、R3/R4（分别合并于 R9/R8）、R6–R9；R2 暂缓语义变更，R5 不强制修改。

## 5. 具体修复要求与回归用例

### 5.1 R1 — 恢复真正的 pattern 匹配保护

新版使用标准库 `re.Pattern.search(actual)`，没有实际超时；`test_regex_flags_and_timeout_never_allows` 通过 Mock 注入 TimeoutError，仅证明异常分支，不证明真实保护。即便规则由可信用户配置，待匹配的 args 仍可能来自不可信 LLM，且同步匹配会阻塞 event loop。

V2 [tool_policy.py#L112-L185](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/tool_policy.py#L112-L185) 使用 `regex` 编译，并以 `search(actual, timeout=.025)` 执行 regex/glob。推荐恢复其可控匹配时间与 timeout 后 deny 的行为；可选等价实现必须证明有效，不需要沿用所有 V2 任意尺寸限制。不以零新增依赖作为牺牲安全的理由；若引入 regex，按 uv 修改包依赖及锁文件，说明目的，不新增 YAML 等无关依赖。不使用默认线程切换来掩盖正则阻塞。

新增真正执行的病理匹配回归（在有外部测试截止保护的环境下验证，无需等待不受控的长时间匹配）；覆盖正常匹配、flags、glob 语义、timeout 不 allow。不能仅以 Mock TimeoutError 作为验收证据。

### 5.2 R6 — 权限事实必须对应实际有效参数

`FunctionTool.prepare` 从 validated 提取真实 kwargs，然后使用 `validated.model_dump(mode="json", by_alias=True)` 生成权限事实。自定义 field/model serializer、serialization_alias、exclude 等可能改变或隐藏执行值。现有 `test_parameter_annotations_aliases_validators_and_kwargs`（test_tools_function_and_outputs.py:48–53、193–209）甚至断言 facts 中 token 为 "***"，handler 得到 "real-secret"；实现报告 §6.2.3 已披露此差异，但披露不能代替修复。

最小反例（示意）：

```python
class Transfer(BaseModel):
    amount: int

    @field_serializer("amount")
    def serialize_amount(self, value: int) -> int:
        return 1

def transfer(request: Transfer):
    return request.amount
```

当 request.amount 为 1000，规则禁止 args.request.amount 大于 100 时，不能因 serializer 返回 1 而允许实际 1000 的调用。Operation Resolver 同样必须使用正确事实。

要求：
- 从同一次准备得到的真实有效参数构造权限所需的 JSON facts；普通输出/展示 serializer 不得悄悄改写安全相关值或隐去有效参数。保持对 Pydantic 输入别名、默认值、validator、嵌套对象的明确字段对应，区分 input/serialization alias。具体投影实现由 Coding Agent 选择，文档/报告说明字段路径约定。
- 不通过重新校验、再次执行 validator/default factory、禁止自定义 serializer 或禁用合法 Pydantic 类型来解决。对于确实无法忠实表示为权限事实的值，应明确失败或提出契约缺口，不以丢失字段/伪造值继续授权；不要将这种限制无理由扩大到不需要权限事实的可信直接执行路径。不要引入通用自定义 Mapper。
- 函数式 Policy 和 resolver 接收独立事实，不得修改实际 handler 参数。敏感事实仅用于可信权限判断，不新增向 LLM/日志输出整份 facts 的行为。
- 回归至少覆盖改变金额的 field serializer、脱敏 serializer、serialization alias/字段排除，以及正常 validator/default factory 只执行一次。验证实际 deny/ask 不进入 handler；allow 的事实与真实参数一致。替换原有将差异视为正确的测试断言，保留合法 serializer 支持与其他回归。

### 5.3 R7 — 不允许额外 kwargs 覆盖已校验参数

```python
def transfer(amount: Annotated[int, Field(alias="value")], **kwargs):
    return amount
# Model arguments: {"value": 1, "amount": 1000}
```

当前 Pydantic 可将 value=1 绑定到 amount，把原始 amount=1000 放入 model_extra；随后 kwargs.update(model_extra) 覆盖已校验具名参数。Policy 对 args.value 评估 1，执行收到 1000；同样可能绕过类型约束。

正确处理输入别名与 Python 具名参数之间的冲突：不得静默覆盖已校验值，不得把同一个键同时解释成两个参数。歧义输入按参数错误处理或采用有明确依据且不改变有效参数的绑定规则。保留 alias 与 **kwargs 的合法组合，不为修复而关闭它们。回归验证冲突不执行、正常 extras 仍透传、类型错误在执行前返回，及实际授权值一致。

### 5.4 R8 — 独立 Tool 准备与执行契约（含原 R4）

目前 `prepare_tool_call` 通过 getattr 使用可选 prepare，而 `execute_tool_call` 若找不到 ainvoke_prepared 就回退原始 call。若独立实现提供了准备转换但未提供相应执行消费，授权针对准备后的值，而执行可能使用原值或再次转换。当前远程风格测试只覆盖同时实现二者的正常场景。报告 §2.2 不能证明部分实现时仍正确。

另外，未实现自定义 prepare 的 Tool 默认路径仅解析 JSON object，不校验其 definition.parameters 声明的 schema。例如缺必填参数仍可进入 policy 并触发 handler；这不满足正式需求中 invalid 在 policy/handler 前结束的契约。V2 [toolset.py#L189-L263](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/toolset.py#L189-L263) 对外部工具进行 JSON Schema 校验，可作为参考，不照搬 ToolSet 权限职责。

要求：
- 保持 Tool 最小公开契约和独立工具来源；自定义准备能力与对应的 prepared 执行路径须有明确契约。禁止对已执行自定义准备的调用静默丢弃其准备结果再 ainvoke 原始 call。选择最小实现（例如可选成对能力）；不增加管理器、继承树或强制所有远程工具使用 FunctionTool。若实际需要另一种等价组合，说明其不重做/改变有效参数的依据。
- 自定义准备返回结果的原 call 身份、tool_name、实际工具绑定必须对应本次调用；错误结果也需对应原 call_id。正常的有效参数转换放在准备结果而不是替换原始调用身份。不要新增与必要正确性无关的防御性检查。
- 普通远程/独立 Tool 默认授权路径需依据其已声明的参数 schema 校验不可信参数，或通过可证明的等价准备机制在权限判断前拒绝无效参数。允许简单原样转发工具；仅解析 JSON 对象不能宣称已完成 schema 校验。可参考 V2 使用 JSON Schema validator、禁止未经授权的远程 schema 取回，避免重复解析/校验。新依赖仅在实际需要时通过 uv 引入。远端服务内部未知的参数/资源行为不是本阶段可保证的内容。
- 回归覆盖：仅 prepare 无 prepared 执行的实现不得丢失准备结果；配对自定义工具单次准备并执行转换后的值；返回错误工具/错误 call_id 的准备结果不能进入授权执行；无自定义 prepare 的独立 Tool 缺字段/错类型不进入 Policy/handler，合法参数正常执行。更新远程风格 example，展示真正的公开契约。
- PreparedToolCall 是同一次连续调用的临时数据，不是审批凭证或可持久化授权。保留调用者负责 allow/ask/deny 路由的设计，直接 ainvoke 仍是可信底层入口；不额外建设批准令牌、版本系统或跨恢复机制。未要求对恶意 Python 扩展提供沙箱。对正常使用下 facts/执行参数不一致进行验证即可。

### 5.5 R9 — 修复字段映射与注解支持（含原 R3）

- 内部字段名 `autoagent_arg_{index}` 与合法用户参数同名时可能覆盖字段。例如 `def f(_value: int, autoagent_arg_0: str)`。内部命名应避开所有实际参数/已分配内部名，确保 schema 和 handler 参数分别对应，不禁止用户使用此类名称。
- 对 `def f(_value: Annotated[int, Field(alias="custom")])` 和 BaseModel 保留名参数，当前追加 `Field(alias=parameter.name)` 可能覆盖 Annotated 内的 alias。保留用户有效输入别名，覆盖 schema、prepare、policy、handler。
- 带类型注解的 `**values: int` 当前直接跳过注解。既然已经支持 **kwargs，就应按其有效类型约束校验额外值并生成相符的 schema/facts；无注解继续按 Any。不要以移除已交付的 kwargs 支持作为修复方案。对不可表达签名仍按正式需求说明限制，不无端扩展支持所有 Python 签名的范围。
- 增加独立回归并与 R7 的冲突用例共同验证。

## 6. 本轮交付、验收与范围约束（取代 §3）

1. 在当前 `agent` 分支基于上述合并清单做一次针对性修复；保留现有总体设计和公开使用方式，确需改变已批准契约先报告。不要重构 ToolSet 或增设 Executor/Context/PolicyManager，不提前实现审批、MCP、Core 编排。
2. 保留既有有效回归。每个需修复问题增加可重复的行为测试；R6–R8 必须通过真实准备→权限→执行路径验证，而非仅断言某个内部字段或模拟一个成功结果。R2 保持 V2 语义，R5 不强制改。可以在修复触及的路径顺便删除确实冗余的拷贝/遍历，但不要求代码量指标或大范围精简，不破坏事实隔离和定义所有权。
3. 更新受影响的 examples（特别是 authorized_call、operation_policy），全部六个示例重新执行。使用真实公开接口，不用手写假授权替代。必要时先用小示例说明接口问题，再落代码。
4. 按 PHASE3.md §9 与 AGENTS.md 执行 `uv sync --all-packages`、Agent 包测试及隔离测试、workspace pytest、ruff check/format、Agent build；全部 examples 运行。已有无关文档格式问题单独记录，不改只读历史文档。没有新增性能目标，不要求无关 benchmark。
5. 更新 `docs/reports/REPORT-PHASE3-TOOLS.md`（或补充具明确链接的修复报告）：逐项 R1、R3/R4、R6–R9 的根因、修改、回归命令/结果、API 影响、依赖变动、未解决风险；说明 R2/R5 保持现状。Coding Agent 不修改 DESIGN、DECISIONS、ROADMAP、requirements 或 reviews，不将实现通过写成负责人验收。推送修复提交后交 Review Agent 复审。

**结论：目前不通过最终验收。** R6、R7、R8 是权限和真实执行一致性的阻塞缺陷；其余需要修复项为已支持语义与 V2 有效安全能力的针对性回归。修复后再根据实际代码、测试与 examples 作最终验收判断，不扩大 Phase 3 范围。
