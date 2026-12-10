"""Typed validation and record restoration across a workflow boundary."""

import json
from typing import Annotated, Any, Literal

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_serializer,
    field_validator,
)
from pydantic import (
    JsonValue as PydanticJsonValue,
)
from typing_extensions import TypedDict

from autoagent.core import (
    AggregationContext,
    ConditionContext,
    ContextPatch,
    ContractError,
    Edge,
    InputMappingContext,
    Invocation,
    JsonValue,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    ValueContract,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
    deserialize_value,
)


def single(operator: Operator, **options: Any) -> Workflow:
    return Workflow("single", (Node("work", operator, **options),), ())


def identity(value: int) -> int:
    return value


class Child(BaseModel):
    count: Annotated[int, Field(ge=0)]


class Parent(BaseModel):
    children: list[Child]


@pytest.mark.parametrize("invalid", ["wrong type", -1])
async def test_nested_model_instances_are_revalidated_on_input_and_output(
    invalid: Any,
) -> None:
    def consume(value: Parent) -> int:
        return value.children[0].count

    def produce(value: int) -> Parent:
        return Parent.model_construct(children=[Child.model_construct(count=invalid)])

    unchecked = Parent.model_construct(children=[Child.model_construct(count=invalid)])
    with pytest.raises(ContractError):
        await Invocation(single(Operator("consume", consume)), input=unchecked).run()

    result = await Invocation(single(Operator("produce", produce)), input=1).run()
    assert result.state.status == "failed"
    assert result.errors[0].phase == "output_contract"


async def test_nested_existing_models_in_raw_container_are_checked() -> None:
    def consume(value: list[Child]) -> int:
        return value[0].count

    with pytest.raises(ContractError, match="count"):
        await Invocation(
            single(Operator("consume", consume)),
            input=[Child.model_construct(count="bad")],
        ).run()


@pytest.mark.parametrize("mapped", [False, True])
async def test_direct_edge_checks_distinct_destination_constraints(
    mapped: bool,
) -> None:
    def positive(value: Annotated[int, Field(gt=0)]) -> int:
        return value

    def many(value: int) -> list[int]:
        return [value]

    workflow = Workflow(
        "destination-constraint",
        (
            Node("source", Operator("source", many if mapped else identity)),
            Node("end", Operator("positive", positive), map=Map(2) if mapped else None),
        ),
        (Edge("value", "source", "end"),),
    )
    result = await Invocation(workflow, input=-1).run()
    assert result.state.status == "failed"
    assert result.errors[0].phase == "input_contract"


class Animal(BaseModel):
    name: str


class Bird(Animal):
    wingspan: int


async def test_subclass_edge_requires_an_explicit_model_projection() -> None:
    def produce(name: str) -> Bird:
        return Bird(name=name, wingspan=42)

    def consume(animal: Animal) -> str:
        assert type(animal) is Animal
        return animal.name

    def project(ctx: InputMappingContext) -> Animal:
        return Animal(name=ctx.incoming["direct"].name)

    upstream = Node("source", Operator("produce", produce))
    downstream = Operator("consume", consume)
    edges = (Edge("direct", "source", "target"),)
    direct = Workflow("direct", (upstream, Node("target", downstream)), edges)
    with pytest.raises(
        WorkflowCompileError, match="Bird.*incompatible.*Animal"
    ) as caught:
        WorkflowCompiler().compile(direct)
    assert caught.value.code == "EDGE_CONTRACT_INVALID"
    with pytest.raises(WorkflowCompileError) as runtime_error:
        await Invocation(direct, input="tern").run()
    assert runtime_error.value.code == caught.value.code

    explicit = Workflow(
        "projected",
        (upstream, Node("target", downstream, input_mapping=project)),
        edges,
    )
    result = await Invocation(explicit, input="tern").run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["target"] == "tern"


def test_model_contract_requires_the_declared_concrete_type() -> None:
    animal_contract = ValueContract(Animal)
    bird = Bird(name="tern", wingspan=42)
    with pytest.raises(ContractError, match="Bird has no model type"):
        animal_contract.capture(bird)
    with pytest.raises(ContractError, match="Bird has no model type"):
        animal_contract.capture(ValueContract(Bird).capture(bird))


class Measurement(BaseModel):
    samples: list[float]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_model_fields_reject_nonfinite_numbers_on_capture_and_restore(
    value: float,
) -> None:
    contract = ValueContract(Measurement)
    with pytest.raises(ContractError, match="must be finite"):
        contract.capture(Measurement(samples=[value]))
    with pytest.raises(ContractError, match="must be finite"):
        contract.deserialize({"samples": [value]})


