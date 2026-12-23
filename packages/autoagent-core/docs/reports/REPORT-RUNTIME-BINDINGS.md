# Invocation Runtime Bindings 实现与验证报告

2026-12-23，`core-dev`。基线 `074bdb2`，实现与测试提交 `0cdc526`。依据[专项需求](../requirements/RUNTIME-BINDINGS.md)、DESIGN §7、§9、§11、§12.4 和 DEC-042，覆盖负责人确认的五项审查意见。待 Review 和负责人验收。

## 实现与数据所有权

- `Invocation(..., bindings=...)`、`load(..., bindings=...)` 和 `from_checkpoint(..., bindings=...)` 接受可选的仅限关键字参数。省略、None 及空映射复用一个空 MappingProxyType。其他输入必须是 Mapping 且所有键严格为 str。沿用初始 Context 的顶层映射检查，浅复制后包装为只读视图。保留空字符串键、显式 None 和原生对象身份。
- RuntimeState 持有驻存期绑定。恢复时先按原有契约校验和重建 Checkpoint，在发布新状态前完成新绑定的准备。失败不发布部分状态。每次恢复只使用本次提供的绑定。
- `RuntimeAPI.current().bindings` 与 `suspend()` 复用 Segment 身份和 Task 归属校验。API 实例不保存映射。原有 `execute_segment` 在 finally 中撤销当前 API，继续适用。现有 Slot 临时借用绑定视图，在退出时清空引用、解除 Task 归属并恢复 ContextVar。未修改 Executor，无需在每次 Segment 和 Chunk 传递新容器。
- `unload()` 和终态 `_finish()` 主动解除 RuntimeState 对绑定的引用，包括原生取消所产生的异常栈仍可能持有状态的情况。取消清理期间仍在合法执行的 Segment 可访问绑定。Core 不调用借用对象的资源关闭方法。
- 生产修改限于 `values.py`、`suspension.py`、`runtime/state.py`、`runtime/runtime.py`。未修改 Compiler、Scheduler、Observation、Checkpoint、Event、Watch、FailurePolicy 或依赖。Checkpoint 结构版本仍为 1。

## 可见性与独立 Invocation 隔离

实施前探针在同一 Task 直接驱动独立 Invocation 时，观察到内层 InputMapping、OutputBinding、Condition、node_output Mapper 和对应 Handler 可取得外层 API。现在独立 Invocation 在构造、run、pause、cancel、resume、respond、checkpoint、unload、load、from_checkpoint 的入口统一隔离外层 ContextVar。嵌套时保存 token、临时置空，在 finally 恢复，覆盖参数校验、事件初始化、整个驱动、控制与清理。没有外层访问状态时复用标准库 nullcontext，避免普通入口为隔离额外分配对象。

| 场景 | 验证结果 |
| --- | --- |
| 同 Task 内嵌套函数与 await | 当前 Segment 的 API 与绑定保持有效 |
| 并发复用同一 IR、Map、Loop、展开的 SubWorkflow | 每个 Invocation 使用自己的绑定，所属 Slot 共享同一只读视图 |
| 独立内层 Invocation | 内层 Operator 只见自身绑定，未传时为空。普通同步 Hook、非流式 Mapper 和事件交付不能借用外层 API |
| 流式 Segment | Generator、Reducer、chunk Mapper 与 chunk Handler 可读取同一视图，仍禁止 suspend，未逐 Chunk 切换权限 |
| 返回、异常、原生取消 | 外层 API 恢复，仍可访问绑定。控制和恢复后还可合法挂起外层 Operator |
| result 与 watch | 不遮蔽调用方 API，异步生成器在 yield 期间不改变外层权限 |
| 过期 API 和派生 Task | 访问被拒绝，持有旧 API 或继承上下文不延长绑定集合的生命周期 |

Core 不自动将绑定加入 Context、Result、Checkpoint、Watch 或两类 Event。回归覆盖 Full 级别 InvocationCreated 数据和 UserEvent 交付。主动返回已合法取得的绑定映射或把对象放进业务数据时，仍按普通原生引用处理。顶层只读不限制值对象自身行为，外部负责并发安全、资源关闭及主动保留引用的寿命。没有撤销已交付对象、递归扫描或追踪来源的机制。

