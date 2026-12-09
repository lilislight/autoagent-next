# Phase 3 第二轮实现评审与精简要求 — Tools

- 评审基线：`agent @ 4d7e0230258ee59deaf6119bdeeeffa8f30a4a8d`（上一轮修复提交）。
- 依据：[DESIGN.md](../DESIGN.md) §4–6、[PHASE3.md](../requirements/PHASE3.md)、[第一轮合并评审](PHASE3-IMPLEMENTATION-REVIEW.md) 及 [实现报告](../reports/REPORT-PHASE3-TOOLS.md)。
- 结论：整体架构通过，暂不验收。R10–R13 需要针对性修复，并对产生这些问题的实现进行精简。本文是本轮 Coding Agent 的实施依据，不改变已经批准的设计契约；历史评审记录保留。

## 1. 上一轮复审结果

| 编号 | 复审结论 |
| --- | --- |
| R1 | 恢复 regex/glob 25ms 匹配超时及真实超时回归，关闭 |
| R2 | 正确保留 V2 数值相等语义，不再修改 |
| R3/R4 | 已修复原 alias 覆盖与自定义准备结果身份校验问题 |
| R5 | 原调用栈 fallback 保留，非阻塞 |
| R6 | 原 serializer/字段排除错配已修复，但新增事实投影带来 R10/R11 |
| R7 | 额外 kwargs 不再静默覆盖已校验具名参数，关闭 |
| R8 | 自定义 prepare/ainvoke_prepared 成对契约及外部 schema 校验的主要问题已修复 |
| R9 | 原内部字段名冲突与 typed kwargs 已处理，但新增 schema 合并问题 R12 |

实现报告记录 Agent 测试 134 项、隔离测试 134 项、全仓 463 项、6 个 examples、lint 与 build 通过；全仓格式检查存在既有文档差异。该轮为源码、差异、现有测试与报告复审，未独立运行完整仓库测试。报告数据不是本次独立验证结果。

新增 regex、jsonschema 有明确实际功能依据，可以保留；不要求为压缩依赖而退化权限保护或外部 schema 校验。

## 2. 本轮问题及修复要求

下列源码位置均相对于 `packages/autoagent-agent/src/autoagent/agent/tools/`，行号对应本轮评审基线。

### R10 — 权限事实投影限制合法参数（重要）

