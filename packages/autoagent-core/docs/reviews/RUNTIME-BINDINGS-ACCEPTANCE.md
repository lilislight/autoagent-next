# Invocation Runtime Bindings — 最终验收

## 1. 基线与结论

2026-12-23 负责人确认正式验收，授权将 `core-dev` 合入 `main`，随后经 `main` 同步至 `agent-rebuild`（解锁 Phase 8 Agent Orchestration）与 `host`。开发分支 `core-dev`，初始需求基线 `8e18f6c99b3b3fa19765c5dc14dedcc3274bb325`，审查对齐基线 `074bdb2`，实现及测试提交 `0cdc526`。验收通过，不新设 Phase，不扩大修改范围。

依据：[专项需求](../requirements/RUNTIME-BINDINGS.md)、DESIGN §7/§9/§11/§12.4、DEC-042、[实现报告](../reports/REPORT-RUNTIME-BINDINGS.md)。

## 2. 源码与契约核对

- **公开签名与顶层校验**：`Invocation.__init__`、`Invocation.load`、`Invocation.from_checkpoint` 均新增仅限关键字的可选 `bindings: Mapping[str, Any] | None = None`。`values.py` 抽取 `_copy_mapping` 复用严格 `type(key) is str` 检查；`None` 与空映射共享 `EMPTY_BINDINGS`（`MappingProxyType({})`）；非空映射浅隔离顶层容器并包装为只读 `MappingProxyType`，值保持原生引用。非法映射或 Checkpoint 校验失败均原子拒绝，不发布部分状态。
- **P1-1 流式可见性（延续 DEC-036 R13）**：`RuntimeAPI._access()` 统一执行活跃 Segment 与 Task 归属校验；有效流式 Segment 内的 Generator、`StreamReducer`、`chunk` 阶段 `UserEventMapper` 与 `chunk` 交付时的 `UserEventHandler` 共享同一只读 `bindings` 视图且继续拒绝 `suspend()`，未引入逐 Chunk 权限切换。普通同步 Hook（`InputMapping`/`OutputBinding`/`Condition`/`Aggregation`）与非流式阶段 `UserEventMapper` 不可访问 `RuntimeAPI`，Hook/Event Context 未新增 `bindings` 字段。
- **P1-2 独立嵌套 `Invocation` 隔离**：`suspension.py` 提供 `_isolated_invocation()`（无外层段时复用共享 `nullcontext()`，有外层段时临时 `_current.set(None)` 并在 `finally` 恢复），覆盖构造初始化、`run`/`pause`/`cancel`/`resume`/`respond` 与 `checkpoint`/`unload`/`load`/`from_checkpoint` 全部入口。内层未传 `bindings` 时为空映射、不继承外层绑定；内层正常退出、失败或取消后均恢复外层 `RuntimeAPI` 访问能力；`result` 与 `watch()` 保持不遮蔽调用方 `RuntimeAPI`；同 Task 嵌套调用、`await` 与编译展开 `SubWorkflow` 保持共享。
- **P2-1 自动隔离与开发者主动传递边界**：Core 不自动将 `bindings` 采集或发布至 `Context`、`InvocationResult`、`watch()`、Checkpoint（保持 `version == 1`）及两类 Event（含 `full` 级别 `InvocationCreated`）。开发者主动将 `api.bindings` 或其中对象作为业务值返回时按原生业务数据契约传递，无递归扫描或事后撤销。
- **P2-2 引用释放生命周期**：`RuntimeAPI` 实例本身仅保留 `_streaming` 槽位，不持有 `bindings` 引用；`_run_slot` 退出 `finally` 清空 `access.owner = None` 与 `access.bindings = EMPTY_BINDINGS`；`unload()` 与终态 `_finish()` 主动重置 `state.bindings = EMPTY_BINDINGS`（覆盖原生取消异常栈持有 `state` 的情形）。Core 不调用借用对象的关闭方法。
- **最小实现范围**：生产改动仅限 `values.py`、`suspension.py`、`runtime/state.py`、`runtime/runtime.py`（未修改 Compiler、Scheduler、Executor、Checkpoint、Observation、Event、Watch 或依赖），零新增第三方运行时依赖。

## 3. 验证证据与非阻塞记录

Review 逐行核对了上述 4 个生产文件、`tests/test_bindings.py`（23 项新增用例，含 6 类 `weakref` 释放、流式 R13、嵌套隔离及 Checkpoint 恢复回归）与实现报告；**未在审查环境独立重跑本地测试、CI 原始日志核对或性能抽查**。实现方报告的验证证据如下：

| 环境 / 检查项 | 报告结果 |
| --- | --- |
| [Core Cross-Platform Tests #51406417784](https://github.com/lilislight/autoagent-next/actions/runs/51406417784)（Ubuntu / macOS Intel / Windows，Python 3.12） | 三平台各 887 passed；Windows 既有计时回归 5 轮各 25 passed |
| 实现方本地定向 / Core 全量 / Workspace 全量 | 定向 269 passed（含 23 项新增，RuntimeWarning 视为错误）；Core 与 Workspace 各 887 passed |
| 实现方隔离 Core 与构建 | 882 passed / 5 skipped（可选 Pydantic）；sdist 与 wheel 构建成功，独立安装 wheel 验证签名与读取通过 |
| 实现方静态检查 | Ruff lint、Core `src`/`tests` format、`git diff --check` 全部通过 |
| 实现方小规模性能抽查（未配置相对基线，μs） | 普通执行 +1.5%、Map −2.0%、双 Segment +1.9%、Stream +2.8%；未见明显退化；高频读取成本与归属校验及映射查找相称 |

**非阻塞记录（接受现状，不要求返工）**：
1. `test_bindings.py` 覆盖了卸载后恢复重绑定与性能抽查的双 Segment 路径，未单独在单元测试中断言“不卸载的驻存态 `suspend -> resume` / `pause -> run` 后 Continuation 读取同一 `bindings` 视图”；源码核对 `_finish()` 仅在终态分支清空 `state.bindings`，逻辑成立。
2. 嵌套隔离测试显式覆盖了 `node_output` 与 `responded` 阶段 Mapper，未对 `call_output`、`suspended`、`error` 单独加同名断言；源码核对三者均处于 `execute_segment` 撤销 API 之后或 `_drive_segments` 隔离上下文内，无泄漏路径。

## 4. 集成授权

负责人授权将已验收 `core-dev`（`0cdc526` 及本验收归档提交）合入 `main`，随后由 `agent-rebuild` 与 `host` 通过 `main` 单向同步，继续推进 Agent Phase 8 编排集成。
