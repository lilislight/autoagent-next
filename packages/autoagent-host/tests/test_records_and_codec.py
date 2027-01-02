"""Phase 3.1 tests for Records, StorageOptions, and unified Codec."""

from __future__ import annotations

import copy
import json
import math
import sys
import types
from dataclasses import InitVar, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from functools import cached_property
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Any, ClassVar, Self
from uuid import uuid4

import pytest
from pydantic import (
    AfterValidator,
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from autoagent.core import (
    ErrorInfo,
    Invocation,
    LoopIteration,
    Node,
    Operator,
    RuntimeAPI,
    RuntimeEvent,
    RuntimeEventTiming,
    Suspension,
    SuspensionInfo,
    UserEvent,
    Workflow,
    WorkflowCompiler,
)
from autoagent.host import (
    NOT_SAVED,
    UNSET,
    UNSPECIFIED,
    CheckpointRecord,
    CheckpointSummary,
    CodecError,
    DefaultCodec,
    DegradedValue,
    InvocationRecord,
    InvocationSummary,
    InvocationUpdate,
    Page,
    RuntimeEventRecord,
    StorageOptions,
    UserEventRecord,
    WorkflowRecord,
    WorkflowSummary,
    encode_suspensions,
    should_persist_user_event,
)

# ---------------------------------------------------------------------------
# Module-level test models (locatable for strict encoding)
# ---------------------------------------------------------------------------


class _Color(Enum):
    RED = "red"
    BLUE = ("blue", 2)


class _Priority(IntEnum):
    LOW = 1
    HIGH = 10


class _Mode(StrEnum):
    FAST = "fast"
    SAFE = "safe"


class _ItemModel(BaseModel):
    name: str
    tags: list[str] = Field(default_factory=list)


class _AliasedModel(BaseModel):
    user_name: str = Field(alias="userName")
    count: int


class _ExtraModel(BaseModel):
    model_config = ConfigDict(extra="allow")
    base: int


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True)
    left: list[int]
    right: list[int]


class _SharedListsModel(BaseModel):
    a: list[int]
    b: list[int]


class _NestedSharedModel(BaseModel):
    nested: list[list[int]]
    alias_ref: list[int]


class _TransformingSharedModel(BaseModel):
    a: list[int]
    b: list[int]

    @field_validator("a")
    @classmethod
    def _double_items(cls, value: list[int]) -> list[int]:
        return [x * 2 for x in value]


class _OtherModel(BaseModel):
    name: str


@dataclass
class _MutableDC:
    title: str
    items: list[Any]
    computed: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        self.computed = len(self.items)


@dataclass(frozen=True, slots=True)
class _FrozenSlotsDC:
    key: str
    values: tuple[int, ...]


class _CustomObj:
    from_dict_calls = 0

    def __init__(self, label: str, payload: Any) -> None:
        self.label = label
        self.payload = payload

    def to_dict(self) -> dict[str, Any]:
        return {"label": self.label, "payload": self.payload}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> _CustomObj:
        cls.from_dict_calls += 1
        return cls(label=data["label"], payload=data["payload"])

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, _CustomObj)
            and self.label == other.label
            and self.payload == other.payload
        )


class _ExportOnlyObj:
    def __init__(self, name: str, count: int) -> None:
        self.name = name
        self.count = count

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "count": self.count}


class _OpaqueObject:
    def __init__(self, secret: str) -> None:
        self.secret = secret

    def __repr__(self) -> str:
        return f"SECRET_REPR({self.secret})"


class _IncrementingModel(BaseModel):
    n: int

    @field_validator("n")
    @classmethod
    def _inc(cls, value: int) -> int:
        return value + 1


class _IncrementingModelValidator(BaseModel):
    n: int

    @model_validator(mode="after")
    def _inc_after(self) -> _IncrementingModelValidator:
        self.n += 1
        return self


class _AnnotatedIncModel(BaseModel):
    n: Annotated[int, AfterValidator(lambda v: v + 1)]


class _IncrementingRevalidateModel(BaseModel):
    model_config = ConfigDict(revalidate_instances="always")
    n: int

    @field_validator("n")
    @classmethod
    def _inc(cls, value: int) -> int:
        return value + 1


class _RevalidateHolderModel(BaseModel):
    child: _IncrementingRevalidateModel
    items: list[_IncrementingRevalidateModel] = Field(min_length=1)


class _DefaultFieldsModel(BaseModel):
    a: int = 0
    b: str = "x"


class _ConstrainedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    n: int = Field(gt=0)

    @field_validator("n")
    @classmethod
    def _inc(cls, value: int) -> int:
        return value + 1


class _PrivateAttrModel(BaseModel):
    x: int
    _secret: int = PrivateAttr(default=0)


class _CustomNewModel(BaseModel):
    x: int

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        return super().__new__(cls)


@dataclass
class _IncrementingDC:
    post_init_calls = 0
    n: int

    def __post_init__(self) -> None:
        type(self).post_init_calls += 1
        self.n += 1


@dataclass
class _InitVarDC:
    x: int
    scale: InitVar[int]

    def __post_init__(self, scale: int) -> None:
        self.x *= scale


@dataclass
class _UndeclaredAttrDC:
    x: int

    def __post_init__(self) -> None:
        self._hidden = self.x * 2


@dataclass
class _CustomNewDC:
    x: int

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        return super().__new__(cls)


class _FailingToDictObj:
    def to_dict(self) -> dict[str, Any]:
        raise ValueError("to_dict exploded")


class _NonMappingToDictObj:
    def to_dict(self) -> Any:
        return 123


class _BadReprKey:
    repr_calls = 0

    def __repr__(self) -> str:
        type(self).repr_calls += 1
        raise ValueError("repr forbidden")

    def __str__(self) -> str:
        type(self).repr_calls += 1
        raise ValueError("str forbidden")


class _PostInitHistory(BaseModel):
    post_init_calls: ClassVar[int] = 0
    items: list[str]

    def model_post_init(self, context: Any) -> None:
        _PostInitHistory.post_init_calls += 1
        self.items.append("created")


class _PostInitRevalidateHistory(BaseModel):
    model_config = ConfigDict(revalidate_instances="always")
    post_init_calls: ClassVar[int] = 0
    items: list[str]

    def model_post_init(self, context: Any) -> None:
        _PostInitRevalidateHistory.post_init_calls += 1
        self.items.append("created")


class _PostInitHolder(BaseModel):
    history: _PostInitRevalidateHistory
    histories: list[_PostInitRevalidateHistory] = Field(min_length=1)


class _CollidingAliasPair(BaseModel):
    model_config = ConfigDict(validate_by_name=True, validate_by_alias=False)
    a: str = Field(alias="b")
    b: str = "default"


