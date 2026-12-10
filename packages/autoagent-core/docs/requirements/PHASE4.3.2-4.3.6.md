# Core Simplification — Phase 4.3.2–4.3.6 分阶段实施需求

## 1. 目标与执行纪律

负责人已确认 DESIGN §2.1、§11 与 DEC-027–029 的目标契约。以实际 Core 源码为依据重新实现，不能直接合并、cherry-pick 或把 `core-native-value-prototype` 当生产代码（报告与 benchmark 可作为参考）。不触碰 Recovery 原型或其他包的功能。初始基线为 Phase 4.3.1 验收源码 `1c573ae44df43a956c94ef61d0cc4348b7de6161`；开始时记录最新 core SHA。

每阶段在前一阶段验收后的 core 基线上单独开发、提交、push 并交 Review；建议每阶段独立工作分支 `core-phase4.3.2` 等，负责人验收后才决定合入 core。严禁自动开始下一阶段、自动合并、改写历史。正式 DESIGN、DECISIONS、ROADMAP、requirements、reviews 对 Coding Agent 只读，遵守 AGENTS.md。整个需求是目标路线，不授权一次性实施所有阶段；过渡期仍保留尚未到达阶段的必要旧机制。发现依赖冲突或需改变未确认语义时报告，不擅自绕开。

每阶段先列受影响的公开契约与源码路径、待删符号、测试迁移和保留项；完成后复核调用点、导出、注解、注释、测试、依赖、文档示例中对应遗留引用。仅保留后续阶段有明确用途的临时路径，记录理由及移除阶段；不新增长期兼容双轨。不得为了通过测试删除仍有效的行为保障。新的协议细节如需 Owner 确认，报告候选，不扩大功能。

## 2. Phase 4.3.2 — Live Context & Context Patch

**本次唯一授权启动的阶段。**

- Context 变为单 Invocation 的 live 顶层 mapping；InputMapping、Condition、Aggregation、StreamContext、OutputBinding 每次查询读取当前已提交值。不持有 per-node/attempt 的旧 Context；保留必要框架结构快照（Result/Event 不等同 Context 版本）。
- OutputBinding 接收只读 Context 与 Output，返回 Patch 或 None。仅顶层 set / delete；嵌套更新由用户构造新值。先确认完整 Patch 协议再同步提交，禁止部分提交。空 Patch/None 不修改。具体 API 形状保持简单；建议 ContextPatch(set=..., delete=...)。同 key set/delete 冲突、删除不存在 key、重复删除的行为需显式记录并交 Review，避免任意增加限制。不得通过额外复制整个 Context 实现事务。
- 删除 `_MappingEdit`、`_ListEdit`、edit_context/commit_context/context_changes 旧编辑路径及历史 Context 管理。允许阶段内暂留旧业务值 Frozen/校验/捕获，不能因为暂时隔离机制未移除而继续保留递归编辑代理。Patch 交付的业务值暂沿用旧捕获边界，4.3.4/5 再调整。
- 保持 Node 完成与 Edge failure 分离、FailurePolicy、OutputBound 事件形状和实际修改语义；Condition 看到已提交 Patch。Full Event 中 InvocationCreated/context 等不能引用后续被 Core 原地修改的 live 顶层 mapping，必要结构隔离必须保留。
- 验证：并行 Stream/Map/Retry 中跨 Binding 后再次读取可见新值；此前读取的子值不被 Core 改写；初始 Context 不跨 Invocation 污染；set/delete/None、冲突/异常、完整批次拒绝、Condition 失败不回滚；实际 Patch 事件稳定、取消/暂停/失败策略；旧 Context 编辑用法迁移，不维护旧 API。

## 3. Phase 4.3.3 — Native Data Model

仅在 4.3.2 验收后启动。

- 删除 `_FrozenModel`、`_FrozenList`、`_OwnedMap` 及其字段代理、协议模拟、专用递归解包分支。所有业务输入和输出使用原生类型；Hook、EventMapper、Result 可获得真实 Python/Pydantic 行为（对象方法、isinstance、非修改性容器操作、标准序列化接口）。
- 控制变量：保留本阶段开始时的业务类型接受范围、深度校验、入口与输出捕获隔离、独立可写 Operator Input、Stream Chunk 隔离、外部 Result 独立值等仍未迁移的旧边界。业务值只读访问不额外包装或复制；Core 自身不修改已发布只读业务值。
- 允许暂保留必要的复制/记录 helper 但不维持 Frozen 双轨；记录 4.3.4/5 清理项。不得直接采用实验 C 的契约回归。实验审查 R1（Hook Mapping 规范化）、R2（DTO Extra 与字段/Alias 冲突）在旧验证仍适用时保持原接受/拒绝语义；新增回归测试。R3 大量重复引用、Context 大值写入需实测；已删除 COW 的场景用新 Patch 等价负载，不恢复旧编辑 API。
- 验证：原生行为、现阶段保留的隔离与 Retry、并行、Context Patch、悬挂、稳定 Event/Result、Map 内部槽位释放，基准对比 4.3.2（结构化链、Map、Stream、DTO、并行读取、大值、Event Off/On）。报告原型与生产实现差异。

