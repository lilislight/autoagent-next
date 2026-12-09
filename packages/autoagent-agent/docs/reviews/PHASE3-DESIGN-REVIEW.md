# Phase 3 — Tools 设计评审

- 日期：2026-12-09
- 评审对象：负责人连续讨论确认的 Phase 3 方案；Next agent @ 4e71f16e1751e3a82240b1ccf63da7795c1e97bd；V2 refactor @ 63a22a0bb1fbd63c7c5ce59cc05e3af4384bd81f。
- 结论：方向通过，负责人批准进入实现；非代码验收。正式契约以 [DESIGN](../DESIGN.md) 与 [PHASE3](../requirements/PHASE3.md) 为准。

## 1. 架构复审

Tool / ToolSet / Policy 各自有必要职责，原生依赖绑定和可替换策略引用支持应用运行中调整。V2 的参数准备、条件规则、多操作权限语义可保留，而不复制其 ToolContext、嵌套 ToolSet、审批与宿主耦合。输出模型从 MCP 风格双通道简化为已有 LLMContent；is_error 仅标识协议结果。同步执行与 Core 当前设计一致，取消不吞没。

## 2. 发现与处理

| 编号 | 发现 | 处理与状态 |
| --- | --- | --- |
| R1 | 仅装饰器绑定 Policy 无法为不同 Agent 实例配置权限 | 负责人要求动态绑定；实例引用可覆盖、替换与解除，声明式配置按不可变使用。需求已明确，待实现验证 |
| R2 | 权限检查与执行分别解析可能导致默认值、validator 和资源目标不同 | V2 execution.py::_prepare + toolset.py::_prepare/ainvoke 证明单次准备复用的可行方向。新版必须以真实公开 API 和计数型测试验证；具体最小数据结构不提前冻结。跨挂起/恢复授权留 Phase 4 |
| R3 | Operation 并非普遍可知，不能作为所有工具强制能力 | 负责人确认 optional；普通 MCP/自定义远程 Tool 用定义、参数、可信 context。多个 Operation 单独求值；具体资源安全由工具负责 |
| R4 | 旧 content 与 structured_content 的优先级导致模型仅收到前者，metadata/ToolOutput 过度包装 | 检查 Next openai_chat.py::_encode_tool_result、openai_responses.py::_encode_tool_result 后，负责人批准移除 ToolOutput 和 LLMToolResult 两字段、保留 is_error；只定向迁移相关 Provider 与测试 |

此外明确不引入 check_permission、ToolBusinessError 体系、强制线程切换或通用权限 Context。此前建议中的 ToolOutput 高级包装、ToolSet.ainvoke、Tool.check_permission、ApprovalMode、公开大型 PreparedToolCall 等不作为当前需求。

## 3. 后续能力适配与限制

- ReAct 的权限路由、ask 等待、工具结果聚合可在未来编排中组合；本阶段不实现 Agent workflow。
- Coding Agent 可用绑定方法和 Tool 自定义 Operation 支持资源级策略；不等价于文件/命令沙箱。
- MCP 可以使用远程 Schema 和独立执行实现，不强制使用 FunctionTool；未实现 MCP，不能宣称实际协议互通。
- 动态增删和策略调整支持 Agent App；已发布定义与实际工具身份、审批期间权限变化、资源重新确认由未来编排解决。
- 工具流式/进度、资源生命周期、应用侧 artifact 与原生远程结果完整回放不是当前功能。

## 4. 验证与交付要求

此次为静态设计评审，已阅读 V2 关键源码及规则测试、Next 已验收模型和 Provider 编码路径。未运行本阶段原型、测试或 benchmark，不声称性能或安全正确性已获实证。要求 Coding Agent 先以可执行组合 example 证明接口关系，再完善实现与回归，按需求 §7–9 交付。准确 V2 路径及方法见需求 §8；新设计优先于历史 V2，遇到真实冲突报告而非修改需求。

子阶段顺序、最小内部准备值、确切 API 与可选 YAML 便捷接口为实现选择，不应引入无必要框架。任何改变已批准公开语义的方案仍须负责人确认。