class _SwapAliasPair(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    a: str = Field(alias="b")
    b: str = Field(
        default="b_def",
        validation_alias=AliasChoices("a", AliasPath("nested", "b")),
    )


class _ReservedKwargModel(BaseModel):
    cls: str
    value: int = 1


class _UseEnumValuesModel(BaseModel):
    model_config = ConfigDict(use_enum_values=True)
    color: _Color


class _CachedPropModel(BaseModel):
    x: int

    @cached_property
    def doubled(self) -> int:
        return self.x * 2


@dataclass
class _CachedPropDC:
    x: int

    @cached_property
    def tripled(self) -> int:
        return self.x * 3


@dataclass
class _FloatAnnotatedData:
    count: float


@dataclass
class _IntEnumAnnotatedData:
    priority: int


def _json_roundtrip(encoded: Any) -> Any:
    """Force every encoded payload through strict standard JSON dumps/loads."""
    dumped = json.dumps(encoded, allow_nan=False)
    return json.loads(dumped)


# ---------------------------------------------------------------------------
# 1. Records, Sentinels & StorageOptions
# ---------------------------------------------------------------------------


def test_storage_options_defaults_and_user_event_persist_filter() -> None:
    opts = StorageOptions()
    assert opts.save_input is True
    assert opts.save_outputs is True
    assert opts.save_context is False
    assert opts.save_runtime_events is True
    assert opts.save_user_events is True

    with pytest.raises(TypeError):
        StorageOptions(save_input="yes")  # type: ignore[arg-type]

    persist_ev = UserEvent("inv-1", 1, 1000, "msg", {"k": 1}, persist=True)
    ephemeral_ev = UserEvent("inv-1", 2, 1001, "delta", "tok", persist=False)

    assert should_persist_user_event(persist_ev, StorageOptions()) is True
    assert should_persist_user_event(ephemeral_ev, StorageOptions()) is False
    assert (
        should_persist_user_event(persist_ev, StorageOptions(save_user_events=False))
        is False
    )


def test_field_sentinels_are_distinct_and_collision_free() -> None:
    assert NOT_SAVED is not UNSET
    assert NOT_SAVED is not UNSPECIFIED
    assert UNSET is not UNSPECIFIED
    assert NOT_SAVED is not None
    assert UNSET is not None
    assert UNSPECIFIED is not None

    for user_value in (
        "NOT_SAVED",
        "UNSET",
        "UNSPECIFIED",
        {"NOT_SAVED": True},
        {"__aa__": "NOT_SAVED"},
        None,
        False,
        0,
        "",
    ):
        assert user_value != NOT_SAVED
        assert user_value != UNSET
        assert user_value != UNSPECIFIED

    # Deepcopy preserves sentinel identity.
    assert copy.deepcopy(NOT_SAVED) is NOT_SAVED
    assert copy.deepcopy(UNSET) is UNSET
    assert copy.deepcopy(UNSPECIFIED) is UNSPECIFIED

    # InvocationUpdate defaults every field to UNSPECIFIED.
    patch = InvocationUpdate()
    assert patch.status is UNSPECIFIED
    assert patch.updated_at is UNSPECIFIED
    assert patch.input is UNSPECIFIED
    assert patch.outputs is UNSPECIFIED
    assert patch.context is UNSPECIFIED
    assert patch.suspensions is UNSPECIFIED
    assert patch.errors is UNSPECIFIED


async def test_five_records_summaries_and_non_strict_suspension_degradation() -> None:
    codec = DefaultCodec()

    def ask_op(val: int) -> Suspension:
        return RuntimeAPI.current().suspend(
            request={"prompt": "approve?", "opaque": _OpaqueObject("top-secret")},
            output=val,
        )

    def cont_op(val: int, approved: bool) -> int:
        return val + 1 if approved else val

    wf = Workflow(
        id="wf-rec",
        version="1.0",
        nodes=(Node("entry", Operator("ask", ask_op, continuations={"c": cont_op})),),
        edges=(),
    )
    ir = WorkflowCompiler().compile(wf)

    # 1. WorkflowRecord & lightweight WorkflowSummary
    wf_rec = WorkflowRecord.from_ir(ir, created_at=100)
    wf_sum = wf_rec.to_summary()
    assert isinstance(wf_sum, WorkflowSummary)
    assert wf_sum.workflow_id == "wf-rec"
    assert wf_sum.version == "1.0"
    assert wf_sum.node_count == 1
    assert wf_sum.created_at == 100
    assert not hasattr(wf_sum, "nodes")
    assert not hasattr(wf_sum, "metadata")

    # 2. InvocationRecord & lightweight InvocationSummary
    runtime_events: list[RuntimeEvent] = []
    inv = Invocation(
        ir,
        input=5,
        context={"note": "keep-me"},
        runtime_event_handler=runtime_events.append,
        runtime_event_level="full",
    )
    res = await inv.run()
    assert res.state.status == "suspended"

    # Default StorageOptions: save_context=False -> context is NOT_SAVED.
    inv_rec = InvocationRecord.from_result(
        res,
        workflow_id="wf-rec",
        workflow_version="1.0",
        created_at=200,
        updated_at=250,
        entry="entry",
        input=5,
        codec=codec,
    )
    assert inv_rec.input == 5
    assert inv_rec.context is NOT_SAVED
    assert inv_rec.outputs == {}
    assert len(inv_rec.suspensions) == 1
    susp = inv_rec.suspensions[0]
    assert susp.request["prompt"] == "approve?"
    # Unserializable opaque object degraded locally without leaking repr or __dict__.
    req_json = json.dumps(susp.request, allow_nan=False)
    assert "SECRET_REPR" not in req_json
    assert "top-secret" not in req_json
    assert codec.json_view(susp.request)["opaque"]["degraded"] is True

    inv_sum = inv_rec.to_summary()
    assert isinstance(inv_sum, InvocationSummary)
    assert inv_sum.suspension_count == 1
    assert inv_sum.error_count == 0
    assert not hasattr(inv_sum, "input")
    assert not hasattr(inv_sum, "outputs")
    assert not hasattr(inv_sum, "context")

    # Zero-arg / UNSET input vs explicit None input vs save_input=False.
    rec_unset = InvocationRecord.from_result(
        res,
        workflow_id="wf-rec",
        workflow_version="1.0",
        created_at=200,
        input=UNSET,
        codec=codec,
    )
    rec_none = InvocationRecord.from_result(
        res,
        workflow_id="wf-rec",
        workflow_version="1.0",
        created_at=200,
        input=None,
        codec=codec,
    )
    rec_disabled = InvocationRecord.from_result(
        res,
        workflow_id="wf-rec",
        workflow_version="1.0",
        created_at=200,
        input="secret",
        storage_options=StorageOptions(save_input=False, save_outputs=False),
        codec=codec,
    )
    assert rec_unset.input is UNSET
    assert rec_none.input is None
    assert rec_disabled.input is NOT_SAVED
    assert rec_disabled.outputs is NOT_SAVED

    # 3. CheckpointRecord & lightweight CheckpointSummary
    # Opaque object in suspension request fails strict Checkpoint encoding (no relaxation!).
    with pytest.raises(CodecError, match="opaque"):
        CheckpointRecord.from_checkpoint("cp-bad", inv.checkpoint(), codec=codec)

    # Clean serializable workflow succeeds with strict Checkpoint encoding.
    clean_wf = Workflow(
        id="wf-clean",
        version="1.0",
        nodes=(
            Node(
                "entry",
                Operator(
                    "ask",
                    lambda v: RuntimeAPI.current().suspend(request="ok?", output=v),
                    continuations={"c": lambda v, ok: v + 1 if ok else v},
                ),
            ),
        ),
        edges=(),
    )
    clean_inv = Invocation(clean_wf, input=5)
    assert (await clean_inv.run()).state.status == "suspended"
    cp = clean_inv.checkpoint()
    cp_rec = CheckpointRecord.from_checkpoint("cp-1", cp, codec=codec, created_at=300)
    cp_sum = cp_rec.to_summary()
    assert isinstance(cp_sum, CheckpointSummary)
    assert cp_sum.checkpoint_id == "cp-1"
    assert cp_sum.status == "suspended"
    assert not hasattr(cp_sum, "checkpoint")

    # 4. RuntimeEventRecord & 5. UserEventRecord
    assert len(runtime_events) > 0
    rt_records = [
        RuntimeEventRecord.from_core(ev, codec=codec) for ev in runtime_events
    ]
    assert all(r.invocation_id == inv.id for r in rt_records)
    assert any(not r.has_data and r.data is None for r in rt_records)
    # Verify explicit has_data=True with data=None is preserved.
    ev_none_data = RuntimeEvent(
        inv.id,
        99,
        "OutputBound",
        1234,
        timing=RuntimeEventTiming(elapsed_ns=10),
        payload={"node": "x"},
        data=None,
    )
    rt_none = RuntimeEventRecord.from_core(ev_none_data, codec=codec)
    assert rt_none.has_data is True
    assert rt_none.data is None
    assert rt_none.timing == RuntimeEventTiming(elapsed_ns=10)

    ue = UserEvent(inv.id, 1, 5000, "custom.msg", {"a": (1, 2)}, persist=False)
    ue_rec = UserEventRecord.from_core(ue, codec=codec)
    assert ue_rec.persist is False
    assert codec.decode(_json_roundtrip(ue_rec.data)) == {"a": (1, 2)}

    # Page generic container
    page: Page[WorkflowSummary] = Page(items=[wf_sum], next_cursor=None)
    assert page.items == [wf_sum]
    assert page.next_cursor is None

    # Helper encode_suspensions degrades unserializable request while preserving ID.
    encoded_susps = encode_suspensions(
        [SuspensionInfo("s1", _OpaqueObject("x"))], codec
    )
    assert encoded_susps[0].id == "s1"
    assert isinstance(codec.decode(encoded_susps[0].request), DegradedValue)


# ---------------------------------------------------------------------------
# 2. Codec: All Default Types, Composite Keys, JSON Roundtrip
# ---------------------------------------------------------------------------


def test_codec_all_default_types_and_composite_keys_via_json_roundtrip() -> None:
    codec = DefaultCodec(trusted_modules=(__name__,))
    uid = uuid4()
    now_utc = datetime(2026, 12, 30, 8, 30, 15, 123456, tzinfo=UTC)
    naive_dt = datetime(2026, 12, 30, 8, 30, 15)
    sample = {
        "none": None,
        "bool_t": True,
        "bool_f": False,
        "int": 42,
        "float": 3.14,
        "nan": float("nan"),
        "pos_inf": float("inf"),
        "neg_inf": float("-inf"),
        "str": "hello 世界",
        "bytes": b"\x00\x01binary\xff",
        "list": [1, "two", True],
        "tuple": (1, "two", (3, 4)),
        "set": {1, 2, 3},
        "frozenset": frozenset({"a", "b"}),
        "datetime_utc": now_utc,
        "datetime_naive": naive_dt,
        "date": date(2026, 12, 30),
        "time": time(9, 15, 30, 500),
        "timedelta": timedelta(days=2, seconds=3661, microseconds=789),
        "uuid": uid,
        "decimal": Decimal("12345.67890"),
        "path": Path("a/b/c.txt"),
        "posix_path": PurePosixPath("/var/log/app.log"),
        "win_path": PureWindowsPath(r"C:\Users\dev\app.py"),
        "enum": _Color.BLUE,
        "int_enum": _Priority.HIGH,
        "str_enum": _Mode.SAFE,
        "pydantic": _ItemModel(name="widget", tags=["x", "y"]),
        "aliased": _AliasedModel(userName="alice", count=3),
        "extra_model": _ExtraModel(base=1, extra_field=[1, 2]),
        "dc_mutable": _MutableDC(title="todo", items=[1, 2]),
        "dc_frozen": _FrozenSlotsDC(key="k", values=(10, 20)),
        "custom": _CustomObj(label="c1", payload={"dt": now_utc, "nums": (1, 2)}),
        "core_loop": LoopIteration("loop_a", 3),
        "core_error": ErrorInfo(
            type="ValueError",
            message="bad",
            node_id="n1",
            scope=(("loop_a", 3),),
        ),
        "core_timing": RuntimeEventTiming(
            elapsed_ns=100,
            conditions={"e1": RuntimeEventTiming(elapsed_ns=20)},
        ),
        "composite_dict": {
            ("node", (LoopIteration("loop_a", 0),)): "occ-val",
            0: "int-key",
            _Mode.FAST: "str-enum-key",
            frozenset({1, 2}): "fset-key",
            uid: "uuid-key",
        },
    }

    encoded = codec.encode(sample, strict=True)
    wire = _json_roundtrip(encoded)
    decoded = codec.decode(wire)

    assert decoded["none"] is None
    assert decoded["bool_t"] is True and type(decoded["bool_t"]) is bool
    assert decoded["bool_f"] is False and type(decoded["bool_f"]) is bool
    assert decoded["int"] == 42 and type(decoded["int"]) is int
    assert decoded["float"] == 3.14
    assert math.isnan(decoded["nan"])
    assert math.isinf(decoded["pos_inf"]) and decoded["pos_inf"] > 0
    assert math.isinf(decoded["neg_inf"]) and decoded["neg_inf"] < 0
    assert decoded["str"] == "hello 世界"
    assert decoded["bytes"] == b"\x00\x01binary\xff"
    assert decoded["list"] == [1, "two", True]
    assert decoded["tuple"] == (1, "two", (3, 4)) and type(decoded["tuple"]) is tuple
    assert decoded["set"] == {1, 2, 3} and type(decoded["set"]) is set
    assert decoded["frozenset"] == frozenset({"a", "b"})
    assert type(decoded["frozenset"]) is frozenset
    assert decoded["datetime_utc"] == now_utc
    assert decoded["datetime_naive"] == naive_dt
    assert decoded["date"] == date(2026, 12, 30) and type(decoded["date"]) is date
    assert decoded["time"] == time(9, 15, 30, 500)
    assert decoded["timedelta"] == timedelta(days=2, seconds=3661, microseconds=789)
    assert decoded["uuid"] == uid
    assert decoded["decimal"] == Decimal("12345.67890")
    assert decoded["path"] == Path("a/b/c.txt") and isinstance(decoded["path"], Path)
    assert decoded["posix_path"] == PurePosixPath("/var/log/app.log")
    assert type(decoded["posix_path"]) is PurePosixPath
    assert decoded["win_path"] == PureWindowsPath(r"C:\Users\dev\app.py")
    assert type(decoded["win_path"]) is PureWindowsPath
    assert decoded["enum"] is _Color.BLUE
    assert decoded["int_enum"] is _Priority.HIGH
    assert decoded["str_enum"] is _Mode.SAFE
    assert decoded["pydantic"] == _ItemModel(name="widget", tags=["x", "y"])
    assert decoded["aliased"] == _AliasedModel(userName="alice", count=3)
    assert decoded["extra_model"].base == 1
    assert decoded["extra_model"].model_extra == {"extra_field": [1, 2]}
    assert decoded["dc_mutable"] == _MutableDC(title="todo", items=[1, 2])
    assert decoded["dc_mutable"].computed == 2
    assert decoded["dc_frozen"] == _FrozenSlotsDC(key="k", values=(10, 20))
    assert decoded["custom"] == _CustomObj(
        label="c1", payload={"dt": now_utc, "nums": (1, 2)}
    )
    assert decoded["core_loop"] == LoopIteration("loop_a", 3)
    assert type(decoded["core_loop"]) is LoopIteration
    assert decoded["core_error"] == sample["core_error"]
    assert type(decoded["core_error"]) is ErrorInfo
    assert decoded["core_timing"] == sample["core_timing"]

    comp = decoded["composite_dict"]
    assert comp[("node", (LoopIteration("loop_a", 0),))] == "occ-val"
    assert comp[0] == "int-key"
    assert comp[_Mode.FAST] == "str-enum-key"
    assert any(type(k) is _Mode and k is _Mode.FAST for k in comp)
    assert comp[frozenset({1, 2})] == "fset-key"
    assert comp[uid] == "uuid-key"


# ---------------------------------------------------------------------------
# 3. Trust Boundaries, Explicit as_type, Conflicts & Missing/Unlocatable Types
# ---------------------------------------------------------------------------


def test_codec_trust_boundaries_explicit_as_type_and_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_codec = DefaultCodec()

    # Built-in Core types decode automatically by default without trusted_modules.
    core_wire = _json_roundtrip(
        default_codec.encode(
            {"loop": LoopIteration("L", 1), "err": ErrorInfo("E", "msg")}, strict=True
        )
    )
    assert default_codec.decode(core_wire) == {
        "loop": LoopIteration("L", 1),
        "err": ErrorInfo("E", "msg"),
    }

    # Application types in sys.modules are REJECTED by default automatic decoding.
    encoded_model = _json_roundtrip(
        default_codec.encode(_ItemModel(name="a", tags=["t"]), strict=True)
    )
    with pytest.raises(CodecError, match="Untrusted type"):
        default_codec.decode(encoded_model)

    # Arbitrary stdlib/gadget payloads (even in sys.modules) are REJECTED.
    for hostile in (
        {"__aa__": "custom", "type": "os:system", "data": {}},
        {"__aa__": "custom", "type": "builtins:eval", "data": {}},
        {"__aa__": "dataclass", "type": "nonexistent_evil_mod:Evil", "data": {}},
    ):
        with pytest.raises(CodecError):
            default_codec.decode(hostile)

    # Segment-boundary prefix matching: prefix "pkg_a" must NOT match "pkg_a_evil".
    evil_mod = types.ModuleType("pkg_a_evil")

    class _EvilModel(BaseModel):
        x: int

    _EvilModel.__module__ = "pkg_a_evil"
    _EvilModel.__qualname__ = "_EvilModel"
    evil_mod._EvilModel = _EvilModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pkg_a_evil", evil_mod)

    scoped_codec = DefaultCodec(trusted_modules=("pkg_a",))
    evil_encoded = _json_roundtrip(scoped_codec.encode(_EvilModel(x=1), strict=True))
    with pytest.raises(CodecError, match="Untrusted type"):
        scoped_codec.decode(evil_encoded)

    # Trusted sub-module matches segment boundary ("pkg_a" matches "pkg_a.sub").
    sub_mod = types.ModuleType("pkg_a.sub")

    class _GoodSubModel(BaseModel):
        y: int

    _GoodSubModel.__module__ = "pkg_a.sub"
    _GoodSubModel.__qualname__ = "_GoodSubModel"
    sub_mod._GoodSubModel = _GoodSubModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pkg_a.sub", sub_mod)
    sub_encoded = _json_roundtrip(scoped_codec.encode(_GoodSubModel(y=7), strict=True))
    assert scoped_codec.decode(sub_encoded) == _GoodSubModel(y=7)

    # Re-export gadget protection: trusted module re-exporting untrusted class is rejected.
    good_mod = types.ModuleType("pkg_a")
    good_mod.ReexportedEvil = _EvilModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pkg_a", good_mod)
    with pytest.raises(CodecError, match="untrusted module"):
        scoped_codec.decode(
            {
                "__aa__": "pydantic",
                "type": "pkg_a:ReexportedEvil",
                "fields": {"x": 1},
            }
        )

    # Explicit as_type decodes directly WITHOUT requiring trusted_modules AND without
    # importing the payload's module.
    decoded_explicit = default_codec.decode(encoded_model, as_type=_ItemModel)
    assert decoded_explicit == _ItemModel(name="a", tags=["t"])

    # Plain untagged JSON decodes cleanly with explicit as_type.
    assert default_codec.decode(
        {"name": "plain", "tags": ["a"]}, as_type=_ItemModel
    ) == _ItemModel(name="plain", tags=["a"])
    assert default_codec.decode(
        {"userName": "bob", "count": 2}, as_type=_AliasedModel
    ) == _AliasedModel(userName="bob", count=2)
    assert default_codec.decode(
        {"label": "c", "payload": 7}, as_type=_CustomObj
    ) == _CustomObj(label="c", payload=7)

    # Type conflicts raise CodecError WITHOUT importing the payload's module.
    import_called = False
    real_import = __import__

    def _spy_import(name: str, *args: Any, **kwargs: Any) -> Any:
        nonlocal import_called
        if name == "never_import_me":
            import_called = True
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _spy_import)
    with pytest.raises(CodecError, match="Type conflict"):
        default_codec.decode(
            {
                "__aa__": "pydantic",
                "type": "never_import_me:Ghost",
                "fields": {"name": "x"},
            },
            as_type=_ItemModel,
        )
    assert not import_called

    with pytest.raises(CodecError, match="Type conflict"):
        default_codec.decode(encoded_model, as_type=_OtherModel)
    with pytest.raises(CodecError, match="Type conflict"):
        default_codec.decode(default_codec.encode((1, 2)), as_type=set)
    with pytest.raises(CodecError, match="Expected int"):
        default_codec.decode(default_codec.encode(True), as_type=int)
    with pytest.raises(CodecError, match="Type conflict"):
        default_codec.decode(
            default_codec.encode(datetime(2026, 1, 1, 12, 0)), as_type=date
        )

    # Nested automatic decoding inside explicit as_type still enforces trust boundary.
    nested_payload = {
        "name": "outer",
        "tags": [
            {
                "__aa__": "pydantic",
                "type": f"{__name__}:_OtherModel",
                "fields": {"name": "inner"},
            }
        ],
    }
    with pytest.raises(CodecError, match="Untrusted type"):
        default_codec.decode(nested_payload, as_type=_ItemModel)

    # Missing type after code move/deletion raises CodecError with path.
    trusted_codec = DefaultCodec(trusted_modules=("pkg_a",))
    with pytest.raises(CodecError, match="no longer exists"):
        trusted_codec.decode(
            {"__aa__": "pydantic", "type": "pkg_a:DeletedClass", "fields": {}}
        )