## 4. Phase 4.3.4 — Data Ownership & Zero Defensive Copy

仅在 4.3.3 验收后启动。

- Operator Input/Continuation 参数、所有 Hook 输入、Result/Request/Event 统一语义只读；不因执行或读取而物化独立业务副本。Retry 复用固定 Input，不能重跑已完成 InputMapping；StreamContext 使用原 Unit input 与 live Context。
- 外部 Input、初始 Context、Response 批次、Operator/Continuation、InputMapping/Aggregation、Suspension request/output、Chunk 每次 yield、Reducer finish、UserEvent payload 与 Context Patch 的业务值提交后转移所有权。不防御旧引用修改；已只读 Core-owned 子值可共享。用户合法需要修改时自行复制；Reducer State 每次 Attempt 局部可写。
- 暂保留 4.3.5 才移除的旧业务校验；将必要校验与复制职责分离，校验自身产生对象的开销单独报告，不声称全部路径已零复制。禁止为优化提前删除校验。不得修改传入业务容器以释放内部槽位；必要的 Map 工作列表、Result 边界结构、Event 历史顶层结构以及响应批次协议结构隔离保留。
- 清理所有专为防御性复制的 materialize/clone 等调用和旧隔离 helper；如旧 ValueContract 仍需某个函数，列清单留待 4.3.5。保证 Core 的合法操作不污染已发布值；不再要求防御开发者非法修改输入、返回值或复用已 yield 对象。
- 验证：身份共享/无额外复制的合法行为、并行读、固定 Retry、Stream 多 chunk/独立 reducer state、Continuation/Response、外部 Result 和异步留存 Event、Map 输入不被槽位清理改变、终态释放。区分原本合法现在由明确契约变更禁止的原地修改测试与仍有效的框架隔离测试。补真实工作负载性能。

## 5. Phase 4.3.5 — Contract & Type System Simplification

仅在 4.3.4 验收后启动。

- 移除 `ValueContract`、其校验/捕获/物化及执行层 serialize/deserialize、旧 JSON 限制及相关私有逻辑（`_check_annotation`、`_check_model`、`_check_schema`、`_validation_input`、`_compatible` 等）；不保留兼容代理或双轨 API。OperatorContract 只保留确有调用协议或类型元数据价值的部分，具体命名由实现与 Review 确认。
- 类型声明保留为元数据，允许 Any；明确旧显式类型声明及缺失注解合法用法的迁移，不强制构造 TypeAdapter，不因为无法生成 Schema/编码而拒绝执行。保持零/单业务参数，Continuation 双业务参数，普通/同步异步 Stream 调用协议。普通数据直接传递，不隐式转换、不递归验证，不要求类型兼容；区分 UNSET、None、控制结果。保留 Map list、Condition bool、Patch 结构、Suspension、Response 批次等真实执行协议。
- 任意原生 Python 对象均可作为业务值执行；取消 JSON-compatible、有限浮点、循环、Pydantic validator/serializer/alias/default、嵌套 Union 等针对普通业务对象的限制。资源管理及可恢复性不属于普通执行保证。不能编码的值在真正序列化/反序列化时才报错；本阶段不建设 Codec 或持久化格式、不用 pickle 或字符串化替代。Event/Result 不强制编码，LoggingEventSink 及外部编码失败仍按既有异常隔离。
- 清理公开导出、源码依赖与测试中旧 ValueContract、OperatorContract 旧契约、JsonValue/serialize_value/deserialize_value 等仅用于旧执行层限制的接口；检查实际跨包调用者，列出迁移建议，不自行修改其他包或隐藏兼容层。若 workspace 因外部已知使用者受影响，报告真实阻塞与 Owner 协调，不伪报通过。评估 Pydantic、typing-extensions 等依赖是否仍有生产用途；不必要依赖在 4.3.6 清理。
- 验证：普通原生对象、复杂 Pydantic/TypedDict/tuple/set/datetime/enum、不可序列化对象正常执行；错误声明不被防御性拦截；类型元数据可供外部按需使用；实际用户异常、控制错误和 Retry 分类保持原语义。旧数据校验测试按明确变化替换为执行协议与合法行为测试。补性能对照。

