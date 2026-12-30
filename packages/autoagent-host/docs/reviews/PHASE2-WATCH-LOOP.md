# Phase 2 后续审查 — Watch 跨事件循环关闭

2026-12-30 · 基线 `host@8621da8` · 已复现，未修复。独立维护项，不改变 Phase 2 验收结果，不属于 Phase 3。

## 已确认的行为

在所属事件循环中启动 Host、创建 Invocation 并取得 watch 首项，保持下一次 `anext` 正在等待。在另一个事件循环执行 `watcher.aclose()`，观察到 `RuntimeError: aclose(): asynchronous generator is already running`，此时 `watcher._closed` 已变为 True。

[host.py](../../src/autoagent/host/host.py) 中 `_HostWatch.aclose` 在检查所属循环前已修改订阅状态并移除 Host 跟踪，随后使用调用方循环操作原有任务。错误文本可能因调度不同而变化。

## 建议回归验证

后续修复时在修改活动订阅前校验循环归属。跨循环调用应报告 HostStateError 且不影响原订阅。回到所属循环后应能继续观察并正常关闭。保留重复关闭和外部取消的既有行为。

## 待验证风险

另两条审查意见涉及关闭期间意外异常是否跳过剩余任务收尾，以及调用方取消后后台关闭异常是否无人检索。尚未通过故障注入确认，本记录不将其列为已复现缺陷。