def test_codec_unlocatable_and_non_strict_vs_strict_failures() -> None:
    codec = DefaultCodec(trusted_modules=(__name__,))

    # Local class inside function cannot be located -> strict=True fails immediately.
    @dataclass
    class _LocalDC:
        x: int

    class _LocalModel(BaseModel):
        x: int

    with pytest.raises(CodecError, match="not locatable"):
        codec.encode(_LocalDC(x=1), strict=True)
    with pytest.raises(CodecError, match="not locatable"):
        codec.encode(_LocalModel(x=1), strict=True)

    # Export-only object (to_dict without from_dict): allowed in strict=False + json_view,
    # rejected immediately in strict=True.
    exp = _ExportOnlyObj("report", 7)
    with pytest.raises(CodecError, match="from_dict"):
        codec.encode(exp, strict=True)
    exp_encoded = _json_roundtrip(codec.encode(exp, strict=False))
    assert codec.json_view(exp_encoded) == {"name": "report", "count": 7}
    with pytest.raises(CodecError, match="from_dict"):
        codec.decode(exp_encoded)

    # Unsupported opaque value: strict=True fails with path & type; strict=False degrades
    # locally without repr() or __dict__ leakage, preserving sibling fields.
    opaque = _OpaqueObject("my-secret-token")
    with pytest.raises(CodecError, match=r"\$\['bad'\]"):
        codec.encode({"ok": 1, "bad": opaque}, strict=True)

    degraded_encoded = _json_roundtrip(
        codec.encode({"ok": 1, "bad": opaque}, strict=False)
    )
    raw_json = json.dumps(degraded_encoded)
    assert "SECRET_REPR" not in raw_json
    assert "my-secret-token" not in raw_json

    decoded = codec.decode(degraded_encoded)
    assert decoded["ok"] == 1
    assert isinstance(decoded["bad"], DegradedValue)
    assert decoded["bad"].type.endswith(":_OpaqueObject")
    with pytest.raises(CodecError):
        codec.decode(degraded_encoded["bad"], as_type=int)


