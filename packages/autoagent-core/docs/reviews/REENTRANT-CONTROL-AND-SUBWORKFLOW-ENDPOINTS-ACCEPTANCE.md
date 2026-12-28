# 重入控制与 SubWorkflow 端点作用域修复 — 最终验收

## 1. 基线与结论

2026-12-27 负责人确认正式验收，授权将 `core-dev` 合入 `main`，随后经 `main` 单向同步至 `agent-rebuild` 与 `host`。开发分支 `core-dev`，审查基线 `c34ed09d833b644d787a3f78c965b806b7a9c869`，首轮修复提交 `f48bff8d49537b8db40b50255ce9a07d3bcd0eb0`，自挂载前缀碰撞补充修复提交 `5fde2e5ebfb10a86bd7a6295ec45fbdb906a2848`（`packages/autoagent-core/src` Tree `7da7c6791630ba669b1fb46f5004f72a321143d1`，`packages/autoagent-core/tests` Tree `b44e34eb7c152575ab61bce7a3b1ad58363d9ad4`）。验收通过，不新设 Phase，不改动公开 API、Checkpoint 格式或既有正常执行语义。

依据：DESIGN §4.3/§8.3/§12.2、[实现报告](../reports/REPORT-REENTRANT-CONTROL-AND-SUBWORKFLOW-ENDPOINTS.md)。

## 2. 源码与契约核对

- **P1 调度准入重入收敛（`runtime/runtime.py`）**：`_admit_segments()` 内外层循环均补充 `state.observation.status == "running"` 复核。在 `asyncio.eager_task_factory` 下，首个 `Map` Unit 内触发 `pause()` 或 `cancel()` 时立即停止分配后续 Unit 与同批兄弟 runnable 节点；剩余未分配 Unit 与 runnable 节点完整保留，直接 `run()` 与 `checkpoint()` / `unload()` / `from_checkpoint()` 恢复均不重复执行已完成 Unit；默认 `asyncio` 并发与暂停语义不变。
- **P1 `OperatorCallStarted` 同步回调重入取消短路（`runtime/runtime.py`、`executor/unit.py`）**：`_run_slot()` 仅在 `call is not None`（`standard` / `full` 事件级别）构造轻量槽位级 `aborted` 判定（`off` / `basic` 零闭包分配）；`execute_segment()` 在 `call.start(...)` 后检测到 `execution.abandoned` 或 `state.observation.status == "cancelling"` 时立即短路返回 `None`，跳过业务 Handler、Stream Reducer、`OutputBinding` 与下游路由，由既有取消路径补发 `OperatorCallCancelled(reason="invocation_cancelled")` 与清理 `bindings` 借用；严格区分 `pausing` 与 `cancelling`，`pausing` 不中断已发出开始事件的当前 Segment。
- **P2 `SubWorkflow` 边端点作用域隔离与自挂载前缀碰撞修复（`compiler/expansion.py`）**：
  - 首轮审查在 `f48bff8` 上独立发现边缘自挂载前缀碰撞（`SubWorkflow("a", child)` 内误写 `Edge("bad", "entry", "a/end")` 因 `_endpoint()` 回退原始字符串撞上当前帧 `node_ids` 而绕过检查），已在 `5fde2e5` 彻底收敛；
  - `_endpoint()` 显式返回 `(resolved, valid: bool)`：仅命中 `frame.endpoints`（当前层直接声明节点或占位符，含局部 ID 自带 `/` 的合法节点）或 `frame.prefix + original` 命中当前帧 `node_ids`（合法向下显式子路径）时返回 `True`，其余一律标记非法，不再用回退字符串反查 `node_ids`；
  - `_AuthoredEdge` 记录 `invalid_source` / `invalid_target` 并在 `_select()` 中隔离非法端点对边界推断的干扰，结合逐层可达裁剪既保留死分支裁剪语义，又确保任何连接到可达子图的跨父/祖先/兄弟或自挂载前缀非法端点统一抛出 `WorkflowCompileError(..., code="EDGE_ENDPOINT_UNKNOWN")`；
  - 历史 `PHASE5-REVIEW.md` §4 R1 关于 `expansion._endpoint` 回退原始字符串的待定注记由本次定向维护正式收紧为编译期明确拒绝（历史评审原文保留归档，当前契约以更新后的 `DESIGN.md §4.3` 与本验收文档为准）。
- **最小实现范围**：生产改动仅限 `runtime/runtime.py`、`executor/unit.py`、`compiler/expansion.py` 三个文件，零新增依赖，无无关重构。

## 3. 验证证据与审查边界

Review 逐行核对了上述 3 个生产文件、`tests/test_correctness_runtime.py`、`tests/test_subworkflow.py`（累计新增 25 项回归测试）与实现报告；**未在审查环境独立重跑本地测试、CI 原始日志或历史性能基准**。实现方报告的验证证据如下：

| 环境 / 检查项 | 报告结果 |
| --- | --- |
| 首轮 / 补充修复前复现（`c34ed09` / `f48bff8`） | 首轮 16 failed / 3 passed；补充自挂载前缀碰撞 5 failed / 1 passed（全部精准复现） |
| [Core Cross-Platform Tests #52070666572](https://github.com/lilislight/autoagent-next/actions/runs/52070666572)（`5fde2e5`，Python 3.12） | Ubuntu / macOS Intel / Windows 三平台各 **924 passed**；Windows 5 轮计时回归各 **25 passed** |
| 实现方本地定向与全量（`5fde2e5`） | 新增 25 passed；SubWorkflow & Compiler 100 passed；Core 与 Workspace 各 **924 passed**（`-W error::RuntimeWarning`） |
| 实现方隔离包、静态检查与构建 | 隔离无 Pydantic 919 passed / 5 skipped，含 Pydantic 924 passed；Ruff lint / format（96 文件）/ `git diff --check`、sdist & wheel 构建全部通过 |

## 4. 集成授权

负责人授权将已验收 `core-dev`（`5fde2e5` 及本验收归档提交）合入 `main`，随后由 `agent-rebuild` 与 `host` 通过 `main` 单向同步，作为后续 `autoagent-host` 开发的统一 Core 基线。
