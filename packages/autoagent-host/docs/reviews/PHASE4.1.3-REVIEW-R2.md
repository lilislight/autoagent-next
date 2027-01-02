# Phase 4.1.3 第二轮审查

2027-01-02 · [b15308f](https://github.com/lilislight/autoagent-next/commit/b15308f8e745d2e6da775c8434dbfeb3d257ff8b)。[首轮 R1–R3](PHASE4.1.3-REVIEW.md) 的原始场景已通过。建议补齐以下异常路径后复验。

## R4 · P2 · 共享失败边界的等待者提前抛错

[host.py 1654–1671](https://github.com/lilislight/autoagent-next/blob/b15308f8e745d2e6da775c8434dbfeb3d257ff8b/packages/autoagent-host/src/autoagent/host/host.py#L1654-L1671) 在 target_session.captured 为真时直接重抛。captured 只说明已有调用方开始处理边界，保存可能仍未完成。参见 [4.1.2 §3](../requirements/PHASE4.1.2.md) 的同轮等待约定。

1. 使用单个异步节点，进入时通知 started，等 release 后返回。用 4.1.3 测试的可控存储阻塞 update_invocation。
2. 沿用 test_host.py 中的故障注入方式，在测试内临时让 Core _settle_slot 抛 RuntimeError。启动前台 run，等节点进入，发起 pause 并让其加入当前驱动，随后放行节点。
3. 等到存储开始写入 failed，保持阻塞并让事件循环运行数轮。连续三次实测 run 仍在等待，pause 已抛出 RuntimeError，历史仍是 created。放行后两者均传播原始错误，最终历史为 failed。正常业务错误返回 failed 结果不属于本问题。

修复应区分等待者自身被取消与 Core 共享边界抛错。旧实例已移除或替换时不再读取其 result；仍在等待同轮异常的调用方应复用原 session.done，等待保存尝试完成后传播原始错误，不重复捕获或写入。保留外部取消及时传播与 R3 的隔离行为。不得通过修改 Core 规避。

回归应在阻塞时断言两方都未结束，放行后验证原异常、单次更新和版本只增加一次。另测取消单个等待者不取消共有保存。用有界超时并在 finally 中解除阻塞。

## 验证记录

直接复跑上轮独立用例。R1 历史保持 created、挂起数 0、版本 0。R2 卸载及同 ID 重载分别返回 resident=False 和 True。R3 得到原始 CancelledError。已检查补充测试与既有 4.1.2 测试的调整。

复用 uv 工作区并同步本次变更的 Python 文件。Host 严格警告测试 116 通过，含 Agent 跨包验证共 118 通过，Core 926 通过，Host Ruff 和格式检查通过。未复跑完整工作区、隔离安装或构建。仅记录审查意见。
