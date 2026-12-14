# Phase 4.1 — FileTools 最终验收

- 分支：`agent-rebuild`
- 日期：2026-12-14
- 最终代码基线：`755521627b8ead7c1d17e7b14ceafe378abb3489`
- 需求：[PHASE4.1.md](../requirements/PHASE4.1.md)、AD-009–013
- 状态：**代码审查通过，负责人确认验收。**

## 审查结论

首次过度复杂实现已撤回，历史代码与审查保留于 agent-rebuild-filetools-first-attempt。当前重新实现保留七个独立 FunctionTool、workspace 路径基准、FileChange 同步回调、原子 Write/Edit、有界读取/搜索、链接和管理操作、Provider 多模态工具结果映射。FileTools 不依赖 Core Runtime、Host、Session 或 Policy；没有新增 Service、Backend、ToolGroup 或其他执行抽象。直接复用 V2 成熟算法和 Python 标准库（fnmatchcase、io、difflib、shutil、tempfile 等），新增依赖仅 regex/pathspec，不依赖外部 CLI 或宿主机专用第三方库。

Built-in 源码按实现报告为 1728 行，较撤回版 4271 行减少约 59.5%。原生字符串快路径、惰性多编辑合并和有界 Diff 避免旧实现的主要资源开销问题。AD-013 已清理根目录 Agent 临时跨包测试与 Core Workflow 示例，保留包内测试及四个独立示例；不再要求基础组件构造临时 Workflow。

## 最终问题复验

- F1：纯 CRLF/CR 的 LF 输入转换、混合换行原文区间映射，保留原字节/BOM、原文重叠/歧义校验与 no-op；LF 原生快路径保留。
- F2：显式搜索被祖先 Gitignore 忽略的目录，解除对应根排除效力，保留适用的其他规则；最后补充以 / 结尾且无 ps_d 分组的 pathspec 子树正则（build/**、**/build/**），修复深层显式根遗漏。新增测试覆盖 Glob/Grep、局部规则、否定及全局通配符。Review Agent 在本地 CPython 3.13.5、pathspec 1.1.1 上复现最新 _explicit_root_spec 的匹配逻辑，检查显式 build、build/nested、继承文件排除、日志否定规则、深层同名目录和 * + !kept.py，全部符合预期。该实验不是完整工具端到端测试。
- F3：无法可靠生成标准 Unified Diff 的 bare CR 文本明确省略并标记截断；普通 LF/CRLF 保留标准 LF 行界及无尾换行标记。
- 最后一次修复仅增加 3 行生产源码，修复三个独立示例的 Ruff 格式；无新增依赖、架构或根目录集成测试。

## 验证证据及限制

[实现报告](../reports/REPORT-PHASE4.1-FILE-TOOLS.md) 记录 Linux x86_64 / CPython 3.12.16：FileTools 24 passed，Agent 包及隔离包分别 70 passed，workspace 896 passed；Ruff lint、全部 100 个 Python 文件格式、git diff --check、四个独立示例通过。上一轮构建及代表性性能复测通过（密集双项编辑约 325 ms、峰值约 1.54 MB；Read/Grep 峰值基本不变）；最后小修未重新执行构建/benchmark，不能将旧结果描述为最新提交重跑。Windows/macOS、实际 Windows junction、真实 Provider API 未实机验证。全仓 Markdown 既有格式问题不作为本阶段 Python 验收阻塞。

Review Agent 已核对固定提交差异、修改源码、回归测试与报告，执行上述独立 pathspec 最小实验；本地 git ls-remote 仍因 GitHub DNS 无法解析失败，未独立 checkout/运行完整 pytest、构建或示例。验收依据实际源码审查、实现报告及负责人确认，而非声称独立全平台测试通过。

## 后续

Phase 4.1 收口，不再扩大 FileTools 范围或为罕见边界进行无止境重构。按 ROADMAP 下一步讨论 Rule Policy、FileTools OperationResolver 与 workspace/递归资源权限的实际边界；之后按需规划其他 Built-in Tools（优先考虑 Shell/进程），独立 Environment 仍暂缓。此验收不预设 Rule Policy 的具体契约，不改变 Phase 3.3 已审查待负责人正式验收的状态，不合并 main。
