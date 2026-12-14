# Phase 3.3 — 函数式 Tool Policy 最终验收

- 分支：`agent-rebuild`
- 日期：2026-12-14
- 实现基线：`7cc297e`；本次复审基线：`8ecf1ef2716e02dba8fcf9e1c1598837e6207fb5`
- 需求：[PHASE3.3.md](../requirements/PHASE3.3.md)、DESIGN §6.8、AD-007、AD-013
- 状态：**代码审查通过，负责人确认验收。**

## 结论

对比实现基线与当前分支，tools/ 生产源码及 test_tools_policy.py 均无变更。复核现有 Tool Protocol、FunctionTool、policy.py、公开导出和六组包内测试，符合正式需求：有效参数解析复用、独立可动态修改的 policies 列表、可选同步/异步 OperationResolver、原生 PolicyContext、按绑定顺序执行所有 Policy、deny > ask > allow 合并、最高优先级 reason 按序合并、仅全部未匹配才执行默认 Policy、无配置快路径、异常/取消传播；ainvoke 不隐式调用权限判断。无额外依赖、Core/Provider/Host 执行耦合、PreparedToolCall 或声明式规则引擎。

现有设计按整个工具调用求值，而非逐 Operation 自动授权；Default Policy 不参与已匹配决策。未来 FileTools 的复合资源规则必须明确处理全部 Operation，不能将单个资源的 allow 当成整个调用已授权。两次解析、审批后重新授权、资源变化和安全隔离边界仍由上层负责。本次不改变现有公共契约。

## 验证

[阶段报告](../reports/REPORT-PHASE3.3-POLICY.md) 记录原基线 Agent/隔离包各 46 passed、全量 724 passed、构建/lint/示例通过。[最新 FileTools 实现报告](../reports/REPORT-PHASE4.1-FILE-TOOLS.md) 记录最新生产代码基线 Agent/隔离包各 70 passed、workspace 896 passed、四个独立示例通过。原根目录临时跨包测试与 Core 示例已按 AD-013 删除；保留历史报告，不要求恢复，六组 Policy 包内测试未删改。当前复审为固定提交源码、测试内容、提交差异及报告核对，未独立执行完整 pytest/真实服务联调；不将报告结果表述为本轮实测。

## 后续

Phase 3.3 收口。下一步讨论 Phase 4.2（暂定）FileTools OperationResolver 与可复用 Rules，复用现有函数式 ToolPolicy，不预设通用声明式引擎或改变 evaluator。本次仅记录验收，不合并 main，不提交未确认的正式 Rules 契约。
