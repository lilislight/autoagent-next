# Phase 3 需求与验收标准 — 工具与权限策略（tools）

> 状态：2026-12-09 负责人确认设计，待实现。
>
> 基准：[DESIGN.md](../DESIGN.md) §4.3、§4.6、§5、§6；[DECISIONS.md](../DECISIONS.md) AD-005–007；[设计评审](../reviews/PHASE3-DESIGN-REVIEW.md)。实现基线 autoagent-next agent @ 4e71f16e1751e3a82240b1ccf63da7795c1e97bd。
>
> 先读根及包 AGENTS.md。需求定义行为、边界、验收，而不是强制全部内部类名与方法签名。示例中的候选签名用于说明使用意图，必须由实现给出实际可运行版本，不得把伪代码当作已完成 API。

## 1. 目标和开发顺序

构建独立于未完工 Core 的 Tool 基础设施：本地工具只是 Python 能力的适配，其他工具来源可独立实现同一契约；集合只管理工具；权限策略与执行分离。以 V2 已验证的能力为参考，不继承其复杂的宿主、审批与上下文体系。

建议 3.1 输出模型迁移 → 3.2 本地工具 → 3.3 集合 → 3.4 权限规则 → 3.5 绑定、Operation 与组合。可以在一个交付中完成。先写一个最小端到端可执行 example，贯通函数注册、有效参数准备、权限判断、执行、结果交给现有 Provider 的流程，再扩展细节。若接口无法自然组合，先用实际示例说明问题，不靠新增管理器/抽象掩盖。

## 2. 3.1 — 输出契约迁移（已授权的 Phase 1/2 增量）

- 删除 models.ToolOutput、其导出与不再需要的独立 tool.py。删除 LLMToolResult.structured_content、metadata；保留 type、call_id、name、content、is_error（默认 False）、id、native。content 是统一内容序列；所有新产生的结果显式设置 content。无须新增输出包装、artifact、业务 metadata 或隐式兼容字段。
- Chat Completions / Responses Adapter 只从 content 生成 tool 消息；删除结构化 fallback。保留现有支持的文本/媒体编码行为、call_id 与顺序；没有原生 error 标志的协议不发送额外字段。is_error 不要求改变 OpenAI wire 格式，但框架错误必须有可见文本。
- 普通输出的转换见 §3；不修改其他 LLM/Embedding 数据契约，不删除其他模型的 native/provider_metadata，不扩展 Provider 支持范围。更新现有 fixtures、imports、测试中已明确被取代的输出契约，其余 Phase 1/2 行为回归必须保留。历史需求/报告不修改，不增加迁移兼容层或静默忽略旧字段。

## 3. 3.2 — Tool 与 FunctionTool

### 3.1 公共能力

统一 Tool 契约（Protocol 为建议），提供 definition: LLMToolDefinition 与异步 ainvoke(call) -> LLMToolResult，实例可持有一个 Policy 引用以及可选 Operation 能力。对授权路径还需能复用一次准备结果（§6），具体接口在原型中明确。不要再引入 ToolDefinition / ExecutableTool 的并列公共抽象，不要求所有实现继承 FunctionTool。未来 MCPTool 可以使用已有远程 schema 与自己的参数解析及执行方式，不能被迫模拟 Python 函数。

### 3.2 定义和参数

