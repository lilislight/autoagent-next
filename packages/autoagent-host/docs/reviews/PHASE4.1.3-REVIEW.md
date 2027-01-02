# Phase 4.1.3 首轮审查

2027-01-02 · [9f9bedc](https://github.com/lilislight/autoagent-next/commit/9f9bedcc171f88bb93e38cc3c99b6daf4321f715)。对照 [4.1.3 需求](../requirements/PHASE4.1.3.md) 和 [4.1.2 的查询与取消约定](../requirements/PHASE4.1.2.md)。三项均通过独立用例复现，建议修复后复审。

## R1 · P1 · 完整边界写入失败后，局部回复会拼出不存在的历史状态

[respond](https://github.com/lilislight/autoagent-next/blob/9f9bedcc171f88bb93e38cc3c99b6daf4321f715/packages/autoagent-host/src/autoagent/host/host.py#L1573-L1603)、[有序保存](https://github.com/lilislight/autoagent-next/blob/9f9bedcc171f88bb93e38cc3c99b6daf4321f715/packages/autoagent-host/src/autoagent/host/host.py#L1762-L1780)。使用本阶段测试的 _ControllableStorage 与 _make_two_branch_suspend_workflow。

1. 正常创建，令第一次 update_invocation 失败，run 已进入 suspended，历史仍是 created、版本 0。
2. 恢复存储写入，respond 回复两个请求之一。执行普通 unload 后查询详情。
3. 实测历史为 created、suspension_count=1、progress_version=2、last_save_error=None。该状态从未在 Core 出现。现有测试第 1373 行已注意到旧行被更新，但只断言禁止保存新快照，未验证卸载后的历史数据。

修复目标是维持同一记录内部的状态、挂起请求、业务字段和版本一致。建议在局部更新排到执行时确认其依赖的完整边界已成功保存。捕获该次回复所属的边界版本，不能用稍后可能推进的实时版本代替。若缺失，保留上一次完整历史与驻留错误，继续拒绝显式保存及保存并卸载，直到下一次完整边界成功。不要回滚已接受回复、禁止普通卸载或自动重试业务执行。

补测上一次历史为 created 和 suspended 两种情况，核对进度、挂起 ID、状态和输出。覆盖完整写入尚未结束就收到回复的成功与失败路径，以及后续完整更新恢复一致性。未成功写入进度的可见性限制仍按需求 §4 处理。

## R2 · P2 · 详情查询跨卸载后访问旧实例

[get_invocation](https://github.com/lilislight/autoagent-next/blob/9f9bedcc171f88bb93e38cc3c99b6daf4321f715/packages/autoagent-host/src/autoagent/host/host.py#L1872-L1900)。用同一辅助工作流运行到挂起并保存快照。设置 Storage.get_invocation 的 entered/release 两道门，启动 get_invocation(key, include_data=True)，等查询阻塞后执行 unload。分别验证直接放行、同 ID 重新 load 后放行。

两种情况都抛出 InvocationControlError("Cannot read the result of an unloaded invocation.")。紧接着重查均正常，resident 分别为 False、True。原因是 await 后只复核了 Host 状态，仍向旧 entry 读取结果。

读取后重新解析当前驻留项，若已卸载则使用历史投影，若同 ID 已重新加载则使用新实例。检查从纯历史发起读取、等待期间恢复的对称路径。不得掩盖真实存储读取异常，不要为查询锁住执行或管理操作。

## R3 · P2 · 卸载与暂停等待者取消交错时原生取消被覆盖

[_execute_boundary_op](https://github.com/lilislight/autoagent-next/blob/9f9bedcc171f88bb93e38cc3c99b6daf4321f715/packages/autoagent-host/src/autoagent/host/host.py#L1646-L1668)。无 Storage，使用 test_host.py 的 _gated_workflow(start, go)。以下时序连续三次复现。

```python
await host.submit(key)
await start.wait()
pausing = asyncio.create_task(host.pause(key))
await asyncio.sleep(0)
go.set()
while (await host.get_result(key)).state.status != "paused":
    await asyncio.sleep(0)
assert pausing.cancel()
await host.unload(key)
await pausing
```

预期最后一步传播 CancelledError。实测异常分支再次读取已卸载的 Core result，抛出与 R2 相同的 InvocationControlError。无需存储即可触发。

旧等待者只应处理自己加入的驱动。若原会话已完成边界处理或该 entry 已被移除，保留原始异常及取消语义，避免读取已释放的运行状态。补测同 ID 立即重新加载，不重复保存、不改变新实例进度。不能简单跳过所有取消路径中的新终态保存。测试使用有界超时。

## 实测范围

复用 uv 工作区，同步该提交全部变更的 Python 文件。Host 严格警告测试 113 通过，含 Agent 数据验证合计 115 通过。Core 926 通过。Host Ruff 检查和格式检查通过。未复跑隔离安装、完整工作区及构建。仅提交审查文档，未改动实现或验收状态。