class TreeNode(BaseModel):
    name: str
    children: list["TreeNode"]


def test_recursive_model_round_trip_restores_concrete_children() -> None:
    contract = ValueContract(TreeNode)
    original = TreeNode(
        name="root",
        children=[
            TreeNode(name="branch", children=[TreeNode(name="leaf", children=[])])
        ],
    )
    encoded = contract.serialize(original)
    assert encoded == {
        "name": "root",
        "children": [
            {"name": "branch", "children": [{"name": "leaf", "children": []}]}
        ],
    }
    restored = contract.deserialize(json.loads(json.dumps(encoded, allow_nan=False)))
    assert restored == original
    assert type(restored) is TreeNode
    assert type(restored.children[0].children[0]) is TreeNode
    restored.children[0].children.clear()
    assert original.children[0].children[0].name == "leaf"


def test_recursive_model_capture_rejects_a_cycle_in_existing_instances() -> None:
    branch = TreeNode(name="branch", children=[])
    root = TreeNode(name="root", children=[branch])
    branch.children.append(root)
    with pytest.raises(ContractError, match="reference cycles"):
        ValueContract(TreeNode).capture(root)


@pytest.mark.parametrize(
    ("annotation", "valid", "invalid"), [(int, 1, True), (bool, True, 1)]
)
def test_contract_distinguishes_integers_and_booleans_on_capture_and_restore(
    annotation: type, valid: int | bool, invalid: int | bool
) -> None:
    contract = ValueContract(annotation)
    assert type(contract.capture(valid)) is annotation
    assert type(contract.deserialize(valid)) is annotation
    with pytest.raises(ContractError):
        contract.capture(invalid)
    with pytest.raises(ContractError):
        contract.deserialize(invalid)


class Packet(BaseModel):
    model_config = ConfigDict(extra="allow", validate_default=True)
    name: str = Field(alias="wireName", serialization_alias="exportedName")
    data: list[Child]
    description: Child | None = None
    metadata: JsonValue


class PayloadRecord(TypedDict):
    packet: Packet
    items: list[str | float | int | None]


def test_model_rejects_dtos_inside_extra_json_fields() -> None:
    child = Child(count=2)
    packet = Packet(
        wireName="packet", data=[child], metadata=None, extra_data={"nested": [child]}
    )
    with pytest.raises(ContractError, match="not a supported workflow value"):
        ValueContract(Packet).capture(packet)


def test_model_snapshots_compare_in_both_directions_and_forward_dump_options() -> None:
    packet = Packet(
        wireName="packet", data=[Child(count=2)], metadata={"labels": ["live"]}
    )
    snapshot = ValueContract(Packet).capture(packet)
    assert snapshot == packet
    assert packet == snapshot
    assert snapshot != Packet(
        wireName="other", data=packet.data, metadata=packet.metadata
    )

    dumped = snapshot.model_dump(by_alias=True, exclude_unset=True)
    assert dumped == {
        "exportedName": "packet",
        "data": [{"count": 2}],
        "metadata": {"labels": ["live"]},
    }
    dumped["data"][0]["count"] = 9
    assert snapshot.data[0].count == 2


def test_typed_record_round_trip_restores_models_and_typed_dicts() -> None:
    packet = Packet(
        wireName="sample",
        data=[Child(count=3)],
        metadata={"nested": [None, True]},
        extra_data={"ok": False},
    )
    contract = ValueContract(PayloadRecord)
    encoded = contract.serialize({"packet": packet, "items": ["x", 1.25, 5, None]})
    assert encoded == {
        "packet": {
            "name": "sample",
            "data": [{"count": 3}],
            "description": None,
            "metadata": {"nested": [None, True]},
            "extra_data": {"ok": False},
        },
        "items": ["x", 1.25, 5, None],
    }
    decoded = contract.deserialize(json.loads(json.dumps(encoded)))
    assert type(decoded) is dict
    assert type(decoded["packet"]) is Packet
    assert type(decoded["packet"].data[0]) is Child
    assert type(decoded["items"][1]) is float
    assert type(decoded["items"][2]) is int
    assert decoded["packet"] == packet
    decoded["packet"].data[0].count = 9
    assert packet.data[0].count == 3
    assert encoded["packet"]["data"] == [{"count": 3}]