- 普通函数、绑定方法在被作为工具使用时自动推导定义，不要求显式 from_callable。@tool 可无参或带名称、描述、strict、默认 policy、可选 operation resolver/schema 等配置，保留原函数行为与签名；显式 FunctionTool(fn, policy=...) 可用于实例级绑定覆盖，不提供要求手工定义 schema+handler 的另一套本地工具 API。
- 从函数签名、类型注解、默认值、docstring 和 Pydantic Field/Annotated 获得输入模型及 JSON Schema，构建时生成并复用。同一参数模型用于执行校验。具名参数中缺注解按 Any，容器不强制具体元素注解，支持嵌套 Pydantic、默认值、正常类型转换（如字符串 "10" 转 int）；用户可自行使用 StrictInt 等。普通具名参数不接受多余字段。对于不能可靠映射的签名明确说明实际限制，不引入任意的递归注解黑名单。不可因当前没有示例而禁用合理合法用法。
- 默认值及转换后值进入实际参数事实；以 Python 参数名称、JSON 对应字段的明确语义为准，不能丢掉权限相关值。对 custom validator/serializer、alias 等至少用回归说明事实与真实参数对应，不依赖二次反序列化得到同样值。
- JSON 必须为可用参数对象，校验不通过不得执行 handler。避免 V2 多次 JSON 解码/验证。strict 声明用于 Provider Schema，并非本地强制严格模式。

### 3.3 执行

同步 handler 直接在当前线程调用；异步结果 await。不新增线程池、executor、to_thread、调度器、自动重试、timeout、stream。用户可自行在 async handler 内采用线程。使用 Python 类/闭包绑定资源，无 ToolContext、隐式 ContextVar 或注入容器。

### 3.4 输出和错误

| 返回值 | LLMToolResult.content |
| --- | --- |
| str | 单 TextContent，原始文本 |
| dict / list / tuple / int / float / bool / None / Pydantic Model 等 JSON 可转换普通数据 | 单 TextContent，JSON 文本（None 为 null） |
| 单个 LLMContent | 直接使用该块 |
| LLMContent 序列 | 保留顺序与块类型 |
| 不可转换对象 | 执行错误文本 |

明确空序列与混合普通值/内容块的规则（普通 JSON 数据优先保持语义，不把普通列表误识别成内容块；不悄悄丢失媒体）；不强制返回注解、不校验 handler 返回注解、不重复序列化验证。已定义的媒体块不在 Tool 层上传/下载或转换成不相关文本，具体协议不支持时由 Provider 明确报告。

正常结果绑定原 call_id、工具 name 与 is_error=False。仅两类面向模型的调用错误：
1. 参数错误：非法 JSON、缺参数、类型/约束不符，统一可读错误信息（例如 Invalid tool arguments + 字段问题），不执行 handler。
2. 执行错误：handler 抛出的普通异常及输出转换失败，统一可读错误信息（例如 Tool execution failed + 异常类型/适当说明）。

两者生成相同 LLMToolResult 类型、is_error=True、TextContent 错误正文。无需 ToolBusinessError/ToolOutputError 等错误树或要求开发者返回 error object。不得将取消（CancelledError）、进程控制信号捕获成模型结果；外部调度超时仍由调用者管理。不得把政策评估故障、框架缺陷、构造期配置错误伪装成 handler 错误。避免泄露原始敏感参数、完整堆栈和凭证；错误信息可诊断但不要求任意异常消息自动完全脱敏。未知工具名称由集合查找/上层路由处理，不新增复杂错误体系。

## 4. 3.3 — 纯 ToolSet

内部是 dict[str, Tool]，key=definition.name（唯一、注册期间不可变）。支持构造传入普通函数、绑定方法及自定义 Tool；自动转换前两者，后者保留身份。支持 add/remove/显式 replace、按名称查找、遍历、长度、definitions。重复名称注册报错；不同集合可同名；替换/删除后定义集合及时反映。无需单独 ID、ToolGroup、继承链、执行代理 ainvoke、权限绑定映射、资源生命周期、版本管理、并发控制。具体 Python 集合 API 由实现确定。注册名稳定不意味着所有未来 LLM 请求自动固定绑定；发布与执行之间的工具身份确认由未来编排负责。

## 5. 3.4 — 权限规则

### 5.1 最小组成

