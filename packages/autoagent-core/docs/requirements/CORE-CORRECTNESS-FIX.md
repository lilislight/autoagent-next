# Core Correctness Fix — 全模块复现后的维护修复

## 1. 范围与基线

Phase 1–5 已验收，Core 处于稳定维护。本次仅修复已确认的正确性缺陷，不开启新 Phase 或架构扩展。开发基线 `core-simplification@1072988fd7185e2d44f802bbc5bebcb410b7a000`，生产源码树 `8525090d5a7994060d4585c8ec86a4d31ae374a7`。遵循根 AGENTS.md、DESIGN、DECISIONS（含 DEC-036）、既有阶段需求。

依据：[原始审查](../reviews/CORE-FULL-MODULE-REVIEW.md)、[实际复现报告](../reports/REPORT-CORE-FULL-MODULE-REPRODUCTION.md)。后者提供三个可执行脚本与对照结果，优先于未经验证的原始推演。原报告的修复建议并非必须采用的实现算法。

必修：R1、R2、R3、R8、R9、R10b、R11、R14a、R14b、R15（10 个确认项）；R4 在 Scheduler 修复中按既有 FailurePolicy 与实际依赖语义核对、补充回归，只有确认为契约偏差才修改。R7、R13 已决定保持现状。R5、R6、R10a/c、R12、R16 不属于本轮修复范围，未经批准不得顺带清理或扩大功能。暂不补充 Examples。

## 2. Scheduler 正确性（R1–R4）

### 2.1 统一失败语义（负责人确认）

在 H 或任意已完成 Node 的出边评估过程中出现 Condition 异常，按实际 Edge failure 立即进入现有 FailurePolicy 的处理逻辑，不设计 Header 专用失败策略，也不把已完成 Source Node 改成 failed。严格遵守 Phase 4.1：

- fail_fast：停止后续出边评估和本轮未结算的新准入，取消未完成工作。
- continue_running_node：停止后续出边评估和新 Node 准入；按现有规则允许已开始的 Node 完成。
- continue_running_branch：继续其他出边评估，结算实际成功、正常不选、失败边；只允许依赖合法的独立分支继续。仍受循环与 Scope 边界约束。
- 失败不等于 False；False 不等于失败。同一 Source 的其他正常边不能仅因某条 Condition 失败被一律改成失败，也不能仅因一次 False 被无条件视为整个循环已经永久结算。按照真正的 Scope 归属和依赖结算决定传播范围：独立已完成的边保留事实，受失败 Scope 影响而无法正常结算的未完成依赖传播失败；不得提前向 Join 发布永久 Skip。已确认失败依赖的 Join 不运行。
- R4：对照报告中的共享 Header / 单循环、直接出口 True / False 及三种 FailurePolicy，验证实际依赖是否已独立完成、是否仍由循环边界拥有、是否受失败 Scope 影响。不能按 Header 数量、Edge ID、True/False 单独设置特例。验收补充（2026-12-11）：负责人接受 Review 建议，保留报告中 12 项组合的当前语义。fail_fast / continue_running_node 首次失败后不准入 J；continue_running_branch 中，位于父 Scope、实际独立结算的共享 Header 直接边 True/False 保留正常事实，J 按真实入边运行；单循环中归实际失败 Scope 的出口仍按失败边界阻断 J。此确认基于实际 Scope 归属，不推广为 Header 数量或真假值特例，不修改 R4 源码。

### 2.2 R1 / R2：真实准入与边界结算

- R1：同一合法 Shared Header 图仅交换 Back Edge ID，不得改变依赖传播、Join 是否准入或导致内核 RuntimeError。保留实际失败 Edge 的 ErrorInfo，不能以提前 Skip 后二次失败覆盖规避错误。
- R2：计划选中兄弟切换边不等于目标 Scope 已合法准入。失败 Scope 不能跨失败边界继续/切换；未真正准入的兄弟不得被错误当作独立活跃工作，不能产生永久边界残留或虚假 WORKFLOW_STALLED。已实际独立准入的合法工作继续按策略执行。
- 可调整结算顺序或真实工作判断，以实际复现及现有契约为准；不强制采用原报告具体排序算法或额外状态体系。

### 2.3 R3：允许合法再次进入，不复活同一失败依赖