async def test_workflow_can_store_and_restore_a_typed_output_through_context() -> None:
    contract = ValueContract(Packet)
    input_record = {
        "wireName": "sample",
        "data": [{"count": 2}],
        "metadata": [1, 2],
        "note": "extra",
    }

    def increment(value: Packet) -> Packet:
        value.data[0].count += 1
        return value

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        assert ctx.output.model_dump(by_alias=True)["exportedName"] == "sample"
        return ContextPatch(
            set={
                "packet": contract.serialize(ctx.output),
                "metadata": ctx.output.metadata,
            }
        )

    def check(ctx: ConditionContext) -> bool:
        assert ctx.context["metadata"] == ctx.output.metadata
        assert ctx.context["metadata"] is not ctx.output.metadata
        return True

    def load(ctx: InputMappingContext) -> Packet:
        assert ctx.context["packet"]["data"][0]["count"] == 3
        return contract.deserialize(deserialize_value(ctx.context["packet"]))

    workflow = Workflow(
        "restore-from-context",
        (
            Node("store", Operator("increment", increment), output_binding=bind),
            Node("restore", Operator("increment", increment), input_mapping=load),
        ),
        (Edge("next", "store", "restore", check),),
    )
    result = await Invocation(workflow, input=input_record).run()
    assert result.state.status == "completed", result.errors
    assert type(result.outputs["restore"]) is Packet
    assert result.outputs["restore"].data[0].count == 4
    assert result.outputs["restore"].note == "extra"
    assert input_record["data"] == [{"count": 2}]
    assert contract.serialize(result.outputs["restore"])["data"] == [{"count": 4}]


def test_dto_materialization_does_not_call_default_factory_again() -> None:
    calls = []

    def default() -> list[int]:
        calls.append("created")
        return [1]

    class WithDefault(BaseModel):
        numbers: list[int] = Field(default_factory=default, validate_default=True)

    contract = ValueContract(WithDefault)
    captured = contract.capture({})
    assert calls == ["created"]
    one = contract.materialize(captured)
    two = contract.materialize(captured)
    one.numbers.append(2)
    assert two.numbers == [1]
    assert calls == ["created"]


def test_custom_dto_behavior_and_ambiguous_types_are_rejected() -> None:
    class WithValidator(BaseModel):
        count: int

        @field_validator("count")
        @classmethod
        def increment(cls, value: int) -> int:
            return value + 1

    class WithSerializer(BaseModel):
        count: int

        @field_serializer("count")
        def as_string(self, value: int) -> str:
            return str(value)

    class WithPostInit(BaseModel):
        count: int

        def model_post_init(self, context: Any) -> None:
            self.count += 1

    class WithPrivate(BaseModel):
        count: int
        _memo: list[int] = PrivateAttr(default_factory=list)

    class WithUncheckedDefault(BaseModel):
        count: int = 1

    class ConflictingAlias(BaseModel):
        left: int = Field(alias="right")
        right: int

    for forbidden in (
        WithValidator,
        WithSerializer,
        WithPostInit,
        WithPrivate,
        WithUncheckedDefault,
        ConflictingAlias,
        Child | Parent,
        tuple[int, ...],
    ):
        with pytest.raises(ContractError):
            ValueContract(forbidden)


def test_model_records_use_canonical_fields_and_validate_restored_data() -> None:
    contract = ValueContract(Packet)
    valid = {"name": "sample", "data": [{"count": 3}], "metadata": []}
    assert contract.deserialize(valid).name == "sample"
    with pytest.raises(ContractError):
        contract.deserialize({**valid, "data": [{"count": "bad"}]})
    with pytest.raises(ContractError):
        contract.deserialize({"wireName": "sample", "data": [], "metadata": []})
    shadowed = Packet.model_validate(
        {**valid, "wireName": "extra"}, by_alias=False, by_name=True
    )
    with pytest.raises(ContractError, match="shadow"):
        contract.serialize(shadowed)


async def test_context_patch_cannot_hide_a_model_in_an_untyped_collection() -> None:
    def produce(value: int) -> list[Child]:
        return [Child(count=value)]

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"copy": [*ctx.output, {"count": 2}]})

    result = await Invocation(
        single(Operator("produce", produce), output_binding=bind), input=1
    ).run()
    assert result.state.status == "failed"
    assert result.errors[0].phase == "output_binding"
    assert "untyped" in result.errors[0].message


class TextPart(BaseModel):
    kind: Literal["text"]
    text: str