- ToolDecision(action: Literal["allow","ask","deny"], reason: str | None)。无 ApprovalRequest 等字段。
- Condition：仅匹配 Facts，支持 V2 FieldCondition、AllCondition、AnyCondition、NotCondition、ItemCondition 的表达能力，不了解 Tool。
- ToolPolicyRule(id 可选, when, decision, reason 可选)。
- ToolPolicy(default="allow", rules=())：evaluate(facts) 和 explain(facts)，可直接 callable；Python/dict/JSON 配置可来回表达规则。YAML 不要求新增依赖，可由调用方安全转换；若保留 V2 YAML 便捷方法须说明依赖与安全边界。
- combine_decisions(decisions)：deny > ask > allow；收集有用原因。规则匹配全体，顺序不影响 action，default 仅无匹配时使用；无规则且 default=deny 则 deny，而不是无条件 allow。多个 Operation 分别求值再合并。

### 5.2 规则表达能力

复用 V2 行为语义及有价值测试：
- 字段路径支持点号、数组索引、JSON 引号键；不执行代码。
- equals/not_equals、in/not_in、exists、prefix/suffix/contains、glob/regex、lt/lte/gt/gte；all/any/not 组合；any_item/all_items 数组谓词及相对路径。
- 缺失字段与 null 区别；缺失不因负向比较自动命中；JSON 比较不将 bool/数字/字符串随意混同。glob 区分 * 和 ** 的目录边界；regex 支持实际有意义的 flags，评估超时或错误不可悄悄回退 allow。
- explain 复用求值路径，报告匹配规则、默认值是否使用、最终结果；不额外访问凭证/服务或输出整份私有 facts。不得引入表达式 eval、未经验证的外部 YAML 对象构造。
- 不照搬 V2 固定根字段、Context 字段白名单或任意尺寸限制。必要的 untrusted config/regex 安全限制应有具体风险与测试依据；不为简单实现削减既有表达能力。规则无效应在合适边界报错。

### 5.3 函数式与动态绑定

一个 Tool 实例至多一个 Policy，允许多个实例共享。无 Policy 为 allow（仍需参数校验）。声明式 ToolPolicy 或普通 Callable[[facts], ToolDecision | Awaitable[ToolDecision]] 均可作为绑定，直接调用同步结果/await 异步结果；不增加 FunctionPolicy 类或额外注册机制。函数式策略异常/非法决定不得导致 allow，不转换成参数或 handler 错误。声明式配置作为不可变配置使用，规则更新创建新对象；运行中替换/解除 tool.policy 即可，后续求值读取当前引用，单次求值使用明确的引用。装饰器默认值可被实例配置覆盖（包括显式无 Policy）。同一 Tool 实例被多方共享意味着绑定变动共同可见，独立绑定使用独立实例。已经开始的 handler 不因修改权限而隐式取消。跨线程同步/多进程广播/持久化不在本阶段。

## 6. 3.5 — 权限事实、可选 Operation 与执行组合

### 6.1 Facts

Policy 引擎消费普通 JSON 兼容 dict。工具权限组合入口提供以下推荐根字段，不要求任意 Policy 都包含它们：
- tool：实际绑定的 LLMToolDefinition 信息（至少 name、description、parameters 等已有定义）；
- args：参数校验、默认值和转换后的有效调用事实，不是未解析字符串；
- context：可信外部调用者提供的权限事实（如 role、environment），与模型 args 独立，不注入 handler；
- operation：具体工具声明的当前实际操作事实，可缺失。

Policy 规则不从模型参数取代可信 tool/context/operation，既不直接访问服务对象，也不假设 Session、Host 或 Core。构造事实的代码与 Tool 的内部依赖保持自然边界。

### 6.2 Tool 自定义 Operation

保留 V2 ToolOperation(action: str, resource: str | None=None, attributes: dict[str, JsonValue])；工具自行定义 action、resource、attributes，框架不预设文件/命令/风险枚举。可选 resolver 依据有效参数及具体工具自身资源解析零或多个操作，不执行受保护的业务动作。支持通过普通函数/闭包/绑定方法提供 resolver。可选 operation_schema 是权限编辑器可用的 JSON Schema 描述，不属于发给 LLM 的参数 schema。没有 resolver 的工具（特别是一般 MCP）是正常情况；无需强制增加 Operation 或空操作对象。schema/resolver 具体参数和可选行为在实现报告明确。

