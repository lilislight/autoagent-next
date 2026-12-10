# Core Simplification — 最终 Review 修复需求

## 1. 范围与目标

- 仓库：`lilislight/autoagent-next`；工作分支：`core-simplification`。
- 审查基线：`ab642ee1ceb8dad476b8fe76dd7319b04f007d88`，功能实现提交 `f46ae4fb8260ca735f7ac2401241d32d4ef2053c`。
- 依据：`AGENTS.md`、`docs/DESIGN.md`（特别是 §2.1、§11）、`docs/DECISIONS.md`（DEC-027–029）、`docs/requirements/PHASE4.3.2-4.3.6.md`、`docs/reports/REPORT-CORE-SIMPLIFICATION.md`。

本次为 4.3.4–4.3.6 综合实现后的最后一次针对性修复，不是新一轮架构重构。负责人已同意处理本文件列明的问题。先拉取最新工作分支，核对现状，再完成修复、清理与验证；不修改正式 DESIGN、DECISIONS、ROADMAP、历史 requirements/reviews，不合并至 core，不启动 Phase 4.4。README 的旧接口同步属于本次明确授权的有限文档维护。

## 2. Event 边界澄清：撤销原 R1，不增加 Runtime 机制

已确认：RuntimeEvent.data、UserEvent.payload、Result 业务值按原生对象引用交付，采用语义只读，而不是任意 Python 对象的历史深快照。开发者将 Live Context、动态 Mapping 或其他具有动态语义的对象作为业务值传递时，保留该对象本来的行为；后续合法 Patch 导致 Live Context 视图读到新值不是 Bug。Patch 替换某个子值不会原地修改旧对象；直接修改已交付的普通业务对象违反所有权/语义只读契约。

需要持久化时间点内容的 Sink 应在同步接收 Event 时先完成编码或生成稳定记录，再将编码后的记录交给 Buffer/异步写入队列。是否编码以及编码方式由 Sink/后续 Serialization 模块决定；LoggingEventSink 或只消费引用的 Sink 不因此被要求新增序列化。Core 不保证任意业务对象的可序列化性。

**原 R1 撤销，不作为缺陷修复。** 不识别或递归扫描业务对象中的 Live Context，不新增复制、冻结、代理、序列化、延迟队列或特殊禁止规则。保留 Core 自身必要的结构稳定性保障（例如 Map 工作槽位与业务 list 隔离、Result 边界结构、InvocationCreated 的初始 Context 结构记录）。不得将 Sink 职责混入普通执行路径。

## 3. R2 — 调用协议与业务类型元数据解耦（必须修复）

位置：`contract.py::OperatorContract/callable_signature`、`compiler/compiler.py::_operator/_handler`、`compiler/ir.py`、`runtime/runtime.py::_entry_input/_prepare_node` 等实际引用处。

### 问题

1. `OperatorContract.accepts_input` 依赖 `input is not None`，而 `chunk is not None` 也被用作是否流式的判断。类型元数据可能错误影响 Handler 的真实调用协议。
2. `get_type_hints()` 解析任一注解失败时整体退回原始注解。一个无法解析的业务参数注解可能使本来可解析的 Stream 返回注解失效；未规范化的 None 输入注解也可能使单参 Handler 被识别为零参。

示例（测试需包含不启用 future annotations 的 None 场景，以及启用 future annotations 的 Stream 场景）：

```python
def execute(data: None) -> "UnknownType":
    return data
```

```python
from __future__ import annotations

from collections.abc import Iterator

def stream(data: UnknownType) -> Iterator[int]:
    return iter([1, 2, 3])
```

### 要求

- Entry 零参/单参、Continuation 双位置参数由实际可调用签名确定；不能由业务注解的值推断 Arity。优先复用 HandlerIR 已有参数信息及 stream_kind 等执行协议字段；对确有必要的派生状态保持最少表示，不建设新类型系统。
- 保留显式 OperatorContract 的既有公开用途及声明与实际调用协议不一致时的检查；不要把显式声明的业务类型当作执行校验。None 单参的类型元数据须与零参语义明确区分。
- 保留现有合法同步/异步生成器、普通函数通过 Iterator/Iterable 等返回注解声明流、流式 Continuation、StreamReducer 及 Suspension 的实际调用与控制协议。返回注解用于识别既有流式声明时，不应被其他无关业务注解的解析失败影响。
- 对无法解析的业务类型保留原始元数据或采用明确的未知表示；未知不等于非法。只解决相关注解独立解析与协议判断问题，不引入通用类型推导、字符串类型语法解析器、运行时自动转换或新 Stream DSL。不能证明流式协议时，不擅自新增自动消费任意迭代器的行为。
- 保留 Input、Output、Chunk、Continuation、Aggregation/Reducer 输出等有用类型元数据；不要求 UI Schema 可生成，也不新增强制业务注解。
- 全局核查 `contract.accepts_input`、`contract.chunk`、HandlerIR、NodeIR、控制边与入口准备的引用，消除重复或不一致的执行判断。兼容既有公开 OperatorContract 不等于在 Runtime 维持两套执行协议来源。