负责人确认：兄弟循环本身允许后续再次进入，是否实际准入遵循 FailurePolicy 及现有 Scope/Loop 控制规则。失败属于具体逻辑执行和依赖，不永久禁用静态 Node/Loop Region。区分健康 Scope 后续合法选择另一兄弟与已经失败 Scope 非法继续/跨边界切换。

- 原报告中健康 A 后续合法选择 B，应允许 B 执行（在 continue_running_branch 且真实依赖合法时），不能因为 B 的历史入口曾失败而禁止它。对于已经传播并结算的同一逻辑下游失败依赖 C，不得因迟到的选中/Skip 或再次解析而复活、重复执行或制造 Stall；真正独立的新 Scope 中合法的 C 仍可运行。
- 保持现有失败传播时机，不将所有兄弟族的首次失败延后到统一结算，不加永久失败 Region 黑名单，不增加图形限制。若必须修改现有失败传播时机或更广泛的兄弟族语义，先报告而非实施。
- 如需要保留最少的失败事实以正确处理迟到依赖，限制在其真实逻辑作用域和必要生命周期；不记录完整执行历史，及时释放，不为普通成功路径增加不必要开销。若影响稳定边界可恢复状态，Checkpoint、Unload/Load、Codec 与索引重建一并适配；不能因卸载/跨进程恢复丢失有效失败事实或复活逻辑实例。保留 Phase 4.4 的身份、格式与兼容原则，必要格式变化先报告。无新恢复功能。

### 2.4 Scheduler 验证

将报告 R1 两种命名、R2 第二轮混合路由、R3 七种组合（尤其单入边重复执行、双入边 seed 早到/晚到及直接/经 Header 退出）转换为确定性的公开行为回归。核对真实 ErrorInfo、执行次数、输出、无虚假 Stall、无状态残留；不能仅验证终态清理后容器为空。增加健康兄弟切换、独立 Scope 合法重新执行、三种 FailurePolicy、暂停/挂起及跨 Checkpoint 继续的必要对照；使用合法图，不改 Compiler 拓扑准入规避缺陷。R4 按 §2.1 报告判据与对照结果。

## 3. Runtime 正确性（R8、R9、R10b）

- R8：非活跃态 Resume 的批量响应有效接受与唯一 drive 准入必须一致，外部同步 EventSink/Mapper 可合法重入。已接受的 Pause/Cancel 不得被外层 Resume 随后覆盖；Run 不得重复接管或产生重复执行。先完成完整响应校验，不因无效批次占用 drive；在外部可重入通知前形成必要的准入事实。保持现有控制矩阵、唯一 drive、共享稳定边界、原子响应、事件真实事实和序列、管理准入与异常隔离。具体发布顺序与实现由最小方案决定，不通过普遍禁止重入、增加新生命周期或事件派发系统规避。测试 eager task 下 suspended/paused Resume 与 Pause/Run/Cancel、非法批次及既有合法同步 respond，确保后续 run/resume 可继续正确执行。
- R9：同步 respond 在无 running loop 或错误 owning loop 等非法准入时返回 InvocationControlError，而非原生无 loop RuntimeError；保留状态、挂起与合法准入行为，不无区别捕获业务 RuntimeError。
- R10b：Operator 自己请求取消并捕获 CancelledError 后抛出的真实业务异常，不因 task.cancelling() 计数非零而被 Core 误吞/改成 Stall。按实际 Core 放弃、取消事实和错误分类处理，保留正常 Retry、Timeout、native cancellation、显式 Cancel、Map peer cancel 及清理契约。覆盖有无 uncancel 的对照及真实取消路径。

## 4. Compiler / Executor 正确性（R11、R14a/b、R15）

