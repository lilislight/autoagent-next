# Phase 4.1.2 第三轮审查

2026-12-31 · [e94c0f3](https://github.com/lilislight/autoagent-next/commit/e94c0f3cf80b1f385643b7fe4d6c461394643adf)。对照 [第二轮审查 R5](PHASE4.1.2-REVIEW-R2.md)。R5 复验通过，未发现新的阻塞问题。建议进入正式验收，本文不变更验收状态。

## 结果

- 保存未完成时，wait 在让出控制权前取得本轮 _DriveOutcome。保存信号、边界结果、原始异常及 traceback 随同一轮传递。下一次 submit 不能改变已有等待者取得的结果。无待保存结果时仍沿用空闲 wait 语义。
- 分别阻塞 paused 和 completed 的写入。早期和迟到的第一轮等待者均返回 paused，第二轮等待者在自己的保存放行后返回 completed。挂起回复后再提交的回归也通过。
- 第一轮完成、持久化仍阻塞时再次提交，仅第二轮等待者收到 InvocationControlError。保留等待方取消隔离、异常重抛与临时引用清理的检查。
- 旧 keys_snapshot 已移除。原 R1–R4 回归均通过。

## 本轮实测

复用 Python 3.12.16 的 uv 工作区，同步本次提交变动的 Python 文件。Host 严格警告测试 105 通过，连同 Agent 数据验证共 107 通过。Core 926 通过。Host Ruff 检查和格式检查通过。

独立探针以两节点阻塞工作流和可控 MemoryStorage 交替执行两种 R5 场景，第一轮存储阻塞期间额外取消一个并行等待者。默认任务工厂与 asyncio.eager_task_factory 各跑 100 轮，共 200 轮通过。未复跑完整工作区、隔离安装和构建。