### 验收

覆盖零参、单参 None、缺失注解、无法解析的参数/返回前向引用、显式类型元数据、普通函数声明同步/异步流、同步/异步生成器、Continuation 和真正的调用协议错误。确认合法 Workflow 正常完成且元数据保留，错误 Arity 与 Stream 配置仍被正确拒绝。测试须证明上述示例问题，不仅检查编译成功。

## 4. R3 — 删除 Condition / OutputBinding 的静态返回注解限制（必须修复）

位置：`compiler/compiler.py` 的 Condition、OutputBinding 处理及 `_is_output_binding_return()`。

现有 Runtime 已检查 Condition 的实际返回值为 bool，OutputBinding 的实际返回值为 ContextPatch 或 None。额外静态注解白名单不仅重复，还会拒绝合法注解（例如 `Literal[True]`）。

- 删除两个 Hook 的静态返回注解兼容性/白名单检查，以及因此无调用者的 helper、导入和测试。
- 保留 Hook 同步、非生成器及真实调用签名协议；保留 Runtime 的 bool、ContextPatch/None 实际返回值检查和错误归属。
- 对无需返回类型元数据的 Hook（如 Condition、OutputBinding、InputMapping、UserEventMapper、Reducer.initial/add），不要为检查 Arity/同步性而额外解析业务类型注解。Reducer.finish、Aggregation 等仍需元数据的位置保留必要提取。
- 不通过扩大静态白名单解决问题。旧测试中“仅因注解不匹配就拒绝编译”的预期按本次确认的变化更新；保留实际返回值不合法时的错误、失败策略、Patch 原子性与路由语义测试。

## 5. R4 — 统一 ErrorInfo 构建，移除 Event 专属二次转换（必须修复）

位置：`executor/unit.py::ExecutionFailure`、`runtime/runtime.py::_failure_info`、`_event_recording.py::event_error` 及其调用点。

当前普通错误信息保留用户异常的 code，而 Event 专门通过 event_error() 清洗非字符串值，导致同一个错误在 Result、RuntimeEvent、UserEventMapper 中具有不同内容。

- ErrorInfo 是框架结构协议，保持 `code: str | None`。在构建错误信息时统一读取：合法字符串保留，无 code 或非字符串 code 统一为 None；不调用任意对象的 str() 将其强制转为字符串。
- 核对所有从异常构建 ErrorInfo 的路径（包括 ExecutionFailure 与非 ExecutionFailure 路径），确保一致。下游直接交付已有 ErrorInfo，不再为了 Event 重建/清洗。
- 删除 `event_error()`、相关 replace 导入及所有废弃调用点（若其他用途仍需 replace 则保留）。
- 不改变错误 phase、node/edge、scope、重试判定、失败策略、异常传播及 Event Sink 隔离。现有避免日志格式化破坏原错误传播的 `exception_message()` 等机制如仍有必要则保留；不把本次变成异常系统重构。
- 测试普通字符串 code、缺失 code、非字符串 code，并对 Result、RuntimeEvent、UserEventMapper 的对应错误内容作一致性断言；保留已有异常隔离测试。

## 6. R5 — 最终局部清理（必须完成）

- 删除 `_prepare_node()` 已无用途的 `workflow: WorkflowIR` 参数及对应调用传参。
- 更新 InvocationResult 等仍暗示业务数据深快照/捕获的 docstring；清晰区分业务对象引用与结构性边界快照。更新 ContractError 的过时描述，使其对应实际执行/调用协议。
- 恢复 SuspensionInfo.request 的 `repr=False` 表示行为，避免本次字段迁移意外改变既有 repr；不新增任意业务对象的格式化防御。
- 检查因 R2–R4 而失去用途的私有函数、导入、测试、重复判断及过渡代码，直接清理。
- `values.py` 目前只处理 Context/Patch；是否改名为 context.py 不影响功能，本次不要求重命名或搬迁模块。不要为目录整理、抽象统一或行数减少扩大修改范围。
- 不新增生产依赖；保持标准库 Core。全局检查 Frozen/COW/ValueContract/旧 Codec、业务复制与类型兼容机制没有重新引入。