# ---------------------------------------------------------------------------
# 4. Marker Collision, JSON View Isolation & Expansion Protection
# ---------------------------------------------------------------------------


def test_codec_marker_collision_and_json_view_without_business_classes() -> None:
    codec = DefaultCodec(trusted_modules=(__name__,))

    # Business dicts containing internal codec marker key must NOT collide.
    tricky = {
        "fake_tuple": {"__aa__": "tuple", "items": [1, 2]},
        "fake_ref": {"__aa__": "ref", "id": 99},
        "fake_degraded": {"__aa__": "degraded", "type": "x", "reason": "y"},
        "real_tuple": (1, 2),
    }
    wire = _json_roundtrip(codec.encode(tricky, strict=True))
    decoded = codec.decode(wire)
    assert decoded == tricky
    assert type(decoded["fake_tuple"]) is dict
    assert type(decoded["real_tuple"]) is tuple

    view = codec.json_view(wire)
    assert view["fake_tuple"] == {"__aa__": "tuple", "items": [1, 2]}
    assert view["fake_ref"] == {"__aa__": "ref", "id": 99}
    assert view["real_tuple"] == [1, 2]

    # json_view NEVER imports business modules or invokes from_dict / model_validate.
    before_calls = _CustomObj.from_dict_calls
    custom_wire = _json_roundtrip(
        codec.encode(
            {"obj": _CustomObj("lbl", [1, 2]), "m": _ItemModel(name="n", tags=["t"])},
            strict=True,
        )
    )
    # Replace module path with a non-existent module to prove json_view never imports it.
    custom_wire["obj"]["type"] = "uninstalled_pkg.deleted:GhostCustom"
    custom_wire["m"]["type"] = "uninstalled_pkg.deleted:GhostModel"

    default_codec = DefaultCodec()
    view_no_class = default_codec.json_view(custom_wire)
    assert view_no_class == {
        "obj": {"label": "lbl", "payload": [1, 2]},
        "m": {"name": "n", "tags": ["t"]},
    }
    assert _CustomObj.from_dict_calls == before_calls

    # json_view expands non-cyclic shared references with zero internal markers exposed.
    shared = [1, 2, 3]
    shared_wire = _json_roundtrip(codec.encode({"x": shared, "y": shared}, strict=True))
    shared_view = default_codec.json_view(shared_wire)
    assert shared_view == {"x": [1, 2, 3], "y": [1, 2, 3]}
    assert "__aa__" not in json.dumps(shared_view)

    # Protection against exponential DAG expansion, excessive depth, and cyclic refs.
    dag: Any = [1, 2]
    for _ in range(18):
        dag = [dag, dag]
    dag_wire = _json_roundtrip(codec.encode(dag, strict=True))
    bounded_codec = DefaultCodec(max_json_view_depth=32, max_json_view_nodes=500)
    with pytest.raises(CodecError, match="expanded node limit"):
        bounded_codec.json_view(dag_wire)

    deep: Any = 1
    for _ in range(40):
        deep = [deep]
    deep_wire = _json_roundtrip(codec.encode(deep, strict=True))
    with pytest.raises(CodecError, match="maximum nesting depth"):
        DefaultCodec(max_json_view_depth=10).json_view(deep_wire)

    crafted_cycle = {"__aa__": "list", "id": 1, "items": [{"__aa__": "ref", "id": 1}]}
    with pytest.raises(CodecError, match="Cyclic reference"):
        default_codec.json_view(crafted_cycle)
    with pytest.raises(CodecError):
        default_codec.decode(crafted_cycle)


# ---------------------------------------------------------------------------
# 5. Shared References (incl. Pydantic), Cycles & Point-in-Time Isolation
# ---------------------------------------------------------------------------


