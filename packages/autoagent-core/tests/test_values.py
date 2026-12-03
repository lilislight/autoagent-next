"""Untyped record ownership and JSON compatibility."""

import json
from datetime import datetime
from decimal import Decimal
from enum import IntEnum
from uuid import UUID

import pytest
from pydantic import BaseModel

from autoagent.core import ContractError, deserialize_value, serialize_value


class ExampleEnum(IntEnum):
    ITEM = 1


class ExampleModel(BaseModel):
    number: int


def test_record_round_trip_detaches_nested_values() -> None:
    original = {"items": [None, True, 7, 2.5, {"name": "value"}]}
    encoded = serialize_value(original)
    decoded = deserialize_value(json.loads(json.dumps(encoded, allow_nan=False)))
    assert decoded == original
    assert type(decoded["items"][1]) is bool
    assert type(decoded["items"][3]) is float
    decoded["items"][-1]["name"] = "changed"
    encoded["items"].append(False)
    assert original == {"items": [None, True, 7, 2.5, {"name": "value"}]}


@pytest.mark.parametrize(
    "value",
    [
        (1,),
        {1},
        b"x",
        Decimal(1),
        datetime(2025, 1, 1),
        UUID(int=0),
        ExampleEnum.ITEM,
        ExampleModel(number=1),
        {1: "x"},
        float("inf"),
        float("nan"),
        object(),
        lambda: None,
    ],
)
def test_untyped_records_reject_unsupported_nested_values(value: object) -> None:
    with pytest.raises(ContractError):
        serialize_value({"value": [value]})
    with pytest.raises(ContractError):
        deserialize_value({"value": [value]})


def test_cycles_are_rejected_and_acyclic_aliases_encode_as_values() -> None:
    repeated = [1]
    original = {"a": repeated, "b": repeated}
    assert serialize_value(original) == {"a": [1], "b": [1]}
    repeated.append(original)
    with pytest.raises(ContractError, match="cycles"):
        serialize_value(original)
