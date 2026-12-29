# Host Phase 2 进程内运行时正式验收

2026-12-29 经负责人确认，正式验收通过。分支 `host`，验收基线 [30c2e5a](https://github.com/lilislight/autoagent-next/commit/30c2e5a85b5cbdb6b21d2be6f534935c86e7227b)。

依据 [Phase 2 需求](../requirements/PHASE2.md)、[DESIGN §8](../DESIGN.md#8-host-运行时托管phase-2-已确认契约) 与 [HD-013](../DECISIONS.md)。

## 验收范围

| 范围 | 结论 |
| --- | --- |
| 启停、单 Loop 归属、初始批次回滚、版本解析与 bindings | 通过 |
| submit 复用未完成的后台 Task，wait 隔离取消、传播结果和异常 | 通过 |
| 前台执行与审批由 Core 裁决，运行中可提交响应 | 通过 |
| 轻量查询、原生结果、Watch 回收及关闭、时间戳 | 通过 |
| 关闭时清理排队任务、等待前后台驱动及 Operator 收尾 | 通过 |

## 审查与复验

- [首轮审查](PHASE2-REVIEW.md)与[修复报告](../reports/REPORT-PHASE2-FIX.md)记录 R1–R5。按 HD-013 [改为 submit/wait](../reports/REPORT-PHASE2-SUBMIT.md)，移除 launch 和后台受理推断。
- [R6/R7 修复报告](../reports/REPORT-PHASE2-FIX-R6-R7.md)对应 `44081ed`。最终提交仅加强 R6 测试，已对照验证旧实现 `1dc1cb2` 失败、修复后通过。
- 独立复验核对了 Core 与 Host 源码、Host 测试共 42 个 Python 文件，忽略文件末尾空白后与固定提交一致。Host 严格警告测试 46 项通过，所取 Host Python 文件 Ruff 检查和格式检查通过。
- 上述修复报告记录 Host 隔离测试 46 项、Workspace 933 项通过及 Host 构建成功。最终测试修订后未独立重跑整个 Workspace、隔离构建或跨平台 CI。全仓格式检查仍有报告列出的 10 份既有 Core Markdown 差异。

## 边界与后续

submit 返回仅表示提交或复用，控制操作可能先于后台 run 抵达 Core。前台控制尝试被拒绝也可能刷新 updated_at。关闭时保留现有排队协程识别方式。

本次验收覆盖进程内执行。Phase 3 进入数据模型、Codec、MemoryStorage 与恢复设计讨论。数据库、事件管线仍属后续阶段。本次不涉及合并 main。