def test_codec_shared_references_pydantic_dataclass_and_containers() -> None:
    codec = DefaultCodec(trusted_modules=(__name__,))

    # 1. Shared list, dict, set, dataclass, custom object across graph.
    shared_list = [1, 2]
    shared_dict = {"k": "v"}
    shared_set = {10, 20}
    shared_dc = _MutableDC(title="s", items=shared_list)
    shared_custom = _CustomObj("c", shared_list)

    root = {
        "l1": shared_list,
        "l2": shared_list,
        "d1": shared_dict,
        "d2": shared_dict,
        "s1": shared_set,
        "s2": shared_set,
        "dc1": shared_dc,
        "dc2": shared_dc,
        "c1": shared_custom,
        "c2": shared_custom,
    }
    wire = _json_roundtrip(codec.encode(root, strict=True))
    decoded = codec.decode(wire)

    assert decoded["l1"] is decoded["l2"]
    assert decoded["d1"] is decoded["d2"]
    assert decoded["s1"] is decoded["s2"]
    assert decoded["dc1"] is decoded["dc2"]
    assert decoded["c1"] is decoded["c2"]
    assert decoded["dc1"].items is decoded["l1"]
    assert decoded["c1"].payload is decoded["l1"]

    decoded["l1"].append(99)
    assert decoded["l2"] == [1, 2, 99]
    assert decoded["dc1"].items == [1, 2, 99]
    assert decoded["c1"].payload == [1, 2, 99]

    # 2. Pydantic model with two fields ACTUALLY sharing the same list:
    # encode(strict=True) -> JSON roundtrip -> decode preserves `is` & mutation visibility.
    py_shared = [1, 2]
    m_shared = _SharedListsModel.model_construct(a=py_shared, b=py_shared)
    assert m_shared.a is m_shared.b

    m_wire = _json_roundtrip(
        codec.encode({"m": m_shared, "ext": py_shared}, strict=True)
    )
    m_decoded = codec.decode(m_wire)
    assert isinstance(m_decoded["m"], _SharedListsModel)
    assert m_decoded["m"].a is m_decoded["m"].b
    assert m_decoded["m"].a is m_decoded["ext"]
    m_decoded["m"].a.append(3)
    assert m_decoded["m"].b == [1, 2, 3]
    assert m_decoded["ext"] == [1, 2, 3]

    # Also works via explicit as_type without trusted_modules.
    m_only_wire = _json_roundtrip(codec.encode(m_shared, strict=True))
    m_explicit = DefaultCodec().decode(m_only_wire, as_type=_SharedListsModel)
    assert m_explicit.a is m_explicit.b
    m_explicit.a.append(4)
    assert m_explicit.b == [1, 2, 4]

    # Frozen Pydantic model with two fields sharing a mutable list.
    f_shared = [7, 8]
    f_model = _FrozenModel.model_construct(left=f_shared, right=f_shared)
    f_decoded = codec.decode(_json_roundtrip(codec.encode(f_model, strict=True)))
    assert f_decoded.left is f_decoded.right
    f_decoded.left.append(9)
    assert f_decoded.right == [7, 8, 9]

    # Nested shared list inside a Pydantic list[list[int]] field.
    inner = [5, 6]
    n_model = _NestedSharedModel.model_construct(nested=[inner], alias_ref=inner)
    n_decoded = codec.decode(_json_roundtrip(codec.encode(n_model, strict=True)))
    assert n_decoded.nested[0] is n_decoded.alias_ref
    n_decoded.alias_ref.append(7)
    assert n_decoded.nested[0] == [5, 6, 7]

    # Normal Pydantic construction where Pydantic ALREADY copied `a` and `b` before encode:
    # pre-encode identity is distinct, so decoded fields remain distinct.
    distinct_src = [1, 2]
    m_distinct = _SharedListsModel(a=distinct_src, b=distinct_src)
    assert m_distinct.a is not m_distinct.b
    m_distinct_dec = codec.decode(
        _json_roundtrip(codec.encode(m_distinct, strict=True))
    )
    assert m_distinct_dec.a == [1, 2]
    assert m_distinct_dec.a is not m_distinct_dec.b

    # Snapshot restore preserves completed state of a model with a transforming validator
    # without re-running the validator, while plain JSON decode still runs it.
    t_shared = [2, 4]
    t_model = _TransformingSharedModel.model_construct(a=t_shared, b=t_shared)
    t_wire = _json_roundtrip(codec.encode(t_model, strict=True))
    t_decoded = codec.decode(t_wire)
    assert t_decoded.a is t_decoded.b
    assert t_decoded.a == [2, 4]
    plain_t = DefaultCodec().decode(
        {"a": [1, 2], "b": [1, 2]}, as_type=_TransformingSharedModel
    )
    assert plain_t.a == [2, 4]
    assert plain_t.b == [1, 2]

    # Un-coerced mismatched types inside a shared container snapshot are rejected directly
    # (snapshot checks never coerce values or write transformed values back).
    coerced_shared: Any = ["1", "2"]
    c_model = _SharedListsModel.model_construct(a=coerced_shared, b=coerced_shared)
    c_wire = _json_roundtrip(codec.encode(c_model, strict=True))
    with pytest.raises(CodecError, match="Pydantic validation failed"):
        codec.decode(c_wire)

    # Invalid Pydantic data still fails validation (never skips model_validate).
    bad_wire = _json_roundtrip(
        codec.encode(
            _SharedListsModel.model_construct(a=["not-an-int"], b=["not-an-int"]),
            strict=False,
        )
    )
    with pytest.raises(CodecError, match="Pydantic validation failed"):
        codec.decode(bad_wire)


def test_codec_cycles_and_point_in_time_isolation() -> None:
    codec = DefaultCodec()

    # Circular reference fails clearly in strict=True, degrades safely in strict=False.
    cyclic: list[Any] = []
    cyclic.append(cyclic)
    with pytest.raises(CodecError, match="Circular reference"):
        codec.encode(cyclic, strict=True)

    degraded_cycle = _json_roundtrip(codec.encode(cyclic, strict=False))
    decoded_cycle = codec.decode(degraded_cycle)
    assert len(decoded_cycle) == 1
    assert isinstance(decoded_cycle[0], DegradedValue)
    assert decoded_cycle[0].reason == "circular reference"

    # Point-in-time isolation: mutating source after encode never alters snapshot,
    # and independent encodes do not share mutable state.
    source = {"items": [1, 2], "nested": {"count": 1}}
    snap1 = codec.encode(source, strict=True)
    source["items"].append(3)
    source["nested"]["count"] = 2
    snap2 = codec.encode(source, strict=True)

    d1 = codec.decode(_json_roundtrip(snap1))
    d2 = codec.decode(_json_roundtrip(snap2))
    assert d1 == {"items": [1, 2], "nested": {"count": 1}}
    assert d2 == {"items": [1, 2, 3], "nested": {"count": 2}}
    d1["items"].append(999)
    assert codec.decode(_json_roundtrip(snap1))["items"] == [1, 2]


def test_codec_on_demand_trusted_import_and_custom_codec_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Create an unloaded module on disk to verify on-demand import ONLY for trusted_modules.
    mod_name = "trusted_on_demand_test_mod"
    mod_file = tmp_path / f"{mod_name}.py"
    mod_file.write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class DynamicRecord:\n"
        "    name: str\n"
        "    count: int\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, mod_name, raising=False)

    payload = {
        "__aa__": "dataclass",
        "type": f"{mod_name}:DynamicRecord",
        "fields": {"name": "alpha", "count": 7},
    }

    # Untrusted codec MUST NOT import the module.
    with pytest.raises(CodecError, match="Untrusted type"):
        DefaultCodec().decode(payload)
    assert mod_name not in sys.modules

    # Trusted codec imports on demand and restores the dataclass cleanly.
    trusted_codec = DefaultCodec(trusted_modules=(mod_name,))
    try:
        restored = trusted_codec.decode(payload)
        assert mod_name in sys.modules
        assert restored.name == "alpha"
        assert restored.count == 7
    finally:
        sys.modules.pop(mod_name, None)

    # Custom Codec implementation can replace DefaultCodec seamlessly.
    class _PrefixCodec:
        def encode(self, value: Any, *, strict: bool = False) -> Any:
            return {"custom_encoded": value, "strict": strict}

        def decode(self, value: Any, as_type: Any = None) -> Any:
            return value["custom_encoded"]

        def json_view(self, value: Any) -> Any:
            return value["custom_encoded"]

    custom = _PrefixCodec()
    ev = UserEvent("inv-c", 1, 100, "ping", {"hello": "world"}, persist=True)
    rec = UserEventRecord.from_core(ev, codec=custom)
    assert rec.data == {"custom_encoded": {"hello": "world"}, "strict": False}
    assert custom.decode(rec.data) == {"hello": "world"}
    assert custom.json_view(rec.data) == {"hello": "world"}


# ---------------------------------------------------------------------------
# 6. Phase 3 Review Regressions (P1-01, P1-02, P2-01, P2-02, P2-03)
# ---------------------------------------------------------------------------


def test_p1_01_decode_resolves_forward_refs_duplicates_missing_and_cycles() -> None:
    codec = DefaultCodec(trusted_modules=(__name__,))

    shared_list = [1, 2]
    shared_dict = {"k": shared_list}
    shared_set = {10, 20}
    shared_model = _ItemModel.model_construct(name="shared", tags=["t"])
    shared_dc = _MutableDC(title="dc", items=shared_list)
    shared_custom = _CustomObj("cust", shared_list)

    # Place definitions under "z_*" keys and references under "a_*" keys so
    # json.dumps(..., sort_keys=True) places every ref BEFORE its definition.
    payload = {
        "z_list": shared_list,
        "a_list": shared_list,
        "z_dict": shared_dict,
        "a_dict": shared_dict,
        "z_set": shared_set,
        "a_set": shared_set,
        "z_model": shared_model,
        "a_model": shared_model,
        "z_dc": shared_dc,
        "a_dc": shared_dc,
        "z_custom": shared_custom,
        "a_custom": shared_custom,
    }
    encoded = codec.encode(payload, strict=True)

    # Normal key order and sorted key order must decode to identical shared graphs,
    # constructing each shared object at most once.
    for sort_keys in (False, True):
        wire = json.loads(json.dumps(encoded, sort_keys=sort_keys, allow_nan=False))
        before_calls = _CustomObj.from_dict_calls
        decoded = codec.decode(wire)
        assert _CustomObj.from_dict_calls == before_calls + 1

        assert decoded["a_list"] is decoded["z_list"]
        assert decoded["a_dict"] is decoded["z_dict"]
        assert decoded["a_dict"]["k"] is decoded["z_list"]
        assert decoded["a_set"] is decoded["z_set"]
        assert decoded["a_model"] is decoded["z_model"]
        assert decoded["a_dc"] is decoded["z_dc"]
        assert decoded["a_dc"].items is decoded["z_list"]
        assert decoded["a_custom"] is decoded["z_custom"]
        assert decoded["a_custom"].payload is decoded["z_list"]

        decoded["a_list"].append(99)
        assert decoded["z_list"] == [1, 2, 99]
        assert decoded["z_dict"]["k"] == [1, 2, 99]
        assert decoded["z_dc"].items == [1, 2, 99]
        assert decoded["z_custom"].payload == [1, 2, 99]

    # Duplicate definition ID raises locatable CodecError.
    dup_wire = {
        "a": {"__aa__": "list", "id": 1, "items": [1]},
        "b": {"__aa__": "list", "id": 1, "items": [2]},
    }
    with pytest.raises(CodecError, match=r"Duplicate ref id 1.*\$\['b'\]"):
        codec.decode(dup_wire)

    # Missing definition ID raises locatable CodecError.
    missing_wire = {"a": {"__aa__": "ref", "id": 99}}
    with pytest.raises(CodecError, match=r"Unresolved reference id 99.*\$\['a'\]"):
        codec.decode(missing_wire)

    # Non-int ref ID (including bool) raises locatable CodecError.
    with pytest.raises(CodecError, match=r"\$\['a'\]"):
        codec.decode({"a": {"__aa__": "list", "id": True, "items": []}})

    # Indirect 2-node reference cycle raises locatable CodecError (no RecursionError).
    indirect_cycle = {
        "a": {"__aa__": "ref", "id": 1},
        "x": {"__aa__": "list", "id": 1, "items": [{"__aa__": "ref", "id": 2}]},
        "y": {"__aa__": "list", "id": 2, "items": [{"__aa__": "ref", "id": 1}]},
    }
    with pytest.raises(CodecError, match=r"Cyclic reference"):
        codec.decode(indirect_cycle)