- R11：保持 inspect.signature 对原始实际可调用对象（包含已绑定参数）的调用协议检查；正确解析 partial 包装的可调用实例实际 __call__ / 底层函数、同步/异步/生成器身份及注解解析上下文。覆盖普通函数、对象、同步/异步 generator、Hook 及嵌套 partial。不得借此放宽 R12 keyword-only 或改变 Entry 0/1 参数、Continuation 两参数契约。
- R14a：按实际已选同步/异步流消费协议正确关闭资源，同步流不能因存在不相关 aclose 而跳过有效 close 或产生额外失败。保留正常耗尽、异常、取消、重试的清理与错误归属；不扩大未确定的 Wrapper 所有权、强制双关闭或 R16b 清理范围。
- R14b：区分真实迭代协议错误（不支持迭代或实际返回非迭代器）与合法迭代初始化方法执行中抛出的业务 TypeError。后者按 operator 及现有 RetryPolicy 处理；前者仍为不可重试的 operator_contract。保持 Python 支持的合法协议（包括序列迭代）及原生对象，不仅凭异常类型或推测的静态类型一概分类。若有 Python 协议自身无法无损区分的特殊边界，报告局限与具体例子，不扩大禁止范围。测试同步/异步、TypeError/ValueError 重试对照及真实协议违规。
- R15：已确认的框架 Hook 同步协议错误不能因越过 deadline 被重分类为可重试 Timeout；正常业务异常继续遵守当前真实时间预算。必要内部错误辨识由实现选择，不以用户自行抛出 ContractError 的类名作为统一不可重试依据。保持动态返回的协程/生成器清理，测试期限内外的违规、业务错误和实际超时。

## 5. 明确保留的行为与延期事项

- R7：负责人选择保持现状。两类 Event 独立序号、按实际生成同步交付、合法重入；同一 Suspension 在同步 Mapper/Sink 重入 respond 时 UserEvent 可先 responded 后 suspended。两者均实际触发才交付，不新增因果排序承诺、缓冲、Dispatcher、异步队列或为了顺序延迟 Response 接受。Runtime 的真实状态与原子控制契约仍必须正确。R8 修复不得为 R7 顺带改动排序机制。
- R13：负责人同意保留 Segment 级 RuntimeAPI 可见性。同一有效 Segment/Task 内的 StreamReducer、Chunk Mapper/Sink 可获得当前 API；流式 Segment 禁止 Suspend，普通外部 Hook、派生 Task、过期 Segment 保持已有边界。无需逐 Chunk 增加权限切换、额外隔离或改变该错误来源分类。未来能力增加后再按真实需求讨论。
- R10a：同步 Chunk 处理/交付消耗真实预算，保持当前时间语义；R10c：不为释放时点对称或假设性能优化改动。R5、R6 未确认的独立缺陷继续保留证据；不删除潜在仍有效的行为。R12 不放宽签名。R16a/b 不专项改动。R14 修复所必要的迭代路径调整不应演变为通用资源生命周期重构。
- 不新增公开 API、依赖、动态 Operator、State Operation、Replay/Fork、自动恢复、Examples 或其他计划外功能。

## 6. 实现、测试与交付

本次允许一次任务分三个模块实施与提交：Scheduler、Runtime、Compiler/Executor，最后统一验证。提交划分不要求机械拆分交叉依赖；每个修复保留独立回归，记录实际最小修改、与报告不同的复现情况及仍待确认的边界。编码 Agent 不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews；只在 docs/reports 编写交付报告。不得改已有正确断言来使失败测试通过。

- 优先将复现报告中的有效用例转为正式 pytest 回归；先在验收基线确认失败/正常对照，再在候选验证修复。明确哪些用例原本已通过。结合现有协议、合法控制/失败和资源释放验证，不只是复现脚本打印。
- 执行受影响定向测试、Core 全量、workspace、隔离 Core（含/不含可选 Pydantic）、RuntimeWarning 严格检查、ruff lint、相关 format、diff check、构建；报告全仓已有格式问题及未运行项。
- 涉及 Scheduler/Executor/Runtime 热路径，使用现有代表基准与已验收源码树做同环境对比；核对业务摘要、Event 数量与释放，异常波动按需交叉复测。覆盖失败 Scope 记录必要生命周期、普通路径无额外历史驻存及 Checkpoint 恢复。原始测量归档到独立维护 benchmark 目录，不覆盖历史结果。
- 交付 `docs/reports/REPORT-CORE-CORRECTNESS-FIX.md`，列明 R1–R16 最终处置（含子项、保持现状及未解决 R4 边界）、原始复现与回归结果、源提交/源码树、命令、性能、限制及剩余语义疑问。提交 push 到 core-simplification，停在 Review，由负责人确认后验收；不得自行合并、删除分支或开启延期工作。
