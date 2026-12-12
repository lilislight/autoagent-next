# Core External Interface Checkpoint Input Slot 复审修复

## 基线与范围

- 分支 `core-external-interface`，基线提交 `6e26bae72d24770dc779e72abeab4d98cf2e1a62`，基线 Core `src` tree `ec05c7d30edd9eec011702876da0b17705e85dca`。
- 验证环境为 Linux `7.0.0-44-generic` x86_64、CPython 3.12.16、uv 0.13.12。
- 依据 DEC-038 和 [Core External Interface §2–3](../requirements/CORE-EXTERNAL-INTERFACE.md)，Core 校验并重建自身的 Checkpoint 结构，保持业务对象的原生引用和管理操作的原子性。

## R1 与 R2 复现结果

通过公开 API 建立 created、paused 或 suspended 的 Invocation，再从其 `checkpoint()` 返回值删除一个框架 Input 字段或一个 Map Input Slot。使用 `InvocationStarted` 或 `OperatorCallFailed` 等同步事件确定暂停位置。等待响应的用例在恢复后调用 `respond()`，已接受响应的用例在保存前调用。异步运行有测试超时。

| 问题与恢复位置 | 用例数 | 基线实际行为 | 修复后 |
| --- | ---: | --- | --- |
| R1，尚未准入的 Map Unit | 1 | 接受缺槽，准入时 Entry 缺少必需位置参数并报 `TypeError` | 恢复时报 `CheckpointError`，指出 Map Slot |
| R1，Map Retry 已排队或待到期，或响应前后仍可 Retry 的 Continuation | 4 | 接受缺槽，后续 Retry 的 Entry 因缺少参数报 `TypeError` | 恢复时报 `CheckpointError`，指出 Map Slot |
| R1，等待或已接受响应的 Map Stream Continuation | 2 | 接受缺槽并完成，Reducer 的固定输入变成 `None` | 恢复时报 `CheckpointError`，指出 Map Slot |
| R2，单参数结构入口处于 created 或首次 ready，输入为对象或显式 `None` | 4 | 接受缺少顶层 `input` 的 Checkpoint，后续 Entry 调用因缺少参数报 `TypeError` | 恢复时报 `CheckpointError`，指出 Invocation Input |
| R2，普通 Node Retry 已排队或待到期，或响应前后仍可 Retry 的 Continuation | 4 | 接受缺少 Node `input` 的 Checkpoint，后续 Retry 的 Entry 因缺少参数报 `TypeError` | 恢复时报 `CheckpointError`，指出 Node Input |
| R2，等待或已接受响应的普通 Node Stream Continuation | 2 | 接受缺槽并完成，Reducer 的固定输入变成 `None` | 恢复时报 `CheckpointError`，指出 Node Input |

最终回归用例在基线源码上得到 17 个预期失败，均显示 `DID NOT RAISE CheckpointError`，13 个合法对照通过。另用聚合 Map 的既有用例确认，删除整个聚合 Input 在基线上已报 `CheckpointError`，两个参数组均通过该断言。回归用例保留在 [test_checkpoint_input.py](../../tests/test_checkpoint_input.py) 和 [test_checkpoint.py](../../tests/test_checkpoint.py)。

## 修复与合法状态

- [checkpoint.py](../../src/autoagent/core/runtime/checkpoint.py) 根据创建状态和结构入口的首次 ready 记录判断顶层 `input` 是否仍会被消费。单参数入口即使省略构造时的 `input`，也会将其归一化为 `None` 并保存该字段。零参数入口和已经准备过的入口可以没有顶层 `input`。
- [checkpoint.py](../../src/autoagent/core/runtime/checkpoint.py) 检查无聚合 Map 从 `next_index` 到 `size` 的未准入索引，以及仍会读取固定输入的已准入 Unit。待执行 Entry 和 Retry 需要输入。等待响应和已接受响应的 Continuation 按已有规则判断，Stream 或仍有 Retry 预算时需要保留输入。聚合 Map 沿用整份 Input 列表的长度校验。
- [state.py](../../src/autoagent/core/runtime/state.py) 提取已有的 Suspension Input 保留条件供恢复校验与 [runtime.py](../../src/autoagent/core/runtime/runtime.py) 共用。Input 仍在原来的时机释放。已完成的 Map 槽、非 Stream 且没有剩余 Retry 的 Continuation 槽可以缺省，即使 `remaining` 仍大于零。零参数 Entry、Retry 和 Stream Continuation 的合法缺省也继续通过。
- 恢复按字段和索引是否存在判断，保留显式 `None` 与业务对象身份。对同对象 `load()` 和新对象 `from_checkpoint()` 的负例均有覆盖。同对象恢复失败后仍处于 unloaded 状态，随后可加载原 Checkpoint 并完成。