def test_p1_02_strict_snapshot_preserves_completed_model_state_and_fields_set() -> None:
    codec = DefaultCodec(trusted_modules=(__name__,))
    default_codec = DefaultCodec()

    # 1. Pydantic field_validator that mutates n (+1) must NOT re-run on snapshot decode.
    m = _IncrementingModel(n=1)
    assert m.n == 2
    wire = _json_roundtrip(codec.encode(m, strict=True))
    restored = codec.decode(wire)
    assert isinstance(restored, _IncrementingModel)
    assert restored.n == 2

    # Repeated strict encode -> JSON -> decode cycles must never accumulate.
    cur = restored
    for _ in range(3):
        cur = codec.decode(_json_roundtrip(codec.encode(cur, strict=True)))
        assert cur.n == 2

    # Explicit as_type on snapshot preserves completed state; untrusted auto-decode still fails.
    assert default_codec.decode(wire, as_type=_IncrementingModel).n == 2
    with pytest.raises(CodecError, match="Untrusted type"):
        default_codec.decode(wire)

    # 2. Pydantic model_validator and Annotated AfterValidator must NOT re-run on snapshot decode.
    mv = _IncrementingModelValidator(n=1)
    assert mv.n == 2
    for _ in range(3):
        mv = codec.decode(_json_roundtrip(codec.encode(mv, strict=True)))
        assert mv.n == 2

    av = _AnnotatedIncModel(n=1)
    assert av.n == 2
    for _ in range(3):
        av = codec.decode(_json_roundtrip(codec.encode(av, strict=True)))
        assert av.n == 2
    assert default_codec.decode({"n": 1}, as_type=_AnnotatedIncModel).n == 2

    # 3. Nested revalidate_instances="always" inside another model (with Field(min_length=1))
    # must NOT re-validate inner model, and keeps shared identity.
    inc_inner = _IncrementingRevalidateModel(n=1)
    assert inc_inner.n == 2
    holder = _RevalidateHolderModel.model_construct(
        _fields_set={"child", "items"}, child=inc_inner, items=[inc_inner]
    )
    holder_restored = codec.decode(_json_roundtrip(codec.encode(holder, strict=True)))
    assert holder_restored.child.n == 2
    assert holder_restored.items[0].n == 2
    assert holder_restored.child is holder_restored.items[0]

    # 4. Dataclass __post_init__ that mutates n (+1) must NOT re-run on snapshot decode.
    before_dc_calls = _IncrementingDC.post_init_calls
    dc = _IncrementingDC(n=1)
    assert dc.n == 2
    assert _IncrementingDC.post_init_calls == before_dc_calls + 1

    dc_cur = dc
    for _ in range(3):
        dc_wire = _json_roundtrip(codec.encode(dc_cur, strict=True))
        dc_cur = codec.decode(dc_wire)
        assert isinstance(dc_cur, _IncrementingDC)
        assert dc_cur.n == 2
    assert _IncrementingDC.post_init_calls == before_dc_calls + 1
    assert default_codec.decode(dc_wire, as_type=_IncrementingDC).n == 2
    assert _IncrementingDC.post_init_calls == before_dc_calls + 1

    # Dataclass with required InitVar also restores completed state cleanly.
    iv_dc = _InitVarDC(3, 5)
    assert iv_dc.x == 15
    assert codec.decode(_json_roundtrip(codec.encode(iv_dc, strict=True))).x == 15

    # 5. Pydantic model_fields_set & model_dump(exclude_unset=True) preserved exactly
    # for both omitted defaults and explicitly passed identical defaults.
    omitted = _DefaultFieldsModel()
    assert omitted.model_fields_set == set()
    assert omitted.model_dump(exclude_unset=True) == {}
    omitted_restored = codec.decode(_json_roundtrip(codec.encode(omitted, strict=True)))
    assert omitted_restored.a == 0
    assert omitted_restored.b == "x"
    assert omitted_restored.model_fields_set == set()
    assert omitted_restored.model_dump(exclude_unset=True) == {}

    explicit = _DefaultFieldsModel(a=0)
    assert explicit.model_fields_set == {"a"}
    assert explicit.model_dump(exclude_unset=True) == {"a": 0}
    explicit_restored = codec.decode(
        _json_roundtrip(codec.encode(explicit, strict=True))
    )
    assert explicit_restored.a == 0
    assert explicit_restored.b == "x"
    assert explicit_restored.model_fields_set == {"a"}
    assert explicit_restored.model_dump(exclude_unset=True) == {"a": 0}

    # 6. Plain JSON with explicit as_type STILL runs normal validation & __post_init__.
    assert default_codec.decode({"n": 1}, as_type=_IncrementingModel).n == 2
    before_plain_dc = _IncrementingDC.post_init_calls
    assert default_codec.decode({"n": 1}, as_type=_IncrementingDC).n == 2
    assert _IncrementingDC.post_init_calls == before_plain_dc + 1
    assert (
        default_codec.decode({}, as_type=_DefaultFieldsModel).model_dump(
            exclude_unset=True
        )
        == {}
    )
    assert default_codec.decode({"a": 0}, as_type=_DefaultFieldsModel).model_dump(
        exclude_unset=True
    ) == {"a": 0}

    # 7. Unrecoverable models rejected upfront at strict=True encode time with path & type.
    # Default-valued PrivateAttr is recoverable; mutated PrivateAttr is rejected.
    priv_default = _PrivateAttrModel(x=1)
    assert codec.decode(_json_roundtrip(codec.encode(priv_default, strict=True))).x == 1
    priv_mutated = _PrivateAttrModel(x=1)
    priv_mutated._secret = 42
    with pytest.raises(CodecError, match=r"_PrivateAttrModel.*\$\['m'\]"):
        codec.encode({"m": priv_mutated}, strict=True)

    with pytest.raises(CodecError, match=r"_CustomNewModel.*\$\['m'\]"):
        codec.encode({"m": _CustomNewModel(x=1)}, strict=True)

    with pytest.raises(CodecError, match=r"_UndeclaredAttrDC.*\$\['dc'\]"):
        codec.encode({"dc": _UndeclaredAttrDC(x=5)}, strict=True)

    with pytest.raises(CodecError, match=r"_CustomNewDC.*\$\['dc'\]"):
        codec.encode({"dc": _CustomNewDC(x=5)}, strict=True)

    # 8. Tampered snapshots still fail field / schema validation (never silently skipped).
    cm = _ConstrainedModel(n=1)
    assert cm.n == 2
    cm_wire = _json_roundtrip(codec.encode(cm, strict=True))
    assert codec.decode(cm_wire).n == 2

    bad_constraint = copy.deepcopy(cm_wire)
    bad_constraint["fields"]["n"] = -5
    with pytest.raises(CodecError, match="Pydantic validation failed"):
        codec.decode(bad_constraint)

    bad_extra = copy.deepcopy(cm_wire)
    bad_extra["extra"] = {"rogue": 1}
    with pytest.raises(CodecError, match="Extra"):
        codec.decode(bad_extra)

    bad_missing = copy.deepcopy(cm_wire)
    del bad_missing["fields"]["n"]
    with pytest.raises(CodecError, match="Missing required field"):
        codec.decode(bad_missing)

    bad_dc_type = _json_roundtrip(codec.encode(dc, strict=True))
    bad_dc_type["fields"]["n"] = "not-an-int"
    with pytest.raises(CodecError, match="Dataclass validation failed"):
        codec.decode(bad_dc_type)

    bad_dc_unknown = _json_roundtrip(codec.encode(dc, strict=True))
    bad_dc_unknown["fields"]["unknown_col"] = 1
    with pytest.raises(CodecError, match="Unknown field"):
        codec.decode(bad_dc_unknown)


