"""Typed validation and record restoration across a workflow boundary."""

import json
from typing import Annotated, Any

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_serializer,
    field_validator,
)
from typing_extensions import TypedDict

from autoagent.core import (
    ContractError,
    Edge,
    InputMappingContext,
    JsonValue,
    Node,
    Operator,
    OutputBindingContext,
    Runtime,
    ValueContract,
    Workflow,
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
        await Runtime().run(single(Operator("consume", consume)), input=unchecked)

    result = await Runtime().run(single(Operator("produce", produce)), input=1)
    assert result.status == "failed"
    assert result.error.phase == "output_contract"


async def test_nested_existing_models_in_raw_container_are_checked() -> None:
    def consume(value: list[Child]) -> int:
        return value[0].count

    with pytest.raises(ContractError, match="count"):
        await Runtime().run(
            single(Operator("consume", consume)),
            input=[Child.model_construct(count="bad")],
        )


async def test_direct_edge_checks_distinct_destination_constraints() -> None:
    def positive(value: Annotated[int, Field(gt=0)]) -> int:
        return value

    workflow = Workflow(
        "destination-constraint",
        (
            Node("source", Operator("identity", identity)),
            Node("end", Operator("positive", positive)),
        ),
        (Edge("value", "source", "end"),),
    )
    result = await Runtime().run(workflow, input=-1)
    assert result.status == "failed"
    assert result.error.phase == "input_contract"


class Packet(BaseModel):
    model_config = ConfigDict(extra="allow", validate_default=True)
    name: str = Field(alias="wireName", serialization_alias="exportedName")
    data: list[Child]
    description: Child | None = None
    metadata: JsonValue


class PayloadRecord(TypedDict):
    packet: Packet
    items: list[str | float | int | None]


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

    def bind(ctx: OutputBindingContext) -> None:
        ctx.context["packet"] = contract.serialize(ctx.output)
        assert ctx.output.model_dump(by_alias=True)["exportedName"] == "sample"

    def load(ctx: InputMappingContext) -> Packet:
        assert ctx.context["packet"]["data"][0]["count"] == 3
        return contract.deserialize(deserialize_value(ctx.context["packet"]))

    workflow = Workflow(
        "restore-from-context",
        (
            Node("store", Operator("increment", increment), output_binding=bind),
            Node("restore", Operator("increment", increment), input_mapping=load),
        ),
        (Edge("next", "store", "restore"),),
    )
    result = await Runtime().run(workflow, input=input_record)
    assert result.status == "completed", result.error
    assert type(result.output) is Packet
    assert result.output.data[0].count == 4
    assert result.output.note == "extra"
    assert input_record["data"] == [{"count": 2}]
    assert contract.serialize(result.output)["data"] == [{"count": 4}]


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


async def test_context_edit_cannot_hide_a_model_in_an_untyped_collection() -> None:
    def produce(value: int) -> list[Child]:
        return [Child(count=value)]

    def bind(ctx: OutputBindingContext) -> None:
        ctx.context["copy"] = ctx.output
        ctx.context["copy"].append({"count": 2})

    result = await Runtime().run(
        single(Operator("produce", produce), output_binding=bind), input=1
    )
    assert result.status == "failed"
    assert result.error.phase == "output_binding"
    assert "untyped" in result.error.message