## 验证

以下命令从仓库根目录运行。基线复现将基线 Core `src` 用 `git archive` 提取到临时目录，通过 `PYTHONPATH` 使用其源码，并核对导入路径。

```bash
pkg=packages/autoagent-core
tests=(-q -p no:cacheprovider -W error::RuntimeWarning)
base=$(mktemp -d)
git archive 6e26bae "$pkg/src" | tar -x -C "$base"
PYTHONPATH="$base/$pkg/src" uv run --offline --locked --no-sync pytest "${tests[@]}" "$pkg/tests/test_checkpoint_input.py"
PYTHONPATH="$base/$pkg/src" uv run --offline --locked --no-sync pytest "${tests[@]}" "$pkg/tests/test_checkpoint.py::test_checkpoint_preserves_native_map_input_subclass"
uv run --offline --locked --no-sync pytest "${tests[@]}" "$pkg/tests/test_checkpoint_input.py"
uv run --offline --locked --no-sync pytest "${tests[@]}" "$pkg/tests/"test_{checkpoint_input,checkpoint,stream,correctness_scheduler,correctness_runtime}.py
uv run --offline --locked --no-sync pytest "${tests[@]}" "$pkg/tests"
uv run --offline --locked --no-sync pytest "${tests[@]}"
uv run --offline --locked --isolated --package autoagent-core --no-default-groups --with pytest --with pytest-asyncio pytest "${tests[@]}" "$pkg/tests"
uv run --offline --locked --isolated --package autoagent-core --no-default-groups --with pytest --with pytest-asyncio --with 'pydantic>=2.11,<3' pytest "${tests[@]}" "$pkg/tests"
uv run --offline --locked --no-sync ruff check .
uv run --offline --locked --no-sync ruff format --check "$pkg/src/autoagent/core/runtime/"{checkpoint,runtime,state}.py "$pkg/tests/"test_checkpoint{,_input}.py
uv run --offline --locked --no-sync ruff format --check .
uv build --offline --package autoagent-core --out-dir "$(mktemp -d)"
git diff --check
```

| 验证 | 实际结果 |
| --- | --- |
| 基线定向回归、聚合 Map 对照 | 17 个预期失败、13 个通过；聚合 Map 另有 2 个通过 |
| 修复后定向回归 | 30 个通过 |
| Checkpoint、Stream、Scheduler 和 Runtime 相关回归 | 160 个通过 |
| Core 全量、Workspace 全量 | 各 826 个通过 |
| Core 隔离，无 Pydantic | 821 个通过，5 个可选类型用例跳过 |
| Core 隔离，加入 Pydantic | 826 个通过 |
| Ruff、变更文件格式、diff 检查 | 通过 |
| Workspace 格式检查 | 9 份既有 DESIGN、需求及审查 Markdown 的代码块提示需格式化，139 个文件通过 |
| Core 构建 | sdist、wheel 均生成成功 |

## 限制

本次验证覆盖框架记录缺少必要 Input 的情况。对仍存在的业务值，Core 按原生对象契约交由业务代码消费。Checkpoint 结构和版本沿用既有定义。本次新增检查发生在恢复阶段，新增的 Map Slot 扫描范围为未准入区间，未重新测量性能。R1、R2 的已复现场景未发现需要负责人决定的新语义。
