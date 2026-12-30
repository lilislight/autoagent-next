"""Phase 3.1 tests for Records, StorageOptions, and unified Codec."""

from __future__ import annotations

import copy
import json
import math
import sys
import types
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict, Field, field_validator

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

    # Validator transforming a shared field cannot reliably preserve shared reference ->
    # MUST raise CodecError instead of silently bypassing validation or breaking identity.
    t_shared = [1, 2]
    t_model = _TransformingSharedModel.model_construct(a=t_shared, b=t_shared)
    t_wire = _json_roundtrip(codec.encode(t_model, strict=True))
    with pytest.raises(CodecError, match="Validation transformed shared object"):
        codec.decode(t_wire)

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