def test_p2_01_repeated_degraded_objects_never_emit_dangling_refs() -> None:
    codec = DefaultCodec(trusted_modules=(__name__,))

    for bad_obj in (_FailingToDictObj(), _NonMappingToDictObj()):
        # Repeated in a list with a sibling normal value.
        list_wire = _json_roundtrip(
            codec.encode([bad_obj, bad_obj, "ok"], strict=False)
        )
        list_view = codec.json_view(list_wire)
        assert "__aa__" not in json.dumps(list_view)
        assert len(list_view) == 3
        assert list_view[0]["degraded"] is True
        assert list_view[1]["degraded"] is True
        assert list_view[2] == "ok"

        list_decoded = codec.decode(list_wire)
        assert isinstance(list_decoded[0], DegradedValue)
        assert isinstance(list_decoded[1], DegradedValue)
        assert list_decoded[2] == "ok"

        # Repeated across different dict fields with a sibling normal value.
        dict_wire = _json_roundtrip(
            codec.encode({"first": bad_obj, "second": bad_obj, "ok": 42}, strict=False)
        )
        dict_view = codec.json_view(dict_wire)
        assert "__aa__" not in json.dumps(dict_view)
        assert dict_view["first"]["degraded"] is True
        assert dict_view["second"]["degraded"] is True
        assert dict_view["ok"] == 42

        dict_decoded = codec.decode(dict_wire)
        assert isinstance(dict_decoded["first"], DegradedValue)
        assert isinstance(dict_decoded["second"], DegradedValue)
        assert dict_decoded["ok"] == 42

        # Strict mode still rejects both objects clearly.
        with pytest.raises(CodecError):
            codec.encode([bad_obj, bad_obj], strict=True)


def test_p2_02_dict_keys_never_invoke_user_repr_during_encode() -> None:
    codec = DefaultCodec()
    bad_key = _BadReprKey()

    # 1. Direct dict key: strict=False degrades locally without calling __repr__/__str__.
    _BadReprKey.repr_calls = 0
    direct_wire = _json_roundtrip(
        codec.encode({bad_key: "secret", "ok": 123}, strict=False)
    )
    assert _BadReprKey.repr_calls == 0
    direct_view = codec.json_view(direct_wire)
    assert "__aa__" not in json.dumps(direct_view)
    assert {"key": "ok", "value": 123} in direct_view
    assert any(
        isinstance(entry["key"], dict)
        and entry["key"].get("degraded") is True
        and entry["value"] == "secret"
        for entry in direct_view
    )
    direct_decoded = codec.decode(direct_wire)
    assert direct_decoded["ok"] == 123
    assert any(isinstance(k, DegradedValue) for k in direct_decoded)
    assert _BadReprKey.repr_calls == 0

    # 2. Direct dict key: strict=True raises CodecError with path & type, never calls repr.
    _BadReprKey.repr_calls = 0
    with pytest.raises(CodecError, match=r"_BadReprKey.*\$\.<key:"):
        codec.encode({bad_key: "secret", "ok": 123}, strict=True)
    assert _BadReprKey.repr_calls == 0

    # 3. Tuple key containing bad_key: strict=False preserves sibling keys, repr_calls == 0.
    _BadReprKey.repr_calls = 0
    tuple_wire = _json_roundtrip(
        codec.encode({(1, bad_key): "v2", "ok": 456}, strict=False)
    )
    assert _BadReprKey.repr_calls == 0
    tuple_view = codec.json_view(tuple_wire)
    assert {"key": "ok", "value": 456} in tuple_view
    assert any(
        isinstance(entry["key"], list)
        and entry["key"][0] == 1
        and isinstance(entry["key"][1], dict)
        and entry["key"][1].get("degraded") is True
        for entry in tuple_view
    )

    # 4. Tuple key containing bad_key: strict=True raises CodecError with path, repr_calls == 0.
    _BadReprKey.repr_calls = 0
    with pytest.raises(CodecError, match=r"_BadReprKey.*\$\.<key:<tuple"):
        codec.encode({(1, bad_key): "v2", "ok": 456}, strict=True)
    assert _BadReprKey.repr_calls == 0

    # 5. Valid tuple keys still round-trip cleanly in strict=True.
    valid_tuple_dict = {(1, "a"): "first", ("b", 2): [10, 20]}
    assert (
        codec.decode(_json_roundtrip(codec.encode(valid_tuple_dict, strict=True)))
        == valid_tuple_dict
    )


def test_p2_03_json_view_handles_deep_nesting_and_budget_without_recursion_error() -> (
    None
):
    codec = DefaultCodec()

    # 1. 1500-level nested list MUST raise CodecError, never RecursionError.
    deep_1500: Any = 1
    for _ in range(1500):
        deep_1500 = [deep_1500]
    with pytest.raises(CodecError, match="maximum nesting depth"):
        codec.json_view(deep_1500)

    # 2. Large flat input exceeding max_json_view_nodes fails predictably.
    bounded = DefaultCodec(max_json_view_depth=10, max_json_view_nodes=50)
    with pytest.raises(CodecError, match="node limit"):
        bounded.json_view(list(range(200)))

    # 3. Exact boundary inputs MUST succeed (no double-charging between indexing & projection).
    exact_nodes_codec = DefaultCodec(max_json_view_depth=10, max_json_view_nodes=10)
    # 1 root list + 9 scalar elements = 10 nodes total.
    assert exact_nodes_codec.json_view(list(range(9))) == list(range(9))

    # 10 nested lists + 1 leaf scalar = depth 10, 11 nodes total.
    exact_depth_codec = DefaultCodec(max_json_view_depth=10, max_json_view_nodes=11)
    exact_depth: Any = 1
    for _ in range(10):
        exact_depth = [exact_depth]
    assert exact_depth_codec.json_view(exact_depth) is not None

    # 4. Exponential DAG expansion and cyclic refs fail with CodecError.
    dag: Any = [1, 2]
    for _ in range(18):
        dag = [dag, dag]
    dag_wire = _json_roundtrip(codec.encode(dag, strict=True))
    with pytest.raises(CodecError, match="expanded node limit"):
        DefaultCodec(max_json_view_depth=32, max_json_view_nodes=500).json_view(
            dag_wire
        )

    two_node_cycle = {
        "a": {"__aa__": "list", "id": 1, "items": [{"__aa__": "ref", "id": 2}]},
        "b": {"__aa__": "list", "id": 2, "items": [{"__aa__": "ref", "id": 1}]},
    }
    with pytest.raises(CodecError, match="Cyclic reference"):
        codec.json_view(two_node_cycle)

    # 5. Normal non-cyclic shared data (including sorted forward refs) expands cleanly
    # with zero internal markers and zero business class loading.
    shared = [1, 2]
    sorted_shared_wire = json.loads(
        json.dumps(
            codec.encode({"z": shared, "a": shared}, strict=True),
            sort_keys=True,
            allow_nan=False,
        )
    )
    view = codec.json_view(sorted_shared_wire)
    assert view == {"a": [1, 2], "z": [1, 2]}
    assert "__aa__" not in json.dumps(view)


# ---------------------------------------------------------------------------
# 7. Phase 3 R2 Review Regressions (HD-017: R2-01, R2-02, R2-03 & Same-Family)
# ---------------------------------------------------------------------------


def _strict_sorted_roundtrip(
    codec: DefaultCodec, obj: Any, *, as_type: Any = None
) -> Any:
    wire = codec.encode(obj, strict=True)
    sorted_json = json.loads(json.dumps(wire, sort_keys=True, allow_nan=False))
    return codec.decode(sorted_json, as_type=as_type)


def test_r2_01_model_post_init_not_rerun_on_snapshot_restore() -> None:
    codec = DefaultCodec(trusted_modules=(__name__,))
    default_codec = DefaultCodec()

    _PostInitHistory.post_init_calls = 0
    history = _PostInitHistory(items=[])
    assert history.items == ["created"]
    assert _PostInitHistory.post_init_calls == 1

    # Repeated strict JSON roundtrips (auto and explicit as_type) must never re-run model_post_init.
    cur = history
    for _ in range(3):
        cur = _strict_sorted_roundtrip(codec, cur)
        assert cur.items == ["created"]
    assert _PostInitHistory.post_init_calls == 1

    explicit_wire = json.loads(
        json.dumps(codec.encode(history, strict=True), sort_keys=True, allow_nan=False)
    )
    explicit_restored = default_codec.decode(explicit_wire, as_type=_PostInitHistory)
    assert explicit_restored.items == ["created"]
    assert _PostInitHistory.post_init_calls == 1

    # Nested revalidate_instances="always" with model_post_init inside parent list[T]
    # must also never re-run model_post_init.
    _PostInitRevalidateHistory.post_init_calls = 0
    inner = _PostInitRevalidateHistory(items=[])
    assert inner.items == ["created"]
    assert _PostInitRevalidateHistory.post_init_calls == 1
    holder = _PostInitHolder.model_construct(
        _fields_set={"history", "histories"}, history=inner, histories=[inner]
    )
    holder_restored = _strict_sorted_roundtrip(codec, holder)
    assert holder_restored.history is holder_restored.histories[0]
    assert holder_restored.history.items == ["created"]
    assert _PostInitRevalidateHistory.post_init_calls == 1

    # Plain untagged JSON with explicit as_type MUST invoke model_post_init exactly once.
    plain_restored = default_codec.decode({"items": []}, as_type=_PostInitHistory)
    assert plain_restored.items == ["created"]
    assert _PostInitHistory.post_init_calls == 2


