# SubWorkflow Group Metadata 实现报告

2026-12-16，`core-dev`，基线 `eb9619e`。依据[专项需求](../requirements/SUBWORKFLOW-GROUP-METADATA.md)、DESIGN §4.3、§4.3.1 和 DEC-040。已完成本地实现与验证，待 Review 和负责人验收。

## 编译结果与归属

- `autoagent.core.compiler` 与 `autoagent.core` 均导出 frozen、slots 的 `WorkflowGroupIR`。在 `WorkflowIR` 原有构造字段之后追加 `groups: tuple[WorkflowGroupIR, ...] = ()`。无 SubWorkflow 时仍跳过展开。
- 每段 placement 路径编码为十进制字符数、冒号和原始 ID，依次连接。读取长度即可确定每段边界，原文中的 slash、引号、数字、冒号及 Unicode 字符均可保留。路径 `("a", "b")` 与 `("a/b",)` 分别得到 `1:a1:b` 和 `3:a/b`。身份仅在所属 IR 内使用，与 Node ID 分开。
- 进入 Frame 时按声明顺序登记路径 ID、直接父 ID 和 placement。每个普通 Node 与其直接所属 Group ID 成对传递，根节点的归属为 None。原有逐层入口可达性筛选同时裁掉节点与归属。Exit 只决定外接端点，其他可达出口仍在图中。
- 按保留节点的顺序收集直接成员，逆序遍历 placement 补齐有效父链，再按原顺序输出有成员或有效后代的 Group。每项保存 `id`、`parent_group_id`、原始 `label`、引用定义的 `workflow_id` 和 `workflow_version`、直接成员 `node_ids`。子定义描述值直接保留，未增加校验或转换。编译临时数据不进入运行期。
- 生产改动限于 Compiler、IR 与公开导出。原有冲突检查、端点解析、Node/Edge/Loop ID、Hook 局部身份与执行路径保持原样。源码检查确认 Runtime 未读取或复制 Group，两个并发 Invocation 持有同一 IR 并得到各自预期输出。Checkpoint 仍使用根 Workflow 身份，更换子定义 ID 和版本后的等价图可加载原 Checkpoint。

## 代表性结果

无边图中，`a` 选择 `keep`，内部 `b/x` 被裁剪。根层另一个 placement `a/b` 引用含 `x` 的叶子图，输出如下。

| Group ID | 父 ID | label | 直接成员 |
| --- | --- | --- | --- |
| `1:a` | None | `a` | `a/keep` |
| `3:a/b` | None | `a/b` | `a/b/x` |

将第二个 placement 换成普通 Node `a/b/x` 后，最终两个 Node ID 不变，仅输出第一行。两种情况都没有 `1:a1:b`。

另一例中，外层入口直接连接 `kept/inner/end`。最终 `box` 直接拥有 `box/begin`、`box/finish`，`kept` 的成员为空，子 Group `inner` 仅有 `box/kept/inner/end`。同级不可达的 `removed` 及其子树全部消失。

## 本地验证

Linux x86_64，Python 3.12.16，使用 uv 从仓库根目录执行。

| 项目 | 结果 |
| --- | --- |
| test_subworkflow.py、test_compiler.py | 86 通过，覆盖重复引用、特殊路径、深层展开、裁剪复用、实际冲突、Loop、Hook、Event 与恢复 |
| Core 全量及 Workspace 全量 | 各 851 通过 |
| 隔离 Core，仅附加 pytest 和 pytest-asyncio | 846 通过，5 项因未安装可选 pydantic 跳过，已在全量环境通过 |
| uv build --package autoagent-core | sdist、wheel 成功。单独安装 wheel 验证两个导出及子定义 None ID、整数 0 版本原值保留 |
| Ruff lint 与 Python format | 全仓 lint 通过，排除 Markdown 后 95 个文件格式通过 |
| 全仓 Ruff format | 9 份既有 Markdown 的代码块需格式化，均位于只读 DESIGN、requirements、reviews，未修改 |
| git diff --check | 通过 |

## 编译成本与限制

本地用 timeit 做小规模抽查。同一环境下分别测量基线和本次实现，预建 Workflow 并预热一次，重复调用同一 Compiler 的 compile，取 5 轮单次平均耗时的中位数。叶子为单个整数恒等 Operator 节点，无边。宽图重复引用同一叶子，深图每层仅含一个名为 box 的 placement。

| 输入 | 每轮次数 | 基线 μs | 本次 μs |
| --- | ---: | ---: | ---: |
| 普通叶子 | 2000 | 24.9 | 25.1 |
| 并列 100 个 placement | 100 | 806.7 | 927.5 |
| 嵌套 1001 层 | 10 | 3873.4 | 6587.9 |

增量来自路径字符串、归属传递和只读结果构造。每个 Group 保存完整路径，固定段长的单链中路径总字符数随深度呈平方增长。展开与父链处理仍为迭代式。数据仅反映本机编译抽查，未测峰值内存或完整 Runtime Benchmark，未验证远端三平台 CI。
