# Core Correctness Fix — 最终审查与验收

## 1. 基线与结论

负责人于 2026-12-11 确认验收。审查提交 `7991ba763ab4295236dd814b66b577375e104695`，源码提交 `d4d6da8d9347cac83779e0827a66c98ec0ed2638`，生产源码树 `5bf9bb9b298e30db39e9fcfa7d454edab0098d16`。对照 [维护需求](../requirements/CORE-CORRECTNESS-FIX.md)、DEC-036、[原始审查](CORE-FULL-MODULE-REVIEW.md)、[复现报告](../reports/REPORT-CORE-FULL-MODULE-REPRODUCTION.md) 与 [修复报告](../reports/REPORT-CORE-CORRECTNESS-FIX.md)。

十项已确认缺陷 R1、R2、R3、R8、R9、R10b、R11、R14a、R14b、R15 均有对应源码修复与正式回归。R4 保持现有 Scope 归属语义，12 组策略/拓扑/真假出口组合已验证；R7、R13 保持现状，其他未确认缺陷及可选优化不扩展。未发现阻塞验收的新问题。

## 2. 关键修复与边界

- R1/R2：同深度优先失败 Scope 结算，以实际已准入工作判断独立兄弟；不添加图结构限制。R3：复用 loop_failed_entries，空集合表示已结算失败入口，防止同一逻辑依赖复活；合法健康 Scope 切换保留，父 Scope 关闭释放记录，普通成功路径无额外历史。
- R4：按现有 FailurePolicy，首个失败后 fail_fast/continue_running_node 停止剩余出边与新准入；continue_running_branch 保留父 Scope 独立直接边的 True/False，实际失败 Scope 的出口仍按边界失败传播。负责人接受现有行为。
- R8/R9/R10b：停驻 Resume 在外部通知前取得唯一 drive，原子批次验证与重入控制保留；无 loop 控制错误统一；真实业务异常不因已捕获取消而被吞掉。
- R11/R14a/R14b/R15：partial 底层执行协议识别，按流类型关闭，区分 Python 初始化业务错误与迭代协议拒绝，保持明确 Hook 契约错误不被 Timeout 重分类。原生 C 层初始化 TypeError 无额外 Python 帧时仍可能归 operator_contract；保留该已披露限制，不扩大探测或签名约束。
- R3 Checkpoint：resident、原对象 Load、新对象、跨进程，Paused/Suspended 均有回归。新空集合记录旧 reader 不接受；旧 checkpoint 若已丢失失败事实则无法自动补回。接受该跨源码版本限制，不承诺自动迁移；JSON 格式版本与已验收恢复边界不变。

## 3. 验证与性能

实现方报告新增 77 项回归，基线 47 failed/30 passed，候选 77 passed；定向 416 passed，Core/workspace 810 passed，隔离无 Pydantic 805 passed/5 skipped、含 Pydantic 810 passed。Lint、11 个相关 Python 文件 format、diff check、sdist/wheel 构建通过；全仓 format 有既有 Markdown 差异。Review 已核对全部生产差异、关键测试及八份原始基准，未独立执行测试。

重新计算 33 项普通基准首轮耗时变化中位数 -0.7602%、Off -0.6326%；反序复测 +0.4846%、Off +0.6117%。两轮业务摘要与两类 Event 数量全部一致。复测最慢 Retry/Suspend/Respond Off +2.4004%、Loop 2k Off +2.2404%；扇出首轮 +6.04% 未在复测重现。RSS 首轮 142.12→142.14 MiB，复测 142.04→142.13 MiB。2,000 轮驻存均无历史业务对象存活、176,766 B 最终跟踪驻存。Checkpoint Map 100/5k 的 JSON 大小及跟踪驻存一致，反序复测 100 checkpoint/load 1.193/1.756→1.177/1.742 ms，5k 93.066/118.497→94.687/118.294 ms。无需要阻塞验收的明显退化。[原始数据](../../benchmarks/core-correctness-fix/)。

## 4. 后续

本次仅更新验收与 R4 澄清文档，不改生产源码、测试、报告或基准，不合并或删除分支。Core 仍处于稳定维护，Examples 暂不补充，其他延期能力不启动。建议将本轮已验收 Core 同步至 main 及 Agent 分支并验证集成，随后继续 Agent 模块开发；分支操作另经负责人授权。