位置：[`_json.py:107–164`](https://github.com/lilislight/autoagent-next/blob/4d7e0230258ee59deaf6119bdeeeffa8f30a4a8d/packages/autoagent-agent/src/autoagent/agent/tools/_json.py#L107-L164)、[`tool.py:601–620`](https://github.com/lilislight/autoagent-next/blob/4d7e0230258ee59deaf6119bdeeeffa8f30a4a8d/packages/autoagent-agent/src/autoagent/agent/tools/tool.py#L601-L620)。

为修复 R6，新增 project_policy_fact 手工遍历真实参数及模型字段。目前以若干类型分支构建 JSON 事实，不能覆盖 Pydantic 原生接受的合法参数，如 dict[int, str]、SecretStr、timedelta、bytes 等。

例如：

```python
def process(data: dict[int, str]):
    return data
```

输入 `{"data":{"1":"hello"}}` 可由 Pydantic 转为 `{1:"hello"}`，但投影拒绝非字符串键。FunctionTool.ainvoke 已经不执行事实投影，标准 prepare → evaluate → execute 调用链却仍无条件投影，即使 policy=None。这使可选权限能力反向限制基础工具执行。

要求：

- 优先重新评估事实投影的时机与必要性，而不是增加更多类型分支。没有实际权限判断需要时，不应因为 JSON 事实无法表示而阻止合法执行。
- 保留一次参数准备与实际参数复用；动态绑定策略时，后续判断使用当前 policy。若准备后增加 policy，必须基于同一份已验证参数产生正确事实，不能因此前无 policy 而跳过新权限。
- 当确实需要事实时，确保实际有效值、字段路径与 resolver/Policy 所见一致；对无法忠实表示的值明确失败或提出具体契约缺口，不得丢弃字段、制造值或回退 allow。并非要求任意 Python 类型都能无损表示为 JSON。
- 不退回会触发任意自定义输出 serializer 的 model_dump 作为权限真实值；保留 R6 对 serializer、字段排除的回归。
- 不禁止合法 Pydantic 类型，不无理由扩大 JSON 事实限制到无权限执行路径。可信权限事实不自动进入 LLM 消息或日志；不为 SecretStr 强制引入向外部暴露明文的新契约。
- 回归：上述代表性类型在无需 policy 的标准调用链与直接执行均正常；需要 policy 时覆盖可忠实表达的类型与不可表达的明确失败；默认值/validator 不重复执行；准备前后动态更换 policy 时不静默漏检。

### R11 — Schema 与权限事实路径错配（高，阻塞验收）

位置：[`_json.py:98–142`](https://github.com/lilislight/autoagent-next/blob/4d7e0230258ee59deaf6119bdeeeffa8f30a4a8d/packages/autoagent-agent/src/autoagent/agent/tools/_json.py#L98-L142)。

input_field_key 只处理字符串 validation_alias，复合 AliasChoices/AliasPath 回退至 alias 或 Python 字段名。RootModel 被作为普通 BaseModel 投影为含 root 字段的对象。

```python
class Transfer(BaseModel):
    amount: int = Field(validation_alias=AliasChoices("value", "amount"))

class Items(RootModel[list[int]]):
    pass
```

Transfer 的 validation schema 可使用 value，事实却使用 amount。针对 args.request.value > 100 配置的 deny 可能因缺失字段不匹配，最终默认 allow。Items 的 schema 是数组，事实却变为 {"root":[...]}，数组路径规则不再命中。

要求：

- 明确 schema 声明、有效参数与权限事实的字段/结构对应关系，以实际 validation schema 和同一次校验结果为依据。对复合别名定义一致、可解释的规范路径，不因模型选择另一合法输入别名而使针对该字段的权限失效。
- 保留 RootModel 的有效根值语义、嵌套模型、合法 alias/validator/serializer。不通过禁止 AliasChoices、AliasPath、RootModel 来解决。
- 允许重新选择内部事实生成方式；优先复用 Pydantic 现有能力，避免自行实现完整别名解析器或类型系统。
- 不能静默回退到不同路径而导致 allow；若确有 schema 无法完整表达的合法形态，应提供最小反例和拟定契约，向负责人请求确认，不自行改变公开语义。
- 回归使用真实 prepare → evaluate → execute，覆盖 AliasChoices 两种输入、AliasPath、嵌套 RootModel、正常 alias 与内部保留名，至少验证实际 deny/ask 不执行、allow 时实际参数一致。不是仅测试投影字典外观。

### R12 — typed kwargs 的 Schema Definition 冲突（中，需修复）

位置：[`tool.py:449–459`](https://github.com/lilislight/autoagent-next/blob/4d7e0230258ee59deaf6119bdeeeffa8f30a4a8d/packages/autoagent-agent/src/autoagent/agent/tools/tool.py#L449-L459)。

当前分别生成 input_model.model_json_schema() 和 extra_adapter.json_schema()，再通过 parameters.setdefault("$defs", {}).update(extra_defs) 合并。两个不同模块同名模型独立生成时可能都使用 #/$defs/Payload，后者覆盖前者。

```python
from module_a import Payload as Request
from module_b import Payload as Extra

def process(request: Request, **kwargs: Extra):
    ...
```

要求：

- 优先使用 Pydantic 原生 typed extras 等能力，让具名参数与额外参数在统一 schema 生成过程中处理。若原生方式适用，删除独立 extra adapter、手动 schema 合并和多余参数处理。
- 不建立通用 schema 合并框架，不因同名模型而拒绝合法签名。
- 保留 R7：额外值不得覆盖已经绑定的具名参数；保持既有 alias、默认值、typed/untyped kwargs 的校验、转换与权限事实一致。
- 回归：两个不同定义的同名 Pydantic Model，具名及额外参数引用各自正确 schema；实际有效/无效输入验证一致，合法 extras 正常执行。

### R13 — 外部 Tool 参数错误可能回显原始值（中，需修复）

位置：[`_json.py:173–187`](https://github.com/lilislight/autoagent-next/blob/4d7e0230258ee59deaf6119bdeeeffa8f30a4a8d/packages/autoagent-agent/src/autoagent/agent/tools/_json.py#L173-L187)。

_format_jsonschema_error 对少数 validator 特殊处理，其他使用 error.message。uniqueItems、additionalProperties、组合 schema 等错误的原始消息可能包含完整实例或其中的敏感值。

要求：

- 采用统一、简洁的错误格式，保留有用字段位置、失败约束及必要说明，不默认拼接原始实例或完整 error.message。
- 不为每个 JSON Schema validator 维护新的异常类型或大量特殊分支；无需承诺任意用户自定义异常信息自动脱敏。
- 回归覆盖含敏感字符串的重复数组或嵌套无效输入、常见缺字段/错类型；返回给 LLM 的错误可诊断，不回显完整原始值，handler/Policy 不执行。

## 3. 实现精简是同等重要的交付目标

上一轮 Tools 源码由 1,435 行增至 1,771 行（+336，约 23.4%；统计包括空行和注释）：

| 文件 | 初次实现 | 修复后 |
| --- | ---: | ---: |
| tool.py | 725 | 901 |
| _json.py | 80 | 234 |
| policy.py | 483 | 489 |
| toolset.py | 86 | 86 |
| __init__.py | 61 | 61 |

新增真实功能需要代码，但现有问题集中在自行维护的 Pydantic 字段/类型投影、手动 schema 合并、重复数据处理。不得继续以增加大量特殊分支来维持当前内部实现。

### 3.1 优先简化机制，而非叠加补丁

先用最小可运行例子评估：

- 参数模型是否能够利用 Pydantic 原生字段、typed extras、schema 及类型能力统一处理，减少内部映射与独立 adapter。
- 权限事实是否必须预先完整转换；能否仅在真实权限评估时从同一次有效参数准备结果获得。
- 如何保留实际值而不触发影响权限的展示 serializer，同时减少手写 Python/Pydantic 类型分支。
- 哪些转换、复制、辅助对象、重复校验及数据存储是现有实现方式引入的，而非业务需要。

确认方案后再实施 R10–R13，不要求保留已有内部函数、类、文件结构或 project_policy_fact 的当前形态。

### 3.2 允许主动删除代码

优先删除或替换：

- 已被第三方库原生能力覆盖的自定义实现。
- 重复 schema 构建、解析、序列化、校验、无意义的中间转换。
- 经确认重复的 Definition/Facts 深拷贝；保留真正需要的所有权与权限事实隔离。
- 无实际职责的包装、辅助函数、无作用的防御性判断和失效代码路径。
- 可被更直接机制替代的内部类型投影和参数模型辅助逻辑。

不要为了保持既有内部实现而不断增加兼容代码。能通过删除或合并解决的优先考虑删除或合并；目标是源码尽可能少、职责清晰、行为容易理解和验证。不设硬性行数上限，不以删减测试、压缩可读性或牺牲已确认功能来获得较少行数。对于确有必要增加的实现，报告其具体原因。

### 3.3 不得破坏的设计

- ToolSet 仍是纯集合；Tool 原生依赖绑定，同步直接执行、异步 await。
- Tool 实例动态绑定一个声明式/函数式 Policy；Operation 可选，多操作独立求值；无策略默认 allow。
- 保留明确的参数准备、权限判断、执行组合及单次有效参数复用；ask/deny/invalid 不进入 handler；策略或 resolver 失败不放行。
- 保留独立 Tool、可选成对准备契约、实例身份匹配、取消传播、输出及错误语义、真实 regex 超时及已声明的外部 schema 校验。
- 保留 R2 的 V2 数值比较语义及此前有效回归。不得为了简单而禁止合法用法，或把可选权限功能的限制强加于基础 Tool。
- 不引入 Context、Manager、Executor、Mapper、复杂继承或通用权限/序列化框架；不扩展审批、MCP、Core 编排、资源安全范围。
- 不要求对恶意 Python 扩展提供沙箱；不把所有对象、所有可能行为的防御性校验当作正确性要求。若发现确需修改已批准公开契约，先提交具体反例、影响及方案，由负责人决定。

## 4. 验收与交付

1. 基于本轮基线先以最小可运行 example 证明参数准备、权限事实及执行可正确组合，再完成针对性修复和精简；使用实际公开 API。
2. 为 R10–R13 增加有实际行为意义的回归，保持 R1–R9 有效覆盖，复跑全部六个 examples（特别是 authorized_call、operation_policy）。
3. 按 AGENTS.md 和 PHASE3.md 执行 uv sync、Agent 包测试、隔离测试、全工作区测试、lint/format 与 Agent build。记录实际结果、未运行项和既有无关格式差异，不做无关清理。
4. 更新 `docs/reports/REPORT-PHASE3-TOOLS.md`（或明确链接的补充报告），逐项记录 R10–R13 根因、修复、回归及未解决风险，新增「实现精简分析」：修复前后各文件源码行数（相同统计口径）、删除/合并了哪些代码及理由、利用了哪些原生库能力、简化前后调用关系、剩余必要复杂性及 API/依赖影响。不以代码行数单独证明正确性或性能。
5. Coding Agent 不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews；不标记最终验收。提交并推送至 agent 分支，交 Review Agent 复审。

**本轮核心：不要假定当前内部实现必须保留，也不要为了消除漏洞建立更复杂的类型处理体系。优先移除造成问题的不必要机制，在保持合法用法和安全语义的前提下给出更简单的实现。**
