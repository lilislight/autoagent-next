# Phase 4.1.2 第二轮审查

2026-12-31 · [fb30f2c](https://github.com/lilislight/autoagent-next/commit/fb30f2ce5a115658fcc23fc45eb64341d60e9511)。依据 [Phase 4.1.2](../requirements/PHASE4.1.2.md) 和 [上一轮审查](PHASE4.1.2-REVIEW.md)。原 R1–R4 的复现路径均已通过。本轮发现 R5，建议修复后再验收。

## R5 · P1 · wait 跨轮读取了下一次提交的结果或错误

[host.py 1046–1056](https://github.com/lilislight/autoagent-next/blob/fb30f2ce5a115658fcc23fc45eb64341d60e9511/packages/autoagent-host/src/autoagent/host/host.py#L1046-L1056)。后台驱动已结束且边界写入尚未完成时，wait 进入 task is None 分支。它只在 await 前取得上一次保存信号，恢复后从可变 entry 读取异常与当前 Core 结果。期间下一轮 submit 可以合法开始。调用方因此可能拿到另一轮的执行结果，甚至尚未等待该轮写入。

### 已复现的正常执行路径

使用 test_host.py 的 _gated_workflow 和 test_host_invocations_phase4_1_2.py 的 _ControllableStorage，以独立 Event 阻塞 paused 和 completed 两次更新。全部操作通过 Host 公开接口完成。

1. submit 后等第一节点进入。启动一个早期 wait，然后发起 pause 并放行节点。
2. 等 Storage 收到 paused 更新，保持阻塞。此时摘要为 paused、后台驱动已结束。再启动一个 wait，让它进入等待第一次保存的分支。
3. 再次 submit，等待 Core 到达 completed。此时仅放行第一轮更新，等第二轮写入进入阻塞。
4. 实测 pause 和早期 wait 返回 paused，后启动但在第二次提交之前已等待第一轮保存的 wait 返回 completed，此时查询 Storage 仍为 paused。放行第二次保存后，第二轮 wait 正常返回 completed。

另一路径：第一轮正常 completed，阻塞其保存。启动 wait 后再次 submit，Core 拒绝新驱动，放行首次保存。此前已经等待成功结果的调用方也错误收到第二轮 InvocationControlError。

### 修复及回归要求

- 当 wait 确实需要等待某次未完成的后台边界保存时，让该次返回值或原始异常与对应完成信号保持一致。暂停与挂起应沿用 Core 发布的本轮边界结果，不能缓存随后会变化的 live view。等待结束后不得重读下一轮的共享结果或错误。
- 保留无待保存任务时的空闲 wait 语义、合法再次提交、原始异常与 traceback、等待者取消隔离。不要用禁止下一轮 submit、锁住整个执行过程或永久保存所有历史结果规避问题。
- 补充上述两条回归。正常路径下，第一轮两个等待者均应返回 paused，第二轮等待者须等其自己的保存尝试结束。错误路径下，仅第二轮等待者收到拒绝错误。保留原 R1–R4 用例。

## 复验范围

Python 3.12.16，复用已有 uv 工作区，同步本轮变更的 Python 文件。Host 严格警告测试 103 通过，连同跨包 Agent 数据验证 105 通过，Core 926 通过，Host Ruff 通过。未重跑隔离安装、全工作区与构建。

- R1 直接复跑暂停后立即取消，写入序列为 paused → cancelled，最终历史与驻留一致。
- R2 首次存储读取时插入 a，得到 a、b、c 各一次且均可运行。并发关闭返回 HostStateError。100 项完全重叠、每页 5 项，首屏读取 1 次，全部 20 次。
- R3 测试异常文本不再出现在日志与公开错误摘要。
- R4 保存任务工厂拒绝创建时保留执行成功，不再触发未等待协程警告。

可选清理：registry.py 的 keys_snapshot 已无生产调用，测试仍依赖它做 monkeypatch。可删除该方法并改用可观察的分页回归，避免专为断言保留死代码。