## 7. R6 — Benchmark 正确性补强（必须完成）

位置：`benchmarks/core-simplification/run_simplification_bench.py`。

原四基线结果已核对：33/33 项记录的耗时中位数下降，Event 计数一致；但多数 runner 未校验 Invocation 是否 completed、错误及业务结果。这是验证不足，不等于已证实性能数据错误。

- 对全部现有工作负载验证合法完成、无预期外确认错误及确定的预期输出/聚合结果。对包含多次 Invocation、resume 或 Result 读取的 runner，验证各相关边界及最终汇总，不能只断言返回一个数值。
- 正确性断言放在计时及峰值内存采样之外，或独立的等价校验运行中；尤其不要在普通执行 Benchmark 中混入旧 Result 深复制成本。Result 读取专项仍保留原本要测量的访问成本。Event 计数/业务结果须可对照。
- 保持工作负载、规模、事件模式、合法业务行为及原始测量方法一致。不得通过减小数据、跳过处理或改变受测行为取得加速。
- 使用补强后的统一脚本对原 Phase 4.3.1、4.3.2、4.3.3 与修复后最终版进行可比验证及正式复测；如资源限制不能完成，明确披露未测项，不将历史值冒充新测结果。保留原始 JSON 和对应历史脚本（必要时另存新版脚本）；新增结果文件记录准确 SHA/source tree、环境、脚本标识、参数、样本、Event 计数、业务结果验证及测量边界。
- 原 4.3.3 隔离性缺陷、新旧数据契约变化、预先构造数据不计入 tracemalloc 峰值等限制继续披露。不要为追求原加速倍数改变语义。若发现旧 Benchmark 存在失败或结果不等价，报告受影响场景并重新测量，不掩盖。
- 复核综合报告的实际源码文件行数/净增删及性能统计，修正单文件行数与实际不一致的记录；历史数据保持可追溯，不覆盖原始证据。

## 8. R7 — README 同步（必须完成）

只针对 `packages/autoagent-core/README.md` 已废弃的 ValueContract、JsonValue、serialize_value/deserialize_value、DTO 限制、旧 COW/复制示例进行精简同步。英文编写，保持 minimal package introduction；展示原生对象、现有 Operator/Workflow 与 ContextPatch 用法，不承诺尚未实现的序列化或 Recovery。不扩展为完整使用手册，不修改其他包。

## 9. 明确保留的机制与非目标

- 初始 Context 顶层结构复制、必要的 InvocationCreated Context 结构记录、无聚合 Map 工作列表槽位复制、Result 边界容器复制、结构性 MappingProxyType、Response 批次暂存、Aggregation 的 tuple 公开协议、出口声明序视图、UNSET 与 _NO_DATA。
- 图结构/ID、Join/Loop/Scope、生命周期与 Control Matrix、Retry/Timeout/FailurePolicy、挂起来源和目标、响应原子性、Hook/Sink 同步协议与异常隔离。
- 不引入新的业务类型校验、递归复制、快照、Codec 或兼容层；不改变已确认的语义只读、所有权转移、Live Context/Patch、消费者驱动释放。
- 发现本文件范围外的缺陷或可能改变公开协议的额外优化，记录实际路径、证据和建议交 Review，不擅自修改。

## 10. 验证及交付

1. 执行相关回归测试、Core 全量测试、隔离包测试（无 Pydantic 与含 Pydantic 两种）、workspace 测试、Ruff lint/format 及 package build；按 AGENTS.md 使用 uv。全仓 format 若仍受历史只读文档影响，单独报告，不修改历史文件来消除提示。
2. 对 R2/R3 重点核对合法用法是否仍受元数据限制；对 R4 核对实际 ErrorInfo 构建及 Event 调用点；对 R5 核对旧符号和无用参数清理；对 R6 提交可复现结果及断言；对 R7 核对 README 示例与当前 API 一致。
3. 在 `docs/reports/REPORT-CORE-SIMPLIFICATION.md` 追加 Review Fix 章节（保留原报告历史信息，必要的统计勘误明确标注），记录实际修改、各问题处理、删除/保留清单、测试迁移、实际验证、复测与未解决项。
4. 完成后在 `core-simplification` 独立提交并 push，给出修复 SHA、报告和 Benchmark 路径。不得覆盖历史提交，不修改正式验收状态，不自动合并或启动 Recovery。

**验收目标：修复真实协议缺陷并删除剩余冗余逻辑，保持当前原生数据执行内核简单、正确、可维护。不是把每种开发者误用都变成框架的责任。**