有多个 Operation 时，逐项构造 facts 并评估（每次只含该操作），deny > ask > allow 合并；没有 Operation 时也评估一次 tool/args/context。Operation 提供者不能仅相信模型宣称的 action/resource；实际访问应与描述一致。动态发现资源与路径竞争等需要具体工具/运行环境解决，不宣称本模块是安全沙箱。Phase 3 只用模拟工具验证该语义，不实现实际 FileService。

### 6.3 参数准备与执行：本阶段关键验收

V2 的 Tool._prepare 返回实际 Python 参数 arguments 和 JSON record；ToolSet._prepare 解析 Operation，再以同一 prepared.arguments 调用 _aexecute（同一次执行复用）。新版保留这一机制，去掉 ToolSet 的执行/权限职责和 ToolContext。

实际 API 必须能组合以下流程，不只分别演示互不相干的方法：

```text
LLMToolCall
  -> 查找实际 Tool
  -> prepare: 一次校验/默认值/转换，生成执行参数及 JSON 权限事实
      -> invalid: 参数错误 LLMToolResult，停止
  -> 独立权限入口: evaluate_tool_policy（名称示意）
      -> deny: 不执行；外部生成拒绝反馈
      -> ask: 不执行；返回决定供外部处理
      -> allow: 执行同一准备结果 -> LLMToolResult
```

- 独立权限入口复用工具自身的有效参数准备方式，不在策略引擎重写 Pydantic 校验。FunctionTool 的直接 ainvoke 与授权组合路径共用内部准备/执行/输出实现。
- 不要求每个 Tool 实现 check_permission；不将权限执行移入 ToolSet。直接 ainvoke 是可信调用方的底层执行能力，不默认自动权限判断；示例处理不可信 LLM 调用时必须使用权限组合路径。
- **必须提供明确可用的组合接口**，能够把同一次准备的参数传到实际执行，不能仅实现 evaluate_tool_policy(tool, raw_call) 再调用会重新校验 raw_call 的 ainvoke 并声称一致。接口可采用一个最小显式准备值、局部数据结构、参数传递或等价实现；不要求命名 PreparedToolCall，不提前规定大型公开中间对象。不按 call_id 在 Tool 实例上维护隐式缓存；同一个 Tool 的并发调用不得互相覆盖。
- 参数错误在 resolver/Policy/handler 之前结束，resolver 与 Policy 失败不允许执行；同步与异步策略都可用。权限判断所见的有效参数与 handler 实际接收值一致，包含有副作用的 validator/default factory 场景；只读事实或独立 JSON 记录避免策略随意改变实际参数。
- allow 仅针对本次已准备调用及当时的策略；直接演示同一连续调用的复用。ask 与 deny 不运行 handler；审批处理不属于本阶段。若示例模拟外部批准/恢复，须重新确认有效参数、工具身份、当前权限及相关资源事实，不能凭陈旧 allow 直接执行。无需实现正式审批、签名、版本管理、持久化、Core 恢复或通用 TOCTOU 方案；这些是后续编排的明确未决事项。
- 若现有 Tool 公共签名无法自然支持某种来源的准备，使用自定义非 FunctionTool 的离线示例验证最小扩展；在报告中说明选择、使用方式和替代方案。不得为了适配本地函数而禁止将来 MCP 或独立实现，也不得擅自增加强制接口或改变已批准语义。

## 7. 可执行 examples（强制交付，不是仅写文档代码块）

在包 examples/ 下提供可直接通过 uv run python 执行的英文示例代码（可按主题合并为少量文件）。仅使用最终实际公开接口，不使用私有方法、真实 LLM/API Key、网络、文件/命令工具或宿主依赖。每个示例应打印有意义的结果或含断言，报告提供精确执行命令及实际输出摘要。下方示意名称不强制。

