# Host Phase 3 二次审查与专项修复要求

审查基线 [host · 9c8c4e8](https://github.com/lilislight/autoagent-next/commit/9c8c4e8a8569d0862fcad56a737dfb40591906f0) · [正式需求](../requirements/PHASE3.md) · [HD-017](../DECISIONS.md)

**暂缓验收。P1-02 未关闭。** [首轮审查](PHASE3-REVIEW.md)的 P1-01 和三个 P2 已通过复验，保留所有回归用例。本文件补充并细化 P1-02 的恢复语义与验收条件。修复范围限 Host Codec、相关测试和修复报告。

基线复验中 Host 72 项和 Core 926 项全部通过，以下三组补测仍出现静默数据错误。首轮修复的跨包与全仓结果见[实施方报告](../reports/REPORT-PHASE3-FIX.md)，本次审查未独立复跑这两组。

## 1. 必须遵守的契约

| 输入 | 必须执行的行为 |
| --- | --- |
| 无编码标记的普通 JSON，调用方传入目标类型 | 按正常业务规则创建对象。保留原有校验、别名、默认值和初始化行为 |
| Codec 生成、带对象类型和已保存字段的快照 | 恢复已完成的对象状态。指定相同 as_type 仍走恢复路径。类型冲突明确报错 |
| 历史展示 | 保留 json_view 的无业务代码执行、引用展开与资源保护 |

保持公开 API 不变。strict 是编码时的保真要求，不能要求调用方再向 decode 传入模式。信任准入、结构与引用合法性、已有必填项及声明式约束检查继续有效。校验结果只能决定接受或拒绝，禁止把校验产生的转换值回写快照。恢复不能重跑会改变状态的业务初始化逻辑。自定义 to_dict/from_dict 继续遵循用户定义的重建协议。

## 2. 三组必须补齐的失败用例

测试类定义在模块顶层，显式使用可信测试类型。每组先在基线证明失败，再在修复后以同一断言复验。严格往返必须包含真实 JSON 编解码，例如：

```python
def roundtrip(codec, obj):
    wire = codec.encode(obj, strict=True)
    return codec.decode(json.loads(json.dumps(wire, sort_keys=True)))
```

### R2-01 · model_post_init 重复执行

[模型构造位置](https://github.com/lilislight/autoagent-next/blob/9c8c4e8a8569d0862fcad56a737dfb40591906f0/packages/autoagent-host/src/autoagent/host/codec.py#L1669-L1676)。model_construct 仍然会触发 model_post_init，调用后再覆盖字段也无法撤销对外部共享对象的修改。

```python
class History(BaseModel):
    items: list[str]

    def model_post_init(self, context):
        self.items.append("created")
```

将 History 实例作为真实 Core Invocation 的 Input，将 **实例构造后的** history.items 放入 Context。使用返回输入的 Operator。基线直接执行得到一项，经一次快照恢复得到两项，连续两次得到三项，三个结果均正常完成。

- 严格恢复后列表必须始终为 `["created"]`。在真实 Core 快照上连续两轮编码、JSON 往返、解码及 from_checkpoint，分别与驻留执行比较。检查输出模型的 items 与 Context 中列表为同一个实例。
- 用调用计数证明恢复没有重跑该钩子。普通 JSON 指定 History 时应正常调用一次。不得只在恢复后删除重复值。

### R2-02 · 保存字段被重新按输入别名解释

[字段恢复位置](https://github.com/lilislight/autoagent-next/blob/9c8c4e8a8569d0862fcad56a737dfb40591906f0/packages/autoagent-host/src/autoagent/host/codec.py#L1631-L1676)。已保存字段使用模型内部字段名。不能把它们再次交给输入别名解析。

```python
class Pair(BaseModel):
    model_config = ConfigDict(validate_by_name=True, validate_by_alias=False)
    a: str = Field(alias="b")
    b: str = "default"

obj = Pair(a="a", b="b")
```

基线将 `("a", "b")` 恢复为 `("b", "default")`。验证自动解码及显式指定 Pair 两条路径，均须保留两个字段、model_fields_set 和 exclude_unset 输出。保留显式默认值与省略字段的区分。不得一律禁用带 alias 的模型。

### R2-03 · 类型转换造成整数精度丢失

[字段校验结果处理](https://github.com/lilislight/autoagent-next/blob/9c8c4e8a8569d0862fcad56a737dfb40591906f0/packages/autoagent-host/src/autoagent/host/codec.py#L457-L475)及 [dataclass 恢复](https://github.com/lilislight/autoagent-next/blob/9c8c4e8a8569d0862fcad56a737dfb40591906f0/packages/autoagent-host/src/autoagent/host/codec.py#L1705-L1735)。Python dataclass 的注解不会自动转换实例中已保存的值。

```python
@dataclass
class Data:
    count: float

obj = Data(2**53 + 1)
```

基线将整数 9007199254740993 恢复为浮点数 9007199254740992.0。恢复必须保留实际 int 类型与精确数值。另测小整数，防止仅使用相等比较漏过 `1 == 1.0`。覆盖单独对象和真实 Checkpoint Context，确保是否存在其他共享引用不改变字段处理结果。

## 3. 实现与清理要求

1. 先理清普通输入构造与已保存状态恢复的调用路径，集中处理恢复。禁止针对示例类名、字段名、数值或测试输入打补丁。不得新增公开开关、第二套 Codec 或依赖 Pickle。
2. 清理因重复转换、重复校验和引用修正产生的冗余分支、未使用函数与导入。重点检查 _validate_field_value、_validate_and_reconcile_field 和 _reconcile_shared。按实际职责保留必要逻辑，禁止继续扩建通用 Python 类型校验框架。报告说明删掉了什么、保留了什么及原因。
3. 不得无条件跳过校验。保留非法结构、约束冲突、未授权类型、引用损坏与循环的拒绝测试。对确实无法可靠恢复的特殊状态报告含类型和路径的 CodecError，编码阶段已知的问题须在写入前拒绝。上述三个正常用例必须成功保真，不接受把失败测试改为预期报错。
4. 不得删除、跳过或弱化既有断言。不得改变 Core、Agent、Storage API 或提前实现 Phase 4。不要改写历史报告、评审结论或正式需求来迁就实现。

## 4. 交付与复验

在仓库根目录执行：

```bash
uv run pytest -W error packages/autoagent-host/tests
uv run --isolated --package autoagent-host --with pytest --with pytest-asyncio pytest -W error packages/autoagent-host/tests
uv run pytest -W error tests/test_host_phase3_agent_data.py
uv run pytest packages/autoagent-core/tests
uv run pytest
uv run ruff check packages/autoagent-host
uv run ruff format --check packages/autoagent-host
uv build --package autoagent-host
```

新增 `docs/reports/REPORT-PHASE3-FIX-R2.md`，逐项列出基线失败证据、根因、修复方式、测试名、修复前后实际值及运行结果。披露未执行项、跳过原因和剩余限制。提交并推送至 host，交回复审。任何一项仍静默改变数据均不得宣称完成，不得自行验收或合并 main。
