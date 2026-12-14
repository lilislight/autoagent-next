# Core Timing Correctness — 跨平台定向修复

## 1. 范围与证据

负责人于 2026-12-14 确认：只使用能够保证功能正确性的最简单修复方案。不新设 Phase、不全面重构。开发分支 core-dev，基线 `eca12dd941381ff78f6e52a8b0f382b7534ce904`，Core src tree `95dd3d50c355d5ee1d1e04a58f5539b1317d8c5f`，tests tree `9083c9022e7de806323593adf665fb76ca06e602`，与 Agent 审查提交 `59593388fa25340dbc31c3b857ee0dfc2ad3d1fe` 的 Core 一致。

依据 Agent [PHASE4.2-REVIEW §6.2](https://github.com/lilislight/autoagent-next/blob/59593388fa25340dbc31c3b857ee0dfc2ad3d1fe/packages/autoagent-agent/docs/reviews/PHASE4.2-REVIEW.md)、实现报告、[首轮 CI](https://github.com/lilislight/autoagent-next/actions/runs/49245429187)、[第二轮 Windows 原始 Job](https://github.com/lilislight/autoagent-next/actions/runs/49245841179/job/151503414047)、[第三轮 CI](https://github.com/lilislight/autoagent-next/actions/runs/49246285931)。已核对三轮 Windows 原始日志：C1 三轮出现，C2 第二轮，C3 首轮；Linux/macOS 三轮成功。第二、三轮 Windows Agent 84 passed/1 skipped、五个示例通过，Core 分别 824/2 failed、825/1 failed。Windows CPython 3.12.10。未独立运行 Windows Core；具体失败瞬间没有时钟采样。以下区分已观察失败、源码机制和待验证风险。

## 2. 必须修复

- C1：tests/test_subworkflow.py:784，恢复后 elapsed_ns == 0。_event_recording.py、runtime/runtime.py、runtime/checkpoint.py、runtime/state.py、executor/node.py 的实际耗时采用 monotonic_ns，在 CPython 3.12 Windows 使用 GetTickCount64，精度不足。统一使用 perf_counter_ns（Windows QPC）；绝对 Event timestamp、Checkpoint wall time 保持 time_ns。真实零耗时合法，修正严格 >0 的非契约断言，保留计时存在性/非负性及确定性累计与恢复验证，禁止伪造耗时。
- C2：tests/test_execution.py:641，同步 Operator 10ms 左右，5ms timeout，却 completed。executor/unit.py:112–146 使用 loop.time 判断 deadline，且同步代码阻塞 timer 执行，低精度读数可能尚未变化。使用高精度单调 deadline 判定实际经过时间，无论 timer 是否执行均拒绝迟到 Output 或 Suspension，并按原 UnitTimeoutError/RetryPolicy 结算；不执行后续 Binding/路由。保留原同步直接执行方式，不增加线程池。
- C3：tests/test_stream.py:292，吞掉 Timeout CancelledError 后仍调用 reducer.finish，最终 failed 不能掩盖副作用。executor/unit.py:178–180、266–308 的内部检查只读 loop.time，未与 timeout 触发状态一致；CPython asyncio base_events.py 的定时回调允许提前进入 ready 队列。统一 Stream 与外层的实际 deadline 判定；已确认超时后不再调用后续业务 Mapper/Reducer 或拉取数据，仍正确 close/aclose。保留原失败断言与调用顺序断言。

参考 CPython [3.12.10 pytime.c](https://github.com/python/cpython/blob/v3.12.10/Python/pytime.c#L1055)、[base_events.py](https://github.com/python/cpython/blob/v3.12.10/Lib/asyncio/base_events.py#L1966)、[timeouts.py](https://github.com/python/cpython/blob/v3.12.10/Lib/asyncio/timeouts.py#L97)。C2/C3 是实际执行正确性问题，不是简单修改测试或升级 Python 即可解决。

## 3. 最小设计约束

- 实际耗时和期限使用 perf_counter_ns，优先直接使用标准库；asyncio 等待只作唤醒，不能作为实际 deadline 的唯一判定。只在确认实际到期后触发 Core 自己的 timeout cancellation；提前唤醒重新等待剩余时间，避免粗粒度时钟下忙循环；延迟唤醒、同步阻塞返回后仍必须拒绝迟到结果。优先保留 asyncio.timeout 的取消管理（例如 timeout(None) 配合到期确认、公开 reschedule）；具体最小实现由 Coding Agent 选择，不固定伪代码、不依赖私有 asyncio API，不自行吞/重置 native cancellation。定时器在所有退出路径正确清理；无策略路径不新建 timer/task。
- Retry 同样以实际高精度期限决定准入；检查 runtime/runtime.py:640–646、801–833、1067–1084、runtime/state.py:174–180。可统一 Retry heap 的期限为纳秒，消除 retry_clock 和不再必要的 loop/monotonic 转换；只改变计时表示与等待，不改变 scheduler、Retry 顺序、容量、固定输入或策略。CallTrace/Checkpoint 的相关 queue 时间统一至同一时钟域。不得把不同 clock 的绝对值混算。
- 保持 DESIGN §6.5、§12.2、§12.4：Attempt 跨 Segment 累计实际执行预算，外部挂起/稳定暂停/调度/Backoff 不消耗预算，Retry 开启完整新预算；事件开销和既有计时边界不变。保留普通业务 TimeoutError、迟到普通业务异常、契约错误、Core 缺陷和 native cancellation 原分类及优先级。未定义冲突先报告。
- Checkpoint 公开结构/版本、budget 秒数、相对时间字段、墙钟回拨/前跳语义、Event 序号/elapsed/queue/overhead 均不改变；不持久化本地时钟原点。保留到期 Retry 的相对顺序与已具备资格的 queue age；不因恢复而消耗 Attempt budget。核对采样边界，只有确认存在错误才进行最小调整。
- 对 Stream initial、pull、chunk mapper、add、finish 边界按实际消费语义检查期限；仅修复已确认会在到期后开始后续业务操作的路径，避免冗余检查及无 Timeout 时的实际时钟读取。清理必须执行；不承诺撤销已发生的外部副作用。额外外部取消或其他疑似缺陷若涉及未确认语义，单独报告，不扩大修复。
- 不改公开 API、数据所有权、Event Handler、Scheduler/Compiler 算法，不增加 ClockProvider、平台专用分支/依赖、全局 asyncio 策略修改、虚拟时钟生产 API、线程池、通用定时框架、Timeout 最小值。时间表示不必为了形式统一而修改不相关字段；保留合法极短配置及零耗时。

## 4. 验证与交付

先建立最小确定性回归（测试内 monkeypatch/可控唤醒即可，无生产注入层），保留三个原 CI 用例及真实平台运行。覆盖：相同低精度 loop 读数但高精度期限已到、提前 timer 唤醒不得取消/提前 Retry、迟到及吞取消的结果与 Stream finish、必要清理、正常及时返回、业务 TimeoutError/契约/外部取消、Retry 新预算与顺序、挂起/恢复剩余 budget、Checkpoint elapsed/queue 与墙钟前跳回拨、Event Off 无额外事件计时。更新现有 monkeypatch/计时测试至新时钟域，不削弱有效断言。对于其他疑似路径先复现再修复。

按 AGENTS.md 运行定向和 Core/workspace 全量、隔离环境（含/不含 Pydantic）、ruff check/相关 Python format、build、diff check。性能验证比例适当：同环境对照现有 Chain/Map/Stream Off 与 Event 模式、带 Timeout 的 Stream/Retry、相关原生 Checkpoint，记录实际业务结果与事件计数；不新建性能框架，不覆盖历史数据。

允许在 core-dev 增加最小 Core-only GitHub Actions 三平台验证，Python 3.12、uv sync --locked --all-packages、Core tests、必要的时钟诊断与定向重复；push 到 core-dev 触发。不要合入 agent-rebuild 或修改 Agent/Host；不重复建设完整 SDK 工作流，最终 SDK CI 随 Agent 集成统一。必须查看实际 Linux/macOS/Windows Job 结果，Windows 多轮定向验证无失败；若 CI 无权限或环境受限如实记录，不能宣称验证通过。禁止平台 skip/xfail、单纯增大 Timeout、提高 Python 最低版本或放宽 C2/C3 断言。

报告：docs/reports/REPORT-CORE-TIMING-CORRECTNESS.md，记录基线复现、实现最小范围、各平台实际 CI 链接和结果、性能与限制。Coding Agent 不修改 DESIGN、DECISIONS、ROADMAP、requirements、reviews 或 AGENTS.md。提交 core-dev，等待复审及负责人验收；不自行合并 main。Core 验收后另经授权合 main，Agent 仅通过 main 同步并复跑现有 SDK CI。
