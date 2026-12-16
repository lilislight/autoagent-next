# SubWorkflow Group Metadata — 最终验收

## 1. 基线与结论

2026-12-16 负责人确认正式验收并授权合入 main，随后经 main 同步 agent-rebuild 与 host。开发分支 core-dev。需求提交 `eb9619ea25d6fed88bd9f62545d2ae83969f92a4`，实现提交 `5ab5e526f7ce3aa94a4fabc80033b233934e86c0`，最终测试修复与 CI 提交 `236e43539316335db66f0d0e96a9ce4f23f512fa`，报告提交 `6a68a30314027310d187919cd10e98088d007d9e`。生产源码树 `f2686f505c4c0d10b48267f7f568a564131fc7b3`，测试源码树 `9f8b2427acf19d64be6e160a876f47e13fd8956e`。验收通过，不新增功能 Phase，不扩大修复范围。

依据：[维护需求](../requirements/SUBWORKFLOW-GROUP-METADATA.md)、DESIGN §4.3.1、DEC-040、[实现报告与 Review 后续证据](../reports/REPORT-SUBWORKFLOW-GROUP-METADATA.md)。

## 2. 功能与范围审查

- 公开 frozen/slots WorkflowGroupIR 仅含六个约定字段；WorkflowIR.groups 追加在原 init 字段之后、默认空 tuple，旧位置参数及普通图编译快路径保留。
- Group ID 使用实际 placement 路径的逐段字符长度前缀编码，例如 1:a1:b 与 3:a/b 无歧义；同一 IR 内唯一，不依赖对象地址，不改变现有 Node/Edge/Loop ID。根普通 Node 无所属 Group。
- 展开时携带 (Node, owner group ID)，每层既有入口可达性裁剪同步保留或删除节点及归属。根据最终保留实例收集直接成员，逆序补齐有效父链，按声明顺序输出。覆盖裁剪后 ID 被另一 placement 或根普通 Node 复用的情况，保留仅有后代的 Group，移除无实际节点的整棵子树。
- 单层、重复引用、深层嵌套、特殊字符、显式边界、其他可达 Exit 保留、子 Workflow ID/Version 原值描述与重复编译确定性均有测试；既有冲突及边界检查不变。
- 生产修改限 Compiler/IR 与导出，Runtime/Scheduler/Executor/Event/Checkpoint 未改；编译结果共享，无每 Invocation Group 复制或索引，无新增依赖。子版本不参与恢复身份。

## 3. Windows CI 后续问题关闭

初次 [CI 49809485679](https://github.com/lilislight/autoagent-next/actions/runs/49809485679) Linux/macOS Intel 各 851 passed；Windows 850 passed/1 failed，失败为已有 test_stream.py 的 test_sync_and_async_stream_parity_with_a_chunk_mapper[timeout-timeout-async]，不是 Group 测试。该测试与基线一致；10 ms Timeout 与 20 ms asyncio.sleep 假定实际已经到期。原失败日志没有实际耗时证据。

实现方在 Linux 受控 15.625 ms 循环时钟实验中复现提前唤醒，20 ms sleep 实际 7.342 ms，Invocation 7.624 ms 正常完成；超过 12 ms 对照均正确失败且不执行 finish。支持测试前提错误的解释，不将模拟结果冒充原 Windows 精确现场。

`236e43539316335db66f0d0e96a9ce4f23f512fa` 仅将异步超时输入改为等待不设置的 asyncio.Event，由既有 Timeout 取消；保留超时阶段、禁止 finish、清理、迭代次数、Event 与三种模式对照，其他测试继续覆盖迟到耗尽及吞取消。未修改 Runtime、Group 生产代码或 CI 配置。Review 认可最小修复，问题关闭。

## 4. 验证及性能

Review 直接核对 [最终 CI 49810993783](https://github.com/lilislight/autoagent-next/actions/runs/49810993783) 三个 Job 原始日志与 checkout，确认最终报告提交和 CI 生产/测试树一致，且 Group 生产树自首次 Review 未变。

| 验证 | 结果 |
| --- | --- |
| [Linux Python 3.12](https://github.com/lilislight/autoagent-next/actions/runs/49810993783/job/153467698820) | 851 passed |
| [macOS Intel Python 3.12](https://github.com/lilislight/autoagent-next/actions/runs/49810993783/job/153467699254) | 851 passed |
| [Windows Python 3.12](https://github.com/lilislight/autoagent-next/actions/runs/49810993783/job/153467698323) | 851 passed；既有 Timing 专项五轮各 25 passed |
| 实现方最终本地报告 | 101 定向、Core/Workspace 各 851 passed，lint/Python format/diff 通过 |
| 初版隔离与构建（生产树不变） | 846 passed/5 skipped（可选 Pydantic），sdist/wheel 成功 |

Windows 五轮专项不含本次改动用例，该用例在三平台全量覆盖；原有 9 份只读 Markdown format 差异保留。Review 未独立运行完整测试、受控复现或微基准。macOS ARM 与合并后 Agent/Host 集成另行验证。

实现方本机同环境编译微基准（基线→候选）：普通叶子 24.9→25.1 μs、100 并列 placement 806.7→927.5 μs、1001 层嵌套 3873.4→6587.9 μs。完整路径字符串在深单链中总字符量平方增长，极端深度开销已披露；当前实现保持迭代式，不增加运行热路径处理。接受本次编译成本，不要求无关优化；未测峰值内存或重跑完整 Runtime Benchmark。

## 5. 集成授权

负责人授权本次 Core 合 main 并由 host、agent-rebuild 通过 main 同步，保留各自独立开发成果。Host 的 Group Metadata Core 依赖在同步后满足，可在其既定 Registry/Metadata 实施阶段直接消费 WorkflowIR.groups；不另行批准 Host 数据模型、存储、Schema、UI 或生产实现范围变更。Invocation Context 输出是独立未确认需求，不在本次验收内。