## 本地验证

Linux x86_64，Python 3.12.16，uv 0.13.12。从仓库根目录执行。

| 检查 | 结果 |
| --- | --- |
| uv sync --all-packages | 成功 |
| Bindings、Suspension、Invocation、Stream、Checkpoint、Interaction、User Events | 269 通过，包含 23 项新增用例，RuntimeWarning 视为错误 |
| Core 与 Workspace 全量 | 各 887 通过 |
| 隔离 Core，仅附加 pytest、pytest-asyncio | 882 通过，5 项因未安装可选 pydantic 跳过，在完整环境均通过 |
| Ruff lint、Core src/tests format、git diff --check | 通过，格式检查覆盖 60 个文件 |
| uv build --package autoagent-core | sdist、wheel 构建成功 |

[专项测试](../../tests/test_bindings.py) 使用带原生锁的服务对象，覆盖 created、paused、suspended 的 Checkpoint 提取、两种恢复方式、新绑定和空绑定、非法映射与 Checkpoint 失败后的原子性。weakref 检查覆盖保留过期 API、Suspension、仍存活的派生 Task、终态 Invocation 与 Result、旧 Watch Result、卸载后保留 Checkpoint 和旧 Result。正常完成、业务失败、显式取消、原生取消均验证清理后释放。未对开发者主动保存的引用作回收承诺。

## 性能抽查

从 `074bdb2` 导出 Core 源码，在相同 uv 环境用独立进程切换基线和 `0cdc526`，核对基线模块路径。使用预编译单节点 IR，计入 Invocation 构造、运行和必要的恢复操作，关闭事件。以 perf_counter_ns 计时，每组 6 轮，丢弃首轮，计算后 5 轮单次平均耗时的中位数。基线和当前实现交替运行 3 组，表中取 3 组中位数，单位为每次 Invocation 微秒。

配置组传两个键，分别绑定整数 0 和一个外部对象。普通组执行整数加零；读取组将常量零换为 `RuntimeAPI.current().bindings["zero"]`。Map 对 32 个输入逐项执行，最大并发 4。多 Segment 组在 Entry 挂起一次，随后 resume 到 Continuation，两段各读一次。同步 Stream 生成 300 个整数并保留最后一项，读取组每次 yield 都重新查询。

| 负载（每轮次数） | 基线 | 未配置 | 仅配置 | 配置并读取 | 未配置相对基线 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 普通执行（1000） | 51.24 | 52.02 | 53.44 | 55.26 | +1.5% |
| Map（150） | 91.65 | 89.85 | 92.88 | 117.15 | −2.0% |
| 两个 Segment（350） | 92.42 | 94.15 | 94.86 | 97.54 | +1.9% |
| Stream（180） | 281.90 | 289.69 | 291.81 | 392.53 | +2.8% |

本机抽查中未配置路径没有明显退化。主动高频读取有可测成本，Stream 每次执行主动查询 300 次比仅配置多约 101 微秒。两者间的差额包含主动调用、归属校验与映射查找。源码检查确认没有逐 Node、Unit、Segment 或 Chunk 的绑定复制和遍历，没有新增 Task 或后台服务。以上为小规模对照，受调度噪声影响，未覆盖跨平台性能、峰值内存或完整历史基准。

## 三平台 CI 与构建产物

[实现提交的 Core Cross-Platform Tests #51406417784](https://github.com/lilislight/autoagent-next/actions/runs/51406417784) 全部成功。Python 3.12 下 [Ubuntu](https://github.com/lilislight/autoagent-next/actions/runs/51406417784/job/158838908537)、[Windows](https://github.com/lilislight/autoagent-next/actions/runs/51406417784/job/158838908296)、[macOS Intel](https://github.com/lilislight/autoagent-next/actions/runs/51406417784/job/158838907751) 各 887 项通过。Windows 另执行既定计时回归 5 轮，每轮 25 项通过。

独立环境安装本地 wheel 后，检查了 Invocation 构造、load 和 from_checkpoint 的 bindings 参数均仅限关键字且默认值为 None。单节点 Operator 成功通过 RuntimeAPI 读取绑定，返回预期输出，业务 Context 仍为空。
