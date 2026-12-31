# Phase 4.1.2 审查及 4.1.1 R1 复验

2026-12-31 · 基线 [dcdc511](https://github.com/lilislight/autoagent-next/commit/dcdc51113de64dc74cdca6215d43d0c63caee9f9)。依据 [4.1.1](../requirements/PHASE4.1.1.md) 与 [4.1.2](../requirements/PHASE4.1.2.md)。建议暂缓验收。以下四项均已在本地复现。

[4.1.1 原 R1](PHASE4.1.1-REVIEW.md) 的重复扫描已修复。100 个工作流全重叠、每页 5 项，首屏查询由 20 次降至 1 次，全部 20 页由 210 次降至 20 次。保留该性能要求。下文 R2 另行处理并发变更。

## R1 · P1 · 旧边界等待者覆盖新终态

[host.py 1077–1142](https://github.com/lilislight/autoagent-next/blob/dcdc51113de64dc74cdca6215d43d0c63caee9f9/packages/autoagent-host/src/autoagent/host/host.py#L1077-L1142) 仅用 last_boundary_result 的身份去重。当另一个操作先到达新边界，迟到的旧结果再次被视为新边界。串行写入只能保证入队顺序。

复现用两节点串行 Workflow，第一节点发出 started 信号后等待 release，第二节点做简单计算。复用测试中的可控 MemoryStorage，另一个协程只调用公开 Host API。

```python
async def cancel_on_pause():
    while True:
        await asyncio.sleep(0)
        if (await host.get_result(key)).state.status == "paused":
            await host.cancel(key)
            return

observer = asyncio.create_task(cancel_on_pause())
await host.submit(key)
await started.wait()
pausing = asyncio.create_task(host.pause(key))
await asyncio.sleep(0)
release.set()
await asyncio.gather(pausing, observer)
```

在退出 Host 前读取底层记录。连续三次均收到 paused → cancelled → paused，Core 为 cancelled，历史为 paused。关闭时重新写终态可能掩盖错误。

修复要求：将一次驱动与对应边界保存信号关联，参与同次驱动的等待者只能等待原信号。允许无驱动的独立 pause/cancel 产生新边界。不要仅比较状态或为每个实例永久保留全部结果。断言恰好两次更新、最终历史 cancelled、退出时不再补写。保留连续同状态边界、前台和后台、取消等待者等覆盖。

## R2 · P2 · 跨 await 使用可变索引导致列表重复或异常

[host.py 674–743](https://github.com/lilislight/autoagent-next/blob/dcdc51113de64dc74cdca6215d43d0c63caee9f9/packages/autoagent-host/src/autoagent/host/host.py#L674-L743) 与 [registry.py 170–186](https://github.com/lilislight/autoagent-next/blob/dcdc51113de64dc74cdca6215d43d0c63caee9f9/packages/autoagent-host/src/autoagent/host/registry.py#L170-L186)。本地迭代器保存下标，等待历史查询时注册表可以变化。

初始注册 b、c，首个 Storage.list_workflows 读取前阻塞，此时注册 a 再放行。实测返回 a(False)、b(True)、b(True)、c(False)。即使允许并发新增项下页才可见，也不能重复 b 或把原本可执行的 c 降为历史。若阻塞期间改为关闭 Host，恢复迭代抛出 IndexError。

使用稳定键推进或在变更时安全地重新定位。关闭后应遵守 Host 生命周期契约。同步检查 [Invocation 列表](https://github.com/lilislight/autoagent-next/blob/dcdc51113de64dc74cdca6215d43d0c63caee9f9/packages/autoagent-host/src/autoagent/host/host.py#L1286-L1466) 的同类下标路径。回归覆盖查询期间插入、关闭、同键去重及原 R1 读页上限，避免全量复制。

## R3 · P1 · 保存异常中的业务载荷进入日志和详情

[host.py 77–88](https://github.com/lilislight/autoagent-next/blob/dcdc51113de64dc74cdca6215d43d0c63caee9f9/packages/autoagent-host/src/autoagent/host/host.py#L77-L88)、[1183–1209](https://github.com/lilislight/autoagent-next/blob/dcdc51113de64dc74cdca6215d43d0c63caee9f9/packages/autoagent-host/src/autoagent/host/host.py#L1183-L1209)。让 Storage.update_invocation 抛出 ValueError("user_input=SECRET_123")，模拟后端把用户数据带入错误文本。日志和 get_invocation(key).last_save_error.message 均包含该测试标记。截断及合并空白无法保证安全摘要。

默认使用受控的操作、阶段和错误类型生成摘要，不回显任意异常原文、SQL 参数、载荷或 traceback。修改现有直接断言自定义异常原文的测试。用 Codec 和 Storage 两种失败验证日志正文、结构化字段和公开详情均无测试标记，并保留后续成功清除规则。

## R4 · P2 · 保存任务创建失败掩盖 Core 结果

[host.py 1144–1180](https://github.com/lilislight/autoagent-next/blob/dcdc51113de64dc74cdca6215d43d0c63caee9f9/packages/autoagent-host/src/autoagent/host/host.py#L1144-L1180)。用事件循环任务工厂仅对 _run_ordered_save 协程拒绝创建并抛 RuntimeError，其余任务正常创建。实测 get_result 为 completed，前台 run 却抛出该 RuntimeError，同时产生 coroutine was never awaited 告警。

处理任务创建失败并释放未调度协程，按保存失败规则记录，保留业务返回、已接受回复或原始 Core 异常。不要破坏之前的保存顺序和错误可见性。测试中恢复任务工厂，严格检查无未等待协程警告，覆盖前后台成功和原始异常。

## 验证记录

在已有 uv 工作区同步上述提交变更的 Python 文件。Python 3.12.16，Host 严格警告测试 98 通过，连同跨包 Agent 数据测试 100 通过，Core 926 通过，Host Ruff 检查通过。上述独立探针暴露了现有测试未覆盖的情况。未复跑完整 Workspace、隔离安装、构建或真实数据库。此次仅审查，不改变需求或实现。
