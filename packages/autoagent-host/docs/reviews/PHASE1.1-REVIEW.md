# Host Phase 1.1 — 代码审查

审查对象：host 实现提交 `058944c7bc4bf5f5befc68e766fc6efa70a0f870`，报告基线 `985241137a3895f10aff6bc619a3ffa50ed1d3f5`。依据 PHASE1.1.md、DESIGN §7、HD-006/007/008、根 AGENTS.md 与同提交的 Core 公共契约。结论：暂不验收，先完成以下修复；不修改已经确认的 Registry 语义。

## 1. 符合性

源码审查确认：Workflow 注册时编译一次，IR 注册直接复用；ID+Version 精确查找、多版本共存、重复报错、先提取再发布；Metadata 字段覆盖既定范围；直接投影 IR.groups，不从 slash 推断；当前查询由一份逻辑 Metadata 派生；没有新增 Storage/Codec、Invocation、Host 生命周期、源码加载或 Core 改动。未发现需要重构 Registry 基本架构的理由。

## 2. 必须修复

### R1 / P1 — Schema 回退本身可抛异常或循环，阻止合法注册

位置：`_schema.py:200–205,266–330`，`metadata.py:69–74,704–727`。

TypeAdapter 失败后进入 _fallback_container_schema；TypeAliasType 分支直接访问 __value__ 并递归提取，异常在原 try/except 之外。例：Python 3.12+ 的 `type Deferred = MissingType`（尚未定义的类型），Core 可将别名作为原生注解保留；TypeAdapter 无法生成 Schema，回退访问 Deferred.__value__ 抛 NameError。另如 `type RecursiveTuple = tuple[RecursiveTuple, Opaque]`（Opaque 是不支持 JSON Schema 的普通类），fallback 会沿 alias→tuple→alias 反复进入同一分支，可能最终 RecursionError。两种情况均可能使原本合法的 Workflow 注册失败。

修复目标：保持 Schema best effort，不强制解析未知别名；确保回退有终止条件，不让回退失败继续传播为注册失败。优先精简递归 fallback，保留可可靠表达的外层容器形状，不能表达的部分使用无约束描述或省略；不开发新的通用类型系统。增加未解析 TypeAliasType、递归别名与 opaque 成员组合的端到端注册及原生执行回归测试。

### R2 / P1 — 可读类型描述失败会先于 Schema 回退阻断注册

位置：`metadata.py:69–74,737,780,862–870`，`_schema.py:145–197`。

format_type 在 Schema 提取前执行，未知注解最终直接调用 repr(annotation)。Core 的 OperatorContract 保留原生类型描述，不要求其 repr 可用。例如 `class OpaqueAnnotation: def __repr__(self): raise RuntimeError("unavailable")`；把实例作为显式 OperatorContract 的单参 input，Core _operator 仅检查 arity 后保留原值，Host format_type 则抛异常。Continuation 类型描述、Group 描述的 repr 回退也存在类似路径。

修复目标：可读描述亦为 best effort，未知或描述失败时回退到安全的类型名称或 Unknown；避免不必要调用任意对象 repr/动态属性。不要把整个 Registry.register 包在宽泛异常捕获内；真实编译失败、实际 Registry 错误仍需传播且不得留下半注册条目。增加合法原生合同的端到端回归，确认注册成功并能以原生对象运行。对其他描述失败路径作同类核对。

### R3 / P2 — 部分容器 Schema 的局部 $defs 组合产生无法解析的引用

位置：`_schema.py:208–217,297–330`。

TypeAdapter(tuple[RecursiveModel, Opaque]) 失败后，fallback 分别生成 prefixItems：第一个递归模型的 Schema 携带 $defs 和根级 $ref（#/$defs/RecursiveModel），第二个为 {}。把第一个 Schema 直接嵌入 prefixItems，不迁移定义也不重写引用，导致根级指针找不到 $defs。Map 的 wrap_array_schema 仅迁移 item schema 自身的顶层 $defs，不能修复这类已经存在的内部引用；其他局部容器回退也有同类风险。JSON 可序列化不意味着 JSON Schema 的引用可解析。

修复目标：成功的 TypeAdapter 整体 Schema 保持原样；对于无法安全组合的局部 Schema，优先降级为可用外层形状或无约束子 Schema。保留现有简单 tuple[int, Opaque] 等合法部分描述，不实现复杂 $defs 合并/重命名系统。新增递归模型+opaque 的 tuple（普通及 Map 入口）、相关容器嵌套回归；验证引用可解析或安全降级，而非只断言 json.dumps 成功。

## 3. 简化建议（非独立验收阻塞）

当前 metadata.py 919 行、_schema.py 约 330 行、registry.py 约 220 行，公开类型较多。大部分描述字段有明确用途，不建议仅按行数重写，但应重点复核重复的 __post_init__/to_dict、freeze/thaw 与重复校验。Phase 1.1 需要 detached、JSON-compatible 描述，不要求建立通用不可变数据框架或 Codec；在不破坏既有查询能力与所有权语义的前提下，优先减少递归猜测和重复转换。不要为了追求更短代码改变已确认的字段或增加合法用法限制。Graph is_async 当前沿用 entry handler 的 is_async；异步生成器另由 stream_kind 表达，Graph 简要布尔值若用于 UI 不宜被解释为整个 Node 的异步执行属性，可后续按实际 UI 需要澄清。

## 4. 验证证据与限制

- 实现报告记录 Host package/isolated 各 23 passed、workspace 887 passed、lint 与 build 成功；属于 Coding Agent 报告，不是本次独立重跑。报告同时披露全仓 format 的历史 Markdown 差异及未跑基准。GitHub 查询未返回本实现提交的 Actions 运行。
- 已通过 GitHub 读取实际 Registry、Metadata、Schema、Core Compiler/Contract/IR 及相关测试源码。当前容器无 GitHub DNS，无法克隆仓库独立运行完整 pytest。
- 在本地 CPython 3.13.5 / Pydantic 2.13.5 对相关代码路径做最小组件复现：未解析 alias 的 TypeAdapter 报错且 __value__ 抛 NameError；递归 alias+opaque 回退重复同一别名路径（用步数截断）；repr 失败直接抛 RuntimeError；使用真实 Pydantic 递归模型 Schema 构造与现有 fallback 相同的 prefixItems 后，Draft202012Validator 验证出现 PointerToNowhere，Map 包装后仍失败。上述是组件复现加源码推导，不宣称已运行完整 Host 端到端测试。
- 修复后由 Coding Agent 提交回归测试和实际验证报告，Review Agent 复审后再由负责人决定验收；不自行合并 main。Phase 1.2 暂不锁定，待有真实用例再确定。最新 Host 已同步 Core DEC-041，InvocationResult.context 是可消费原生产物，后续 Result 设计以新契约为准，非 Phase 1.1 修复内容。

## 5. 后续处理（2026-12-17）

负责人决定直接重写，不再逐项修补首次实现。本文保留原审查证据；R1/R2/R3 的正确性目标仍需在新版验证，但原文保留部分 tuple 子 Schema 等实现建议已由 [PHASE1.1 重写要求](../requirements/PHASE1.1.md) 替代。旧 API/DTO 不要求兼容，简洁优先，未改变已确认功能。见 HD-009。