## 6. Phase 4.3.6 — Defensive Logic Audit & Cleanup

仅在 4.3.5 验收后启动。

- 全 Core 审查 compiler/IR、operator、executor/hooks、scheduler、runtime/control、suspension、result/watch、event/user_event/sink、errors、公共 API、依赖和测试。对保护机制分类：必要执行正确性/协议校验、合理低成本构造期诊断、纯误用防御、重复/死代码。记录实际文件、理由、保留/删除/待确认，不把每项 guard 自动删除。
- 保留图结构/ID/Join/Loop/Scope、调用协议、生命周期与 owning loop、单 drive、Suspension 来源与目标、Response 批次、Timeout/Retry、同步 Hook/Sink、Patch 原子性、异常归属和清理、事件交付隔离。静态无法证明合法不等于非法。特别复核 Sink 签名装饰器误拒绝、重复检查、特殊格式化防御及过宽异常捕获；不擅自改变已有协议或普通业务异常处理。
- 对未获批准的行为变更先报告候选，等待 Review/Owner 决定。本阶段不新增业务限制、不扩展 Recovery、不引入新通用抽象。彻底清除阶段临时路径、旧导出、死代码、失效注释/测试/示例及无用途生产依赖；检查包元数据与 lockfile（只用 uv）。保留历史需求/报告/benchmark，不以历史文件含旧术语为清理失败。
- 最终验证所有已确认新契约、合法组合与原核心控制/调度/错误/数据释放/观测语义，核对无遗漏过渡逻辑及文档与实际接口一致。性能对比原验收基线与各阶段，说明收益来源、退化与未覆盖场景；不以固定加速比例作为正确性验收要求。

## 7. 每阶段交付与验收门槛

- 逐阶段独立提交，报告实际基线和最终 SHA、修改范围、公开契约迁移、已删/暂留/保留代码清单、测试改动及理由、未解决事项。报告路径 `docs/reports/REPORT-PHASE4.3.N.md`（N=2..6）。完整代码与报告 push 后停止，不自行验收/合并或推进下一阶段。
- 每阶段属于架构变更，按 AGENTS.md 使用 uv 执行 Core 全量、隔离包、workspace、Ruff lint/format、build；明确未跑/失败/历史阻塞。禁止真实外部服务请求。由 Plan/Review Agent 独立核对实际 diff、测试、代码引用和测量证据；Owner 确认后才更新 ROADMAP 并推进。
- 每阶段在 `benchmarks/phase4.3.N-...` 保存可复现脚本及原始测量，固定环境、工作负载、事件级别和实际源码 SHA，至少 1 次预热/5 次正式测量（如资源不足披露），比较前一验收基线。最终 4.3.6 还要对比 4.3.1 基线。覆盖标量 Chain、结构化 Chain/Hook、Map 1K/10K/100K、Stream 100K、嵌套 DTO、大容器、并行共享、Context 小 Patch/大 list 更新/整值替换、Retry/挂起/响应、Event Off/代表性 On，验证等价合法结果。区分 tracemalloc 与 RSS，时间/吞吐量/峰值及驻存、代码复杂度；不比较不等价语义或使用未验证数字。不同阶段只改变本阶段批准变量。
- 每阶段清理是验收门槛，不是最后统一处理所有垃圾代码；最终阶段再查全局遗留。报告 `rg`/等价搜索与实际调用图结果，不能只以行数减少或测试通过证明清理完整。

## 8. 与 Recovery 的衔接

Phase 4.4.0 独立原型保持启动时旧基线及历史需求，原始结果不覆盖、不合入或打断。此前三种记录策略及 Operator Segment/Invocation 范围的统一 Commit Point 保留。正式 4.4 需等待简化验收：按 Native Data、Live Context/Patch、原生类型元数据、业务所有权和已发布记录稳定性重新核对状态字段、编码/解码错误、恢复及 Fork 隔离，基于相同可靠性边界复测。不能把旧 ValueContract 或 Context snapshot 重新引入执行层；也不允许为避免持久化失败悄悄限制普通运行。正式记录格式、Codec、自定义类型恢复、可靠性及失败策略另行讨论并确认。
