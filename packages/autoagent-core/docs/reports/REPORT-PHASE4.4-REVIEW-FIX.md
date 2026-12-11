# Phase 4.4 R1–R3 修复与复审报告

审查对象见 [PHASE4.4-REVIEW.md](../reviews/PHASE4.4-REVIEW.md)。复现基线是提交 `0a03f192dd129647a1bd521ec41c9212d45f31d6` 的生产源码树 `f1010105510569f769f63dd90ee07ec70bb3404a`。修复、测试和测量对应生产源码树 `7fec57128492bedb7adef97d837d7bbbc87944ca`。

## 复现与修复

使用同一组新增回归分别运行旧版和修复版。旧版出现 6 个预期失败，2 个对照通过。

| 问题 | 旧版复现 | 修复后复核 |
| --- | --- | --- |
| R1 | 直接输入和 InputMapping 产生的注册 list 子类均可运行和保存，Load 抛出 `invalid Map progress` | 恢复接受原 Map list 协议，保留 Codec 解码后的子类和业务值。框架 outputs 仍验证为普通 list，并检查槽位长度与进度。两种输入的聚合结果及 Entry 调用次数均与未卸载对照一致。 |
| R2 | Full Sink 同步响应第一次挂起。Slot 消费续体后，续体在暂停已准入时再次挂起，稳定 Paused 中保留 Runnable 提示而 pending 为空。旧版 Load 抛出 `inconsistent runnable Unit progress` | 恢复保留合法冗余提示及原顺序。仍拒绝需要准入而缺少 Runnable 的记录，并保留占用 Unit、重复提示及引用的原有校验。恢复与原地继续的调用日志和最终结果一致，Segment 顺序为 1、2、3，第二次挂起 ID 保持。 |
| R3 | Full→Off 和 Full→Basic 均在执行推进后保留了已消费的 Unit 计时和已完成的 Node 计时。另一个用例显示 Ready 项开始后仍驻存 | 开始、消费、结算及取消边界释放相应 parked timing。稀疏表按几何规模收缩。仍可准入工作的计时依据及两类 Event 序号保留；缺失的 queue 计时为空。再次加载 Full 时校验了真实 Segment、计时和序号，Event 清单无历史补发。 |

R3 的驻存断言在下一次 Checkpoint **之前**读取状态。每组初始有 160 条 Map Unit queue、1 条 peer Unit queue、2 条 Node timing。推进后仍有一个已接收响应待执行，另一个 Unit 保持未响应挂起。

| 降级后的稳定边界 | 旧版 Unit queue / Node timing | 修复后 Unit queue / Node timing |
| --- | ---: | ---: |
| Full→Off | 161 / 2 | 1 / 1 |
| Full→Basic | 161 / 2 | 1 / 1 |

另验证 Ready timing 在 Node 实际开始后由 1 条降为 0 条。Full→Basic→Full 的小规模 Map 验证了尚未领取 Unit 的公共排队起点能跨降级保留。定向驻存证据以活动对象和条目数为单位。

## 验证

| 验证 | 结果 |
| --- | --- |
| Checkpoint 定向套件 | 23 passed，含 8 个本次回归 |
| Core 全量 | 705 passed |
| 工作区全量 | 705 passed |
| 隔离 Core，无 Pydantic | 700 passed，5 个 Pydantic 用例跳过 |
| 隔离 Core，含 Pydantic | 705 passed |
| Ruff lint、Core Python 格式、Git diff check | 通过 |
| Core sdist、wheel | 构建成功 |

从仓库根运行，pytest 将 `RuntimeWarning` 提升为错误。

```sh
uv run --offline --locked --no-sync pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests/test_checkpoint.py
uv run --offline --locked --no-sync pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests
uv run --offline --locked --no-sync pytest -q -p no:cacheprovider -W error::RuntimeWarning
uv run --isolated --offline --no-dev --package autoagent-core --with pytest --with pytest-asyncio pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests
uv run --isolated --offline --no-dev --package autoagent-core --with pytest --with pytest-asyncio --with pydantic pytest -q -p no:cacheprovider -W error::RuntimeWarning packages/autoagent-core/tests
uv run --offline --locked --no-sync ruff check --no-cache .
uv run --offline --locked --no-sync ruff format --check --no-cache packages/autoagent-core/src packages/autoagent-core/tests
uv build --offline --package autoagent-core --out-dir /tmp/autoagent-phase44-review-build
git diff --check
```

## 普通执行性能

用 [Core Simplification v2 runner](../../benchmarks/core-simplification/run_simplification_bench_v2.py) 在同一台 Linux x86-64、Python 3.12.16 环境顺序测量旧版和修复版，每项预热一次、计时五次。旧版生产源码经 `git archive 0a03f19 packages/autoagent-core/src` 提取，运行时用 `PYTHONPATH` 指向归档的源码目录。33 项负载的业务摘要及 Runtime/User Event 数量逐项一致。普通执行中位数的逐负载相对变化如下。

| 配置 | 负载数 | 变化中位数 |
| --- | ---: | ---: |
| 全部 | 33 | +0.19% |
| Off | 17 | +0.23% |
| Basic | 2 | −1.19% |
| Standard | 3 | +0.04% |
| Full | 9 | +0.20% |
| User + Off | 1 | −1.36% |
| User + Standard | 1 | −2.03% |

进程峰值 RSS 为 142.04 → 141.94 MiB。两版在 2,000 轮普通驻存检查中均未留住已消费的业务对象，R3 的降级驻存由上节定向断言另行验证。 [基线原始数据](../../benchmarks/phase4.4-stable-checkpoint/review-baseline-0a03f19.json) · [修复版原始数据](../../benchmarks/phase4.4-stable-checkpoint/review-candidate-7fec571.json)

首轮 Off 标量 Chain 的中位数为 64.16 → 73.53 ms，修复版的五次样本跨 63.97–80.76 ms。用同一 2,000 Node 负载按修复版、基线、基线、修复版顺序复测，每组预热两次并计时十次。合并后各 20 个样本的中位数为 64.43 → 64.59 ms（+0.25%），首轮增幅未复现。普通执行的结果来自单机测量，本次复测范围包含受影响执行路径及驻存行为。 [复测脚本](../../benchmarks/phase4.4-stable-checkpoint/run_scalar_chain_recheck.py) · [第 1 组](../../benchmarks/phase4.4-stable-checkpoint/review-chain-1-candidate.json) · [第 2 组](../../benchmarks/phase4.4-stable-checkpoint/review-chain-2-baseline.json) · [第 3 组](../../benchmarks/phase4.4-stable-checkpoint/review-chain-3-baseline.json) · [第 4 组](../../benchmarks/phase4.4-stable-checkpoint/review-chain-4-candidate.json)

```sh
uv run --offline --locked --no-sync python packages/autoagent-core/benchmarks/core-simplification/run_simplification_bench_v2.py --label "<label>" --sha "<revision>" --src-tree "<source-tree>" --output "<new-output>.json"
uv run --offline --locked --no-sync python packages/autoagent-core/benchmarks/phase4.4-stable-checkpoint/run_scalar_chain_recheck.py --source-tree "<source-tree>" --output "<new-output>.json"
```

## 复审结论

逐项复查恢复校验、计时元数据的真实消费边界以及上述回归。R1–R3 均有旧版复现与修复后通过的证据，本次复审未发现新的阻塞问题。最终验收由负责人确认。