| 示例 | 必须展示的实际调用关系 |
| --- | --- |
| basic_tools | 普通函数隐式转换、@tool 修改描述/名称、类实例绑定资源；同步与异步工具、默认值/Pydantic 嵌套参数；直接执行与正常函数调用不互相影响 |
| outputs_and_errors | 字符串、普通 dict/list、None、LLMContent 与文本+图片块；非法参数未进入 handler、普通执行异常转 is_error=True 的可读文本；成功返回类似错误的文字仍不是错误 |
| toolset | 注册普通函数与独立 Tool 实现，获取 definitions 并由 name 查找，运行期间增删和显式替换；同名重复注册失败；无 ToolSet 执行权限职责 |
| policies | 共享声明式 Policy，基于 tool/args/context 的 allow/ask/deny；explain、default、冲突合并；直接绑定同步及异步函数策略；单实例替换和解除，不影响其他共享者 |
| operation_policy | 模拟资源工具自行提供 resolver/schema（可用绑定方法）；有效参数解析出目标，多 Operation 独立评估；无 Operation 的自定义远程风格 Tool 仍能判断；Operation Schema 不进入 LLM definition |
| authorized_call | 用真实公开 API 串联 ToolSet → 参数准备 → Policy → allow 执行同一参数 / ask、deny 不执行 / invalid 反馈；用计数型 validator/default factory 证明一次准备与实际参数一致；动态切换 Policy 后下一次判断生效；使用已有 Provider 的离线编码证明结果能进入后续 LLM 请求 |

例如业务使用意图（非固定签名）：

```python
def add(a: int, b: int = 1) -> int:
    return a + b

tools = ToolSet([add])
selected = tools["add"]
selected.policy = shared_policy
# Use the implemented public preparation/evaluation/execution API here.
# Demonstrate all three decisions without invoking the handler on ask/deny.
```

不要用手写假执行代替实际 API；fake remote tool 可以无网络，但必须实现真实 Tool 契约并经过同一权限组合入口。不要为了 examples 引入通用 Agent loop、审批系统或测试专用生产 API。

## 8. 精确 V2 参考（固定提交，优先读实际实现）

V2 仓库 lilislight/AutoAgent，refactor 基线 **63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f**。下列链接固定到提交；有疑问先阅读对应方法及测试，不机械移植 V2 的宿主耦合。当前批准的 DESIGN/PHASE3 优先；发现冲突或实际无法实现时报告给 Plan/Review Agent，未经负责人批准不得自行改变语义。

