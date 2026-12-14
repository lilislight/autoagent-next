# Core Timing Correctness — 最终验收

## 1. 基线与结论

2026-12-14 负责人确认验收并授权合入 main、随后通过 main 同步 agent-rebuild 与 host。开发分支 core-dev。需求提交 `73909bf079d06056b00ef6c3fb646c60d5804c9b`；最终实现 `39592d1a81343cd89e3eaf6c136bd18272443a36`，报告提交 `2427e45b7dff3a5a4c557fbcb0c064045469901b`，生产源码树 `ce0bbb4cd11202c4ffc91ad71bb59602266cdf7b`、测试源码树 `5e81d7c14f26699f1b9abd9faf609f6144d8815f`。验收结论：通过；不另开功能 Phase，不继续扩大修复或优化范围。

依据：[专项需求](../requirements/CORE-TIMING-CORRECTNESS.md)、DEC-039、[实现及两轮 Review 补丁报告](../reports/REPORT-CORE-TIMING-CORRECTNESS.md)。

## 2. Review 结论

- C1：高精度 perf_counter_ns 统一实际耗时统计；允许真实零耗时，恢复计时有确定性累计验证，绝对 timestamp 仍使用 time_ns。
- C2：实际 deadline 不依赖 asyncio 唤醒；迟到 Output/Suspension 不提交，保留异常分类及 Retry/Attempt 累计预算。
- C3：提前唤醒重新等待实际期限，已到期不再开始后续 Stream 消费/规约，保留原 C2/C3 断言。
- Retry 与 Checkpoint：同域期限、保留顺序及 queue age，移除不必要时钟域转换；跨进程墙钟估算、离线预算排除、公开结构版本不变。
- R1：第一次补丁保护已确认到期后异步清理，第二次统一到 _close_stream 实际 aclose 入口；初始化异常/取消、未声明流处置、规约退出均调用同一保护。到期撤销尚未发出的本 Attempt Timeout，未到期仍可触发，已发取消与外部取消保持 asyncio 原生语义。普通业务超时、协议错误、native cancellation 对照覆盖；最终补丁四项回归基线 3 failed/1 passed、修复后全通过。实现方另报告清理完成后再 Retry 的完整 Workflow 验证。
- 无公开 API、依赖、执行模型、数据所有权或 Scheduler/Compiler 算法变更；未引入平台专用实现或通用时钟/取消框架。

## 3. 实际验证

Review 直接核对最终 [Core CI run 49277907860](https://github.com/lilislight/autoagent-next/actions/runs/49277907860) 三个 Job 原始日志，并核对 CI checkout `39592d1a81343cd89e3eaf6c136bd18272443a36` 与最新报告提交的生产及测试树一致。

| 环境 | 结果 |
| --- | --- |
| [Linux Python 3.12](https://github.com/lilislight/autoagent-next/actions/runs/49277907860/job/151612822361) | 845 passed |
| [macOS Intel Python 3.12](https://github.com/lilislight/autoagent-next/actions/runs/49277907860/job/151612822994) | 845 passed |
| [Windows Python 3.12](https://github.com/lilislight/autoagent-next/actions/runs/49277907860/job/151612822925) | 845 passed，五轮专项各 25 passed |

实现方报告最终 Timing 19 项、相关回归 442 项、本地 Core/workspace 各 845 passed、Ruff/相关 Python format/diff 通过；初版含 Pydantic isolated 837 passed，不含 832 passed/5 skipped，sdist/wheel 成功。最终两次清理补丁未重跑隔离构建或基准。Review 未独立运行完整 Core 测试，已直接审查生产源码及回归测试、核对远程 CI 原始证据。macOS Intel 通过，ARM 尚未验证本候选；SDK 集成 CI 待同步后确认。

## 4. 性能

Review 已核对初版两轮原始基准输出、事件计数一致；固定核普通 Chain/Map/Stream 各 Event Level 耗时 +0.1% 至 +4.6%，带 Timeout Stream +10.3% 至 +13.7%，短 Backoff Retry +13.2% 至 +23.3%，原生 Checkpoint 三步 −2.9% 至 +0.5%。接受正确性成本，未要求额外优化。最终两次清理补丁未重测，不能将初版数字表述为最终提交实测。

## 5. 集成授权

本次正式验收只确认 Core。负责人授权合并至 main，并以 main 为唯一同步来源分别合并到 agent-rebuild 与 host，保留各自开发成果；不将未验收的跨包代码带入 main，不删除分支。集成后的 SDK/Host 验证与各自验收独立记录。
