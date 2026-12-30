# Host Phase 3 首轮审查与修复要求

审查基线 [host · c851594](https://github.com/lilislight/autoagent-next/commit/c851594cd97fa5916cd6d3f956e9afe411572245) · 设计基线 [PHASE3.md](../requirements/PHASE3.md) 与 [HD-015、HD-016](../DECISIONS.md)

**结论：暂缓验收。** 两项 P1 影响 Checkpoint 恢复，三项 P2 影响历史编码与展示。五项均已在基线复现。本轮未发现需要调整 Record 或 Storage 公开契约的问题。

## 1. 修复范围

以 `src/autoagent/host/codec.py` 和 Host 测试为主。先加入能在基线复现的回归测试，再修复。保留现有单一 Codec、strict、显式目标类型、可信类型准入与局部降级语义。不得通过更改 Core、Agent、限制合法输入、关闭校验或删除原测试规避问题。无需改造 Storage、接入 Host 生命周期或处理 Phase 2 Watch。

## 2. P1-01 · JSON 键顺序改变后共享引用失效

[引用写入](https://github.com/lilislight/autoagent-next/blob/c851594cd97fa5916cd6d3f956e9afe411572245/packages/autoagent-host/src/autoagent/host/codec.py#L571-L578) · [引用解析](https://github.com/lilislight/autoagent-next/blob/c851594cd97fa5916cd6d3f956e9afe411572245/packages/autoagent-host/src/autoagent/host/codec.py#L909-L916)

创建真实 Core Invocation，Context 使用以下值。先定义 z，再定义 a，确保排序后引用先于定义出现。

```python
history = []
context = {"z": history, "a": history}
# inv 已使用上述 context 创建
encoded = codec.encode(inv.checkpoint(), strict=True)
data = json.loads(json.dumps(encoded, sort_keys=True))
restored = codec.decode(data)
```

基线未排序时通过，排序后在 context.a 报 `Unresolved reference id 1`。当前解码只能找到遍历过程中已经构造的实例。JSON 对象键顺序不应影响引用关系。

**修复要求**

- 支持定义先出现和引用先出现。可先索引定义，再按需恢复并缓存，同一 ID 只构造一次。保留信任检查，不能为了扫描定义提前执行业务构造逻辑。
- 区分尚未解析、解析中和已完成。重复定义、缺失定义及不支持的循环应抛出可定位的 CodecError。禁止将无法解析的引用替换为 None 或独立副本。
- 回归覆盖正常顺序、排序及嵌套对象。真实快照经 JSON 和 MemoryStorage 往返后，用 Core 恢复。断言两个字段满足 `is`，修改其中一个后另一个可见。保留挂起恢复与驻留执行对照测试。

## 3. P1-02 · 模型重建会静默改变已保存状态

[Pydantic 与 dataclass 恢复](https://github.com/lilislight/autoagent-next/blob/c851594cd97fa5916cd6d3f956e9afe411572245/packages/autoagent-host/src/autoagent/host/codec.py#L1079-L1167)

使用模块顶层定义的受信任测试类，确保测试走到模型恢复逻辑。以下案例均经过严格编码。

| 复现条件 | 保存前 | 基线恢复后 |
| --- | --- | --- |
| Pydantic 字段 validator 对 n 加一，初始传入 1 | 2 | 3 |
| dataclass 的 __post_init__ 对 n 加一，初始传入 1 | 2 | 3 |
| Pydantic 字段 a 默认 0，构造时省略，调用 model_dump(exclude_unset=True) | `{}` | `{"a": 0}` |

基线重新执行 model_validate 或构造函数，且将所有字段当作显式传入。即使没有共享容器也会出现偏差。

**修复要求**

- 区分普通 JSON 按指定类型创建对象与严格快照恢复。前者保留正常验证和初始化。后者以编码时的已完成状态为准，不能静默再次转换字段。不能无条件跳过校验或靠重复执行有副作用的构造函数来探测安全性。
- 保留受支持 Pydantic 模型的字段值与显式设置字段集合。分别断言省略默认值和显式传入相同默认值时的 `model_fields_set`、`model_dump(exclude_unset=True)`。保留原共享引用测试。
- 对自定义转换和初始化用例，可靠恢复原状态或在无法保证保真时给出包含路径和类型的 CodecError。编码时已知不可恢复的结构应在写入前拒绝。不得笼统拒绝常用模型、带校验器的模型或全部 dataclass。
- 增加严格 JSON 往返及重复恢复用例，验证不会逐次累加。保留显式目标类型与未授权类型拒绝测试。报告支持边界及无法恢复的具体结构。

## 4. P2-01 · 降级对象重复出现时引用悬空

[引用登记](https://github.com/lilislight/autoagent-next/blob/c851594cd97fa5916cd6d3f956e9afe411572245/packages/autoagent-host/src/autoagent/host/codec.py#L571-L578) · [导出失败降级](https://github.com/lilislight/autoagent-next/blob/c851594cd97fa5916cd6d3f956e9afe411572245/packages/autoagent-host/src/autoagent/host/codec.py#L707-L717)

同一对象的 `to_dict()` 抛出 ValueError。执行 `codec.json_view(codec.encode([obj, obj]))`，基线报 `Unresolved reference id 1 in json_view`。首次降级值未提供已登记的 ID，第二处却引用该 ID。

- 仅向实际存在的引用定义发出引用。可重复输出降级标记，或为降级定义提供完整的引用处理。
- 覆盖导出抛错与返回非映射两种情况。在列表及不同字典字段中重复放入同一对象并混入正常值。JSON 往返后展示应保留两处降级信息和正常值，解码不得遇到悬空引用。严格模式仍应拒绝无法恢复的值。

## 5. P2-02 · 构造字典路径时调用业务 Key 的 repr

[预扫描](https://github.com/lilislight/autoagent-next/blob/c851594cd97fa5916cd6d3f956e9afe411572245/packages/autoagent-host/src/autoagent/host/codec.py#L464-L467) · [字典编码](https://github.com/lilislight/autoagent-next/blob/c851594cd97fa5916cd6d3f956e9afe411572245/packages/autoagent-host/src/autoagent/host/codec.py#L624-L645)

以默认可哈希、`__repr__` 抛出 ValueError 的实例作为字典键。基线普通编码直接泄漏 ValueError，未进入局部降级。

- 检查扫描、编码及错误路径构造。未知键和复合键使用位置或安全类型信息定位，避免间接执行用户的 repr 或 str。保留合法 tuple 键的往返能力。
- 用计数器验证两种编码模式都不调用该 repr。普通模式保留同级正常字段，严格模式对不支持的键报告带路径的 CodecError。加入 tuple 内嵌该键的用例。

## 6. P2-03 · JSON View 收集定义时未应用遍历保护

[json_view 与预扫描](https://github.com/lilislight/autoagent-next/blob/c851594cd97fa5916cd6d3f956e9afe411572245/packages/autoagent-host/src/autoagent/host/codec.py#L1342-L1399)

以循环构造 1500 层嵌套列表，直接调用 `json_view`。基线先在 _collect_defs 触发 RecursionError，未到达投影阶段的深度检查。

- 定义扫描和引用展开都要有受控的遍历边界。避免预扫描失控，也避免同一正常输入因两次遍历被重复扣除展示预算。可复用 P1-01 的定义索引逻辑，展示路径不得执行类型恢复。
- 验证深层输入、超量节点、重复引用展开超限和循环引用均可控失败，抛出 CodecError。验证边界内输入及正常非循环共享数据仍能展开，不泄漏内部引用标记。

## 7. 复验与交付

首轮独立复跑 Host 66 项、Core 926 项均通过，上述额外案例仍能复现。跨包 Agent 结果来自[原实施报告](../reports/REPORT-PHASE3.md)，本轮未独立复跑。以下是修复后的验证要求，尚无复验结论。

1. 在 `test_records_and_codec.py`、`test_core_checkpoint_roundtrip.py` 或同职责测试中补齐五项回归。核对新增测试在修复前失败的原因，避免只命中未授权类型等无关错误。
2. 合并重复的引用处理和安全路径构造逻辑，清理修复后不再使用的分支。无需为了缩短文件重写整个 Codec。
3. 在仓库根目录执行以下检查。遵循 AGENTS.md，另行记录环境限制及与本次修改无关的失败。

```bash
uv run pytest -W error packages/autoagent-host/tests
uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests
uv run pytest -W error tests/test_host_phase3_agent_data.py
uv run pytest packages/autoagent-core/tests
uv run ruff check packages/autoagent-host
uv run ruff format --check packages/autoagent-host
uv build --package autoagent-host
```

4. 在 docs/reports/ 下新增修复报告，逐项列出根因、修改、回归测试名、实际结果和限制，保留首轮报告。提交到 host，交由复审。修复提交和测试通过均不自动构成正式验收。