class RemoteImage(BaseModel):
    kind: Literal["image"]
    source: Literal["url"]
    url: str


class InlineImage(BaseModel):
    kind: Literal["image"]
    source: Literal["data"]
    data: str


ImagePart = Annotated[RemoteImage | InlineImage, Field(discriminator="source")]
ContentPart = Annotated[TextPart | ImagePart, Field(discriminator="kind")]


class MessageItem(BaseModel):
    type: Literal["message"] = Field(alias="tag")
    content: list[ContentPart]


class CallItem(BaseModel):
    type: Literal["tool_call"] = Field(alias="tag")
    arguments: str


class ResultItem(BaseModel):
    type: Literal["tool_result"] = Field(alias="tag")
    content: list[ContentPart]
    result: PydanticJsonValue


Item = Annotated[MessageItem | CallItem | ResultItem, Field(discriminator="type")]
OutputItem = Annotated[MessageItem | CallItem, Field(discriminator="type")]


def test_agent_shaped_tagged_records_restore_nested_models_and_aliases() -> None:
    contract = ValueContract(list[Item])
    raw = [
        {
            "tag": "message",
            "content": [
                {"kind": "text", "text": "hello"},
                {"kind": "image", "source": "url", "url": "https://example.test/image"},
                {"kind": "image", "source": "data", "data": "AA=="},
            ],
        },
        {"tag": "tool_call", "arguments": "{possibly invalid JSON"},
        {"tag": "tool_result", "content": [], "result": {"ok": True}},
    ]

    record = contract.serialize(raw)
    restored = contract.deserialize(json.loads(json.dumps(record)))
    assert [type(item) for item in restored] == [MessageItem, CallItem, ResultItem]
    assert [type(part) for part in restored[0].content] == [
        TextPart,
        RemoteImage,
        InlineImage,
    ]
    assert restored[1].arguments == raw[1]["arguments"]
    assert record[0]["type"] == "message"
    assert "tag" not in record[0]
    assert ValueContract(list[OutputItem]).deserialize(record[:2]) == restored[:2]
    with pytest.raises(ContractError):
        ValueContract(OutputItem).deserialize(record[2])
    with pytest.raises(ContractError):
        contract.deserialize([{"type": "message", "content": [{"kind": "unknown"}]}])


class Envelope(BaseModel):
    item: MessageItem | CallItem = Field(discriminator="type")


def test_discriminator_declared_on_model_field_survives_restoration() -> None:
    contract = ValueContract(Envelope)
    record = contract.serialize({"item": {"tag": "tool_call", "arguments": "{}"}})
    assert record == {"item": {"type": "tool_call", "arguments": "{}"}}
    assert type(contract.deserialize(record).item) is CallItem


def test_tagged_contract_revalidates_untrusted_existing_models() -> None:
    contract = ValueContract(Item)
    value = CallItem.model_construct(type="message", arguments="{}")
    with pytest.raises(ContractError):
        contract.serialize(value)
    with pytest.raises(ContractError, match="discriminator"):
        ValueContract(MessageItem | CallItem)


async def test_tagged_values_pass_through_hooks_and_map_without_aliasing() -> None:
    def produce(value: int) -> list[Item]:
        return [
            MessageItem(tag="message", content=[TextPart(kind="text", text="original")])
        ]

    def select(ctx: InputMappingContext) -> list[Item]:
        return list(ctx.incoming["next"])

    def mutate(item: Item) -> Item:
        assert isinstance(item, MessageItem)
        item.content.append(TextPart(kind="text", text="changed"))
        return item

    inputs = []

    def aggregate(ctx: AggregationContext) -> list[Item]:
        inputs.append(ValueContract(Item).serialize(ctx.inputs[0]))
        return list(ctx.outputs)

    workflow = Workflow(
        "tagged-map",
        (
            Node("source", Operator("produce", produce)),
            Node(
                "map",
                Operator("mutate", mutate),
                input_mapping=select,
                map=Map(2, aggregate),
            ),
        ),
        (Edge("next", "source", "map"),),
    )
    result = await Invocation(workflow, input=0).run()
    assert result.state.status == "completed", result.errors
    assert type(result.outputs["map"][0]) is MessageItem
    assert [part.text for part in result.outputs["map"][0].content] == [
        "original",
        "changed",
    ]
    assert inputs == [
        {"type": "message", "content": [{"kind": "text", "text": "original"}]}
    ]