def test_r2_02_saved_internal_fields_never_reinterpreted_via_input_aliases() -> None:
    codec = DefaultCodec(trusted_modules=(__name__,))
    default_codec = DefaultCodec()

    # 1. Colliding alias (a has alias="b", b has default="default").
    obj = _CollidingAliasPair(a="a", b="b")
    assert (obj.a, obj.b) == ("a", "b")
    assert obj.model_fields_set == {"a", "b"}

    wire = json.loads(
        json.dumps(codec.encode(obj, strict=True), sort_keys=True, allow_nan=False)
    )
    for restored in (
        codec.decode(wire),
        default_codec.decode(wire, as_type=_CollidingAliasPair),
    ):
        assert (restored.a, restored.b) == ("a", "b")
        assert restored.model_fields_set == {"a", "b"}
        assert restored.model_dump(exclude_unset=True) == {"a": "a", "b": "b"}

    # 2. Distinguish omitted default vs explicitly passed identical default.
    omitted = _CollidingAliasPair(a="a")
    omitted_wire = json.loads(
        json.dumps(codec.encode(omitted, strict=True), sort_keys=True, allow_nan=False)
    )
    for r_omit in (
        codec.decode(omitted_wire),
        default_codec.decode(omitted_wire, as_type=_CollidingAliasPair),
    ):
        assert (r_omit.a, r_omit.b) == ("a", "default")
        assert r_omit.model_fields_set == {"a"}
        assert r_omit.model_dump(exclude_unset=True) == {"a": "a"}

    explicit_def = _CollidingAliasPair(a="a", b="default")
    explicit_def_wire = json.loads(
        json.dumps(
            codec.encode(explicit_def, strict=True), sort_keys=True, allow_nan=False
        )
    )
    for r_exp in (
        codec.decode(explicit_def_wire),
        default_codec.decode(explicit_def_wire, as_type=_CollidingAliasPair),
    ):
        assert (r_exp.a, r_exp.b) == ("a", "default")
        assert r_exp.model_fields_set == {"a", "b"}
        assert r_exp.model_dump(exclude_unset=True) == {"a": "a", "b": "default"}

    # 3. Plain JSON with explicit as_type respects model_config alias rules.
    plain_pair = default_codec.decode({"a": "a", "b": "b"}, as_type=_CollidingAliasPair)
    assert (plain_pair.a, plain_pair.b) == ("a", "b")

    # 4. Same-family hazards: cyclic validation_alias / AliasChoices / AliasPath,
    # field named "cls", use_enum_values=True, and accessed @cached_property.
    swapped = _SwapAliasPair(a="first", b="second")
    assert (swapped.a, swapped.b) == ("second", "first")
    swapped_r = _strict_sorted_roundtrip(codec, swapped)
    assert (swapped_r.a, swapped_r.b) == (swapped.a, swapped.b) == ("second", "first")
    assert swapped_r.model_fields_set == {"a", "b"}

    kw_model = _ReservedKwargModel(cls="MyClass")
    kw_r = _strict_sorted_roundtrip(codec, kw_model)
    assert kw_r.cls == "MyClass"
    assert kw_r.value == 1
    assert kw_r.model_fields_set == {"cls"}

    enum_val_m = _UseEnumValuesModel(color=_Color.RED)
    assert enum_val_m.color == "red"
    enum_val_r = _strict_sorted_roundtrip(codec, enum_val_m)
    assert enum_val_r.color == "red" and type(enum_val_r.color) is str

    cp_m = _CachedPropModel(x=6)
    assert cp_m.doubled == 12
    assert _strict_sorted_roundtrip(codec, cp_m).doubled == 12

    cp_dc = _CachedPropDC(x=6)
    assert cp_dc.tripled == 18
    assert _strict_sorted_roundtrip(codec, cp_dc).tripled == 18


def test_r2_03_snapshot_preserves_exact_int_type_and_precision_without_coercion() -> (
    None
):
    codec = DefaultCodec(trusted_modules=(__name__,))

    # 1. Large integer > 2**53 in float-annotated dataclass must keep int type & exact precision.
    large = 2**53 + 1
    assert large == 9007199254740993
    assert int(float(large)) != large

    obj_large = _FloatAnnotatedData(large)
    restored_large = _strict_sorted_roundtrip(codec, obj_large)
    assert type(restored_large.count) is int
    assert restored_large.count == 9007199254740993

    # 2. Small integer in float-annotated dataclass must also keep int type (not 1.0 float).
    obj_small = _FloatAnnotatedData(1)
    restored_small = _strict_sorted_roundtrip(codec, obj_small)
    assert type(restored_small.count) is int
    assert restored_small.count == 1

    # 3. Presence or absence of unrelated shared references must not alter field value/type.
    shared_tag = ["shared"]
    with_shared = _strict_sorted_roundtrip(
        codec,
        {
            "large": _FloatAnnotatedData(large),
            "small": _FloatAnnotatedData(1),
            "s1": shared_tag,
            "s2": shared_tag,
        },
    )
    assert type(with_shared["large"].count) is int
    assert with_shared["large"].count == 9007199254740993
    assert type(with_shared["small"].count) is int
    assert with_shared["small"].count == 1
    assert with_shared["s1"] is with_shared["s2"]

    # 4. Same-family hazards: IntEnum inside int-annotated dataclass keeps IntEnum type,
    # and generic container as_type on encoded snapshot preserves shared references.
    enum_dc = _IntEnumAnnotatedData(priority=_Priority.HIGH)
    enum_dc_r = _strict_sorted_roundtrip(codec, enum_dc)
    assert type(enum_dc_r.priority) is _Priority
    assert enum_dc_r.priority is _Priority.HIGH

    shared_ints = [10, 20]
    list_of_shared = _strict_sorted_roundtrip(
        codec, [shared_ints, shared_ints], as_type=list[list[int]]
    )
    assert list_of_shared[0] is list_of_shared[1]


class _FactoryPrivate(BaseModel):
    items: list[str]
    _mark: int = PrivateAttr(
        default_factory=lambda data: data["items"].append("init") or 1
    )


class _SharedPrivate(BaseModel):
    items: list[str]
    _cache: list[str] = PrivateAttr(default=[])


def test_checkpoint_private_factory_never_mutates_resident_context() -> None:
    codec = DefaultCodec(trusted_types=[_FactoryPrivate])
    model = _FactoryPrivate(items=[])
    workflow = Workflow("private", (Node("exit", Operator("echo", lambda x: x)),), ())
    inv = Invocation(workflow, input=model, context={"history": model.items})
    assert model.items == ["init"]
    with pytest.raises(CodecError, match=r"_FactoryPrivate.*_mark"):
        CheckpointRecord.from_checkpoint("cp", inv.checkpoint(), codec=codec)
    assert inv.result.context["history"] is model.items
    assert model.items == ["init"]

    wire = _json_roundtrip(codec.encode(model))
    assert codec.json_view(wire) == {"items": ["init"]}
    with pytest.raises(CodecError, match=r"_FactoryPrivate.*_mark"):
        codec.decode(wire)
    assert codec.json_view(wire) == {"items": ["init"]}
    assert codec.decode({"items": []}, _FactoryPrivate).items == ["init"]


def test_private_alias_is_not_silently_replaced_by_equal_default() -> None:
    codec = DefaultCodec(trusted_types=[_SharedPrivate, _PrivateAttrModel])
    model = _SharedPrivate(items=[])
    model._cache = model.items
    with pytest.raises(CodecError, match=r"_SharedPrivate.*_cache"):
        codec.encode(model, strict=True)
    assert model._cache is model.items
    assert codec.json_view(codec.encode(model)) == {"items": []}
    restored = codec.decode(
        _json_roundtrip(codec.encode(_PrivateAttrModel(x=1), strict=True))
    )
    assert restored._secret == 0


def test_record_progress_version_defaults_factories_and_validation() -> None:
    wf = Workflow("pv-wf", (Node("exit", Operator("echo", lambda x: x)),), ())
    inv = Invocation(wf, invocation_id="pv-inv", input={"k": 1})

    rec_default = InvocationRecord.from_result(
        inv.result,
        workflow_id="pv-wf",
        workflow_version="0.1.0",
        created_at=100,
    )
    assert rec_default.progress_version == 0

    rec_v3 = InvocationRecord.from_result(
        inv.result,
        workflow_id="pv-wf",
        workflow_version="0.1.0",
        created_at=100,
        progress_version=3,
    )
    assert rec_v3.progress_version == 3

    upd_default = InvocationUpdate.from_result(inv.result, updated_at=200)
    assert upd_default.progress_version is UNSPECIFIED

    upd_v4 = InvocationUpdate.from_result(
        inv.result,
        updated_at=200,
        progress_version=4,
    )
    assert upd_v4.progress_version == 4

    cp_default = CheckpointRecord.from_checkpoint("cp-0", inv.checkpoint())
    assert cp_default.progress_version == 0
    assert cp_default.to_summary().progress_version == 0

    cp_v5 = CheckpointRecord.from_checkpoint(
        "cp-5",
        inv.checkpoint(),
        progress_version=5,
    )
    assert cp_v5.progress_version == 5
    assert cp_v5.to_summary().progress_version == 5

    for bad_pv in (-1, True, "0", 1.5):
        with pytest.raises(ValueError, match="progress_version"):
            InvocationRecord.from_result(
                inv.result,
                workflow_id="pv-wf",
                workflow_version="0.1.0",
                created_at=100,
                progress_version=bad_pv,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="progress_version"):
            InvocationUpdate.from_result(
                inv.result,
                updated_at=200,
                progress_version=bad_pv,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="progress_version"):
            CheckpointRecord.from_checkpoint(
                "cp-bad",
                inv.checkpoint(),
                progress_version=bad_pv,  # type: ignore[arg-type]
            )