| 问题 | 源码参考 / 应借鉴的部分 |
| --- | --- |
| 函数签名、Pydantic Schema | [definition.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/definition.py) ToolDefinition.from_callable；[decorator.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/decorator.py) @tool；只参考推导/元数据，不照搬严格类型限制与返回类型验证 |
| 参数准备与 handler | [execution.py#L95-L210](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/execution.py#L95-L210) Tool.__init__、_prepare、_result；同文件 _execute/_aexecute；参考 arguments/record、错误定位，不复制双重解析、ToolOutput、线程切换 |
| 权限准备及调用组合 | [toolset.py#L189-L283](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/toolset.py#L189-L283) _prepare、_callback；[toolset.py#L398-L456](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/toolset.py#L398-L456) invoke/ainvoke；参考一次准备结果复用，不复制 _BoundTool、审批、ContextVar 或 ToolSet 执行边界 |
| 条件表达式、规则及解释 | [tool_policy.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/tool_policy.py) _path_tokens、_read、FieldCondition、ItemCondition、All/Any/NotCondition；[L252-L406](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/tool_policy.py#L252-L406) ToolPolicyRule、ToolPolicy._evaluate_operation、explain、__call__；保留表达语义，去掉固定 Context/根限制 |
| 权限结果与 Operation | [permissions.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/permissions.py) ToolDecision（不含审批）；[operations.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/tools/operations.py) ToolOperation、combine_decisions；不需要 ToolOperationPolicy 适配类 |
| 具体工具如何声明操作 | [files/operations.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/operations.py) FILE_OPERATION_SCHEMA；[files/tools.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/tools.py) file_tools 内 resolve 与绑定；[files/service.py#L123-L169](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/files/service.py#L123-L169) _target/_operation/operations/evaluate，多目标、路径解析；不迁移具体文件服务及 _binding 协议 |
| 独立远程工具 | [mcp/tools.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/autoagent/agent/mcp/tools.py) MCPTool：直接消费远程定义与结果，避免假设所有 Tool 来自函数；不实现 MCP Client |
| 条件回归 | [tests/test_agent_tool_policy.py](https://github.com/lilislight/AutoAgent/blob/63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f/tests/test_agent_tool_policy.py) 全匹配、默认值、独立 Operation、缺失/null、类型、glob/regex、数组和可信事实；按新 API 改写有价值的测试 |

## 9. 验收与报告

| 验收项 | 最小要求 |
| --- | --- |
| Models/Providers | 新模型序列化与回放、旧字段移除；Chat/Responses 的成功/错误 JSON 文本、媒体支持范围及 call_id 正确；其余已有测试保持 |
| Tool | 直接函数/装饰器/绑定方法、默认值与 Pydantic 转换、嵌套模型、参数错误不进入 handler；sync 同线程、async await、取消传播；无隐式依赖注入 |
| 返回与异常 | 普通和多模态返回、空列表/None/不能转换对象、handler 异常、错误文本与 is_error；不要求返回注解 |
| ToolSet | 唯一名称、注册稳定、隐式转换、显式替换/删除、definitions 更新、独立 Tool 兼容；无执行职责 |
| Policy | V2 重要条件语义、JSON 往返、默认值、优先级、explain、函数式 sync/async，异常不得 allow |
| 绑定 | 共享与独立实例、装饰器默认覆盖、动态替换/解除、后续判断使用新引用 |
| Operation | 可选、多目标独立评估、schema 与 LLM schema 分离、有效参数与可信事实、无 operation 正常求值 |
| 组合正确性 | 一次准备结果实际复用（计数 validator/default factory）；invalid/ask/deny 不执行；并发调用无隐式准备状态串扰；策略或 resolver 失败不执行；真实公开 API 可组合 |
| Examples | §7 全部主题实际运行，命令可复现，非网络 mock/fixture；至少一个端到端权限+执行+Provider 编码示例 |
| 范围/依赖 | 不依赖未完成 Core；不加入宿主、审批、重试等范围外模块；遵循 uv 与包边界 |

按根 AGENTS.md 执行主要阶段验证：

```bash
uv sync --all-packages
uv run pytest packages/autoagent-agent/tests
uv run --isolated --package autoagent-agent --with pytest --with pytest-asyncio pytest packages/autoagent-agent/tests
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build --package autoagent-agent
```

另运行全部新增 examples（报告真实命令、退出状态与输出摘要）；已有无关格式问题单列，不做无关清理。单元测试不调用真实服务。本阶段不要求无关性能 benchmark；如发现关键路径成本问题，可提供针对性、可复现测量。

在 docs/reports/REPORT-PHASE3-TOOLS.md 记录实际 API/目录、参数准备与权限执行组合方式、示例运行命令、各项测试结果、V2 参考与取舍、尚未解决的审批/资源安全边界、任何偏离或待确认事项。源码及 examples 英文，报告中文。Coding Agent 只修改代码、测试、examples、必要依赖和报告；不改 DESIGN/DECISIONS/ROADMAP/requirements/reviews。实现与测试通过不等于负责人验收。

## 10. 明确排除

ToolContext/Provider、ToolHooks、ToolGroup、PolicyManager/OperationManager、ToolOutput、自定义 Input/OutputMapper、ApprovalMode/审批请求管理/挂起恢复、MCP/Skills 实现、实际文件/命令工具、Host/Session/Workspace/持久化、Core Operator/Agent Workflow、工具流式、线程池、并发调度、自动重试、超时管理。不得用本阶段需求提前构建上述功能。
