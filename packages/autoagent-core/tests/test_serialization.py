"""Versioned JSON round trips for values and the existing Event API."""

from datetime import UTC, date, datetime, timedelta, timezone
from uuid import UUID

import pytest

from autoagent.core import (
    Codec,
    Invocation,
    Node,
    Operator,
    RuntimeEvent,
    RuntimeEventTiming,
    SerializationError,
    UserEvent,
    Workflow,
)
from autoagent.core.contract import UNSET
from autoagent.core.scheduler.models import LoopIteration


class Value:
    def __init__(self, data: object) -> None:
        self.data = data


def value_codec() -> Codec:
    codec = Codec()
    codec.register(
        Value, type_id="test.value", encode=lambda value: value.data, decode=Value
    )
    return codec


def test_native_values_round_trip_without_type_marker_collisions() -> None:
    zone = timezone(timedelta(hours=5, minutes=30), "Named time")
    value = {
        "$": ["custom", "unknown", None],
        ("key", 1): [
            None,
            UNSET,
            (True, 2, -0.0),
            b"\x00\xff",
            {1, 2},
            frozenset({b"x"}),
            date(2026, 12, 11),
            datetime(2026, 4, 5, 6, 7, tzinfo=zone, fold=1),
            datetime(2026, 3, 7, tzinfo=UTC),
            UUID("676697a8-dc91-469b-9556-7bd72da2fe43"),
        ],
    }
    codec = Codec()
    result = codec.loads(codec.dumps(value))
    assert result == value
    items = result["key", 1]
    assert items[1] is UNSET
    assert [type(item) for item in items] == [type(item) for item in value["key", 1]]
    assert items[7].fold == 1 and items[7].tzname() == "Named time"


@pytest.mark.parametrize(
    "invalid",
    [
        '{"version":1,"version":1,"kind":"value","value":null}',
        '{"version":true,"kind":"value","value":null}',
        '{"version":2,"kind":"value","value":null}',
        '{"version":1,"kind":"value","value":1e400}',
        '{"version":1,"kind":"value","value":NaN}',
        '{"version":1,"kind":"value","value":{"$":["custom","unknown",2]}}',
        '{"version":1,"kind":"value","value":{"$":["bytes","!!!"]}}',
        '{"version":1,"kind":"value","value":{"$":["dict",[[1,0],[true,2]]]}}',
        '{"version":1,',
    ],
)
def test_invalid_json_or_record_is_rejected(invalid: str) -> None:
    with pytest.raises(SerializationError):
        Codec().loads(invalid)


def test_codec_rejects_cycles_and_duplicate_registrations() -> None:
    codec = value_codec()
    value = Value(None)
    value.data = {"cycle": [value]}
    with pytest.raises(SerializationError, match="Circular"):
        codec.dumps(value)
    with pytest.raises(SerializationError):
        codec.dumps(float("inf"))
    with pytest.raises(ValueError, match="already registered"):
        codec.register(
            Value, type_id="other", encode=lambda item: item.data, decode=Value
        )
    with pytest.raises(ValueError, match="already registered"):
        codec.register(
            object,
            type_id="test.value",
            encode=lambda _: None,
            decode=lambda _: object(),
        )


def test_event_round_trip_distinguishes_missing_data_and_none() -> None:
    for event in (
        RuntimeEvent("inv", 1, "InvocationStarted", 100),
        RuntimeEvent(
            "inv",
            2,
            "OperatorCallCompleted",
            101,
            RuntimeEventTiming(execution_ns=5),
            data=None,
        ),
    ):
        decoded = RuntimeEvent.from_json(event.to_json())
        assert decoded == event
        assert decoded.has_data is event.has_data
    codec = value_codec()
    event = UserEvent(
        "inv",
        4,
        103,
        "step",
        Value((b"bytes", None)),
        "responded",
        "node",
        (LoopIteration("outer", 1),),
        0,
        2,
        3,
        "continuation",
        "first",
        "sid",
        "next",
    )
    data = event.to_json(codec=codec)
    with pytest.raises(SerializationError):
        UserEvent.from_json(data)
    result = UserEvent.from_json(data, codec=codec)
    assert result.payload.data == (b"bytes", None)
    assert result.scope == event.scope and result.continuation_name == "next"
    assert (result.unit_index, result.attempt, result.segment_index) == (0, 2, 3)
    with pytest.raises(SerializationError):
        RuntimeEvent.from_json(data, codec=codec)


async def test_unsupported_serialization_type_remains_valid_in_execution() -> None:
    def identity(value: object) -> object:
        return value

    value = object()
    workflow = Workflow("identity", (Node("exit", Operator("identity", identity)),), ())
    execution = Invocation(workflow, input=value)
    with pytest.raises(SerializationError):
        execution.checkpoint()
    assert (await execution.run()).outputs["exit"] is value
