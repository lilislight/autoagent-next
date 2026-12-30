# DEC-043 User Event 逐事件持久化声明验收

2026-12-30 · `core-dev` · 实现 [cf0d79b](https://github.com/lilislight/autoagent-next/commit/cf0d79b49b363e41dd5a0640de3853b93d7265c4) · 按负责人授权审查通过，正式验收。

依据[需求](../requirements/USER-EVENT-PERSISTENCE.md)与[实施报告](../reports/REPORT-USER-EVENT-PERSISTENCE.md)。两个公开类型追加 persist，默认为 True。Recorder 在编号前严格校验 bool，非法声明隔离且不占号。临时事件保留实时交付和编号。流式增量、同名事件逐条切换、异常隔离和 Checkpoint 恢复序号均通过回归。原生 data 与 RuntimeEvent 契约不变。

独立验证使用 Linux、Python 3.12 和 uv，在固定提交的源码快照上执行。Core 926 项通过（RuntimeWarning 视为错误），Core 源码及测试 Ruff 检查通过。另以新 Core 配合 host 分支 72f234a 跑 Host 严格警告测试，46 项通过。隔离环境与构建结果见实施报告，未独立执行跨平台 CI 或 Agent 全量测试。

范围仅含声明与交付。Host 跳过临时事件的历史写入留待事件管线接入，未验收数据库持久化行为。同步更正 DESIGN §12.3 的旧表述。
