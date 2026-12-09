"""Unit tests for FunctionTool, @tool decorator, parameter binding, outputs, and errors."""

from __future__ import annotations

import asyncio
import functools
import json
import threading
from typing import TYPE_CHECKING, Annotated, Any

import pytest
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    StrictInt,
    field_serializer,
)

from autoagent.agent.models import (
    AudioContent,
    DataSource,
    FileContent,
    ImageContent,
    LLMToolCall,
    TextContent,
    URLSource,
    VideoContent,
)
from autoagent.agent.tools import (
    FunctionTool,
    ToolPolicy,
    as_tool,
    prepare_tool_call,
    tool,
)

if TYPE_CHECKING:
    from collections.abc import Callable as TypeCheckingOnlyReturn


class _Address(BaseModel):
    city: str
    zip_code: Annotated[str, Field(alias="zipCode")] = "00000"


class _SecretPayload(BaseModel):
    token: str

    @field_serializer("token")
    def _mask_token(self, value: str) -> str:
        return "***"


async def test_plain_function_decorator_bound_method_and_callable_object() -> None:
    def plain_add(a: int, b: int = 2) -> int:
        """Add two numbers."""
        return a + b

    @tool(name="custom_mul", description="Multiply two numbers.", strict=True)
    async def mul(x: int, y: int = 3) -> int:
        await asyncio.sleep(0)
        return x * y

    class Counter:
        def __init__(self, base: int) -> None:
            self.base = base

        @tool(description="Add delta to base.")
        def bump(self, delta: int) -> int:
            return self.base + delta

    class CallableAdder:
        def __init__(self, offset: int) -> None:
            self.offset = offset

        def __call__(self, value: int) -> int:
            return value + self.offset

    # Original functions stay directly callable without interference.
    assert plain_add(3, 4) == 7
    assert await mul(4, 5) == 20
    counter = Counter(10)
    assert counter.bump(5) == 15

    t_add = as_tool(plain_add)
    t_mul = as_tool(mul)
    t_bump = as_tool(counter.bump)
    t_obj = FunctionTool(CallableAdder(100), name="offset_add")
    t_partial = FunctionTool(functools.partial(plain_add, b=10), name="add_ten")

    assert t_add.definition.name == "plain_add"
    assert t_add.definition.description == "Add two numbers."
    assert t_mul.definition.name == "custom_mul"
    assert t_mul.definition.description == "Multiply two numbers."
    assert t_mul.definition.strict is True
    assert t_bump.definition.description == "Add delta to base."

    # String "10" coerces to int even when strict=True is set for Provider schema.
    r_add = await t_add.ainvoke(
        LLMToolCall(call_id="1", name="plain_add", arguments='{"a": "10"}')
    )
    r_mul = await t_mul.ainvoke(
        LLMToolCall(call_id="2", name="custom_mul", arguments='{"x": "4"}')
    )
    r_bump = await t_bump.ainvoke(
        LLMToolCall(call_id="3", name="bump", arguments='{"delta": 7}')
    )
    r_obj = await t_obj.ainvoke(
        LLMToolCall(call_id="4", name="offset_add", arguments='{"value": 5}')
    )
    r_partial = await t_partial.ainvoke(
        LLMToolCall(call_id="5", name="add_ten", arguments='{"a": 5}')
    )

    assert r_add.content == (TextContent(text="12"),)
    assert r_mul.content == (TextContent(text="12"),)
    assert r_bump.content == (TextContent(text="17"),)
    assert r_obj.content == (TextContent(text="105"),)
    assert r_partial.content == (TextContent(text="15"),)


async def test_parameter_annotations_aliases_validators_and_kwargs() -> None:
    def unannotated(x, items: list, mapping: dict, strict_num: StrictInt = 1):
        return {"x": x, "items": items, "mapping": mapping, "strict_num": strict_num}

    t_unannotated = FunctionTool(unannotated)
    res_ok = await t_unannotated.ainvoke(
        LLMToolCall(
            call_id="c1",
            name="unannotated",
            arguments='{"x": {"k": 1}, "items": [1, "a"], "mapping": {"a": 2}, "strict_num": 5}',
        )
    )
    assert not res_ok.is_error
    assert json.loads(res_ok.content[0].text) == {
        "x": {"k": 1},
        "items": [1, "a"],
        "mapping": {"a": 2},
        "strict_num": 5,
    }

    # StrictInt rejects string coercion when user explicitly opts in.
    res_strict_fail = await t_unannotated.ainvoke(
        LLMToolCall(
            call_id="c2",
            name="unannotated",
            arguments='{"x": 1, "items": [], "mapping": {}, "strict_num": "5"}',
        )
    )
    assert res_strict_fail.is_error

    # Underscore-prefixed, BaseModel-reserved names, nested Pydantic + alias + validator + serializer.
    seen_kwargs: dict[str, Any] = {}

    def rich_fn(
        addr: _Address,
        payload: _SecretPayload,
        count: Annotated[
            int, BeforeValidator(lambda v: int(v)), AfterValidator(lambda v: v * 2)
        ],
        _mode: str = "fast",
        model_dump: str = "safe",
        tag: Annotated[str, Field(alias="tagName")] = "v1",
    ) -> dict[str, Any]:
        seen_kwargs.update(
            addr=addr,
            payload=payload,
            count=count,
            _mode=_mode,
            model_dump=model_dump,
            tag=tag,
        )
        return {"city": addr.city, "zip": addr.zip_code, "count": count, "mode": _mode}

    t_rich = FunctionTool(rich_fn)
    props = t_rich.definition.parameters["properties"]
    assert "_mode" in props and "model_dump" in props and "tagName" in props

    call = LLMToolCall(
        call_id="c3",
        name="rich_fn",
        arguments=json.dumps(
            {
                "addr": {"city": "Paris", "zipCode": "75001"},
                "payload": {"token": "real-secret"},
                "count": "3",
                "tagName": "release",
            }
        ),
    )
    prepared = prepare_tool_call(t_rich, call)
    assert prepared.is_valid and prepared.arguments is not None
    # R6: JSON facts reflect real effective parameter values (not display serializer output).
    assert prepared.arguments == {
        "addr": {"city": "Paris", "zipCode": "75001"},
        "payload": {"token": "real-secret"},
        "count": 6,
        "_mode": "fast",
        "model_dump": "safe",
        "tagName": "release",
    }
    # Normal Pydantic serialization of _SecretPayload still works unchanged.
    assert _SecretPayload(token="real-secret").model_dump() == {"token": "***"}
    result = await t_rich.ainvoke_prepared(prepared)
    assert not result.is_error
    # Handler received real Python objects and parameter names.
    assert isinstance(seen_kwargs["addr"], _Address)
    assert seen_kwargs["addr"].zip_code == "75001"
    assert seen_kwargs["payload"].token == "real-secret"
    assert seen_kwargs["count"] == 6
    assert seen_kwargs["tag"] == "release"
    assert seen_kwargs["_mode"] == "fast"
    assert seen_kwargs["model_dump"] == "safe"

    # Function accepting **kwargs forwards extra keys and includes them in facts.
    def flexible(name: str, **extra: Any) -> dict[str, Any]:
        return {"name": name, "extra": extra}

    t_flex = FunctionTool(flexible)
    flex_call = LLMToolCall(
        call_id="c4", name="flexible", arguments='{"name": "a", "region": "us"}'
    )
    flex_prep = prepare_tool_call(t_flex, flex_call)
    assert flex_prep.arguments == {"name": "a", "region": "us"}
    flex_res = await t_flex.ainvoke_prepared(flex_prep)
    assert json.loads(flex_res.content[0].text) == {
        "name": "a",
        "extra": {"region": "us"},
    }


async def test_return_annotation_ignored_and_method_forward_ref_supported() -> None:
    # Unresolvable TYPE_CHECKING return annotation must NOT block tool creation.
    def returns_type_checking_only(x: int) -> TypeCheckingOnlyReturn:  # type: ignore[empty-body]
        return x  # type: ignore[return-value]

    t = FunctionTool(returns_type_checking_only)
    res = await t.ainvoke(
        LLMToolCall(
            call_id="c1", name="returns_type_checking_only", arguments='{"x": 9}'
        )
    )
    assert not res.is_error and res.content == (TextContent(text="9"),)

    # @tool on a method with a forward reference to its own class works cleanly.
    class Service:
        @tool(name="svc_echo")
        def echo(self: Service, text: str) -> str:
            return text

    svc_tool = as_tool(Service().echo)
    r2 = await svc_tool.ainvoke(
        LLMToolCall(call_id="c2", name="svc_echo", arguments='{"text": "hi"}')
    )
    assert not r2.is_error and r2.content == (TextContent(text="hi"),)


def test_unsupported_signatures_and_invalid_decorator_config_fail_fast() -> None:
    def pos_only(x: int, /) -> int:
        return x

    def var_args(*args: int) -> int:
        return sum(args)

    def gen_fn(x: int):
        yield x

    async def agen_fn(x: int):
        yield x

    def bad_param_hint(x: NonExistentType) -> int:  # type: ignore[name-defined]  # noqa: F821
        return 1

    for bad in (pos_only, var_args, gen_fn, agen_fn, bad_param_hint):
        with pytest.raises(TypeError):
            FunctionTool(bad)

    with pytest.raises(ValueError):
        tool(name="   ")(lambda x: x)
    with pytest.raises(TypeError):
        tool(policy="not-callable")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        FunctionTool("not-callable")  # type: ignore[arg-type]


async def test_sync_same_thread_async_await_and_cancellation_propagates() -> None:
    caller_tid = threading.get_ident()

    def sync_tid() -> int:
        return threading.get_ident()

    def sync_returning_coro(v: int):
        async def inner() -> int:
            await asyncio.sleep(0)
            return v + 1

        return inner()

    async def cancellable() -> str:
        await asyncio.sleep(10)
        return "done"

    r_sync = await FunctionTool(sync_tid).ainvoke(
        LLMToolCall(call_id="1", name="sync_tid", arguments="{}")
    )
    assert r_sync.content == (TextContent(text=str(caller_tid)),)

    r_coro = await FunctionTool(sync_returning_coro).ainvoke(
        LLMToolCall(call_id="2", name="sync_returning_coro", arguments='{"v": 4}')
    )
    assert r_coro.content == (TextContent(text="5"),)

    t_cancel = FunctionTool(cancellable)
    task = asyncio.create_task(
        t_cancel.ainvoke(LLMToolCall(call_id="3", name="cancellable", arguments="{}"))
    )
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    def exit_handler() -> str:
        raise SystemExit(1)

    with pytest.raises(SystemExit):
        await FunctionTool(exit_handler).ainvoke(
            LLMToolCall(call_id="4", name="exit_handler", arguments="{}")
        )


async def test_return_value_conversions_and_error_normalization() -> None:
    img = ImageContent(source=DataSource(data="QUJD", mime_type="image/png"))
    aud = AudioContent(source=DataSource(data="V0FW", mime_type="audio/wav"))
    vid = VideoContent(source=URLSource(url="https://example.com/v.mp4"))
    fil = FileContent(
        source=URLSource(url="https://example.com/f.pdf"), filename="f.pdf"
    )

    cases: list[tuple[Any, tuple[Any, ...]]] = [
        ("hello", (TextContent(text="hello"),)),
        ("Error: fake message", (TextContent(text="Error: fake message"),)),
        ({"k": 1}, (TextContent(text='{"k": 1}'),)),
        ([1, 2], (TextContent(text="[1, 2]"),)),
        ([], (TextContent(text="[]"),)),
        ((), (TextContent(text="[]"),)),
        (None, (TextContent(text="null"),)),
        (True, (TextContent(text="true"),)),
        (42, (TextContent(text="42"),)),
        (
            _Address(city="NYC"),
            (TextContent(text='{"city": "NYC", "zipCode": "00000"}'),),
        ),
        (img, (img,)),
        (
            [TextContent(text="a"), img, aud, vid, fil],
            (TextContent(text="a"), img, aud, vid, fil),
        ),
        # Mixed plain + LLMContent preserves media without dropping it.
        (
            ["caption", {"n": 2}, img],
            (TextContent(text="caption"), TextContent(text='{"n": 2}'), img),
        ),
    ]

    for index, (ret_val, expected_content) in enumerate(cases):

        def _make_handler(v: Any):
            def _fn():
                return v

            return _fn

        t = FunctionTool(_make_handler(ret_val), name=f"ret_{index}")
        res = await t.ainvoke(
            LLMToolCall(call_id=f"c-{index}", name=f"ret_{index}", arguments="{}")
        )
        assert res.call_id == f"c-{index}"
        assert res.name == f"ret_{index}"
        assert res.is_error is False
        assert res.content == expected_content

    # Unconvertible return values and non-finite floats -> execution error.
    for bad_ret in (object(), float("nan"), float("inf"), [object(), img]):
        t_bad = FunctionTool(_make_handler(bad_ret), name="bad_ret")
        res = await t_bad.ainvoke(
            LLMToolCall(call_id="bad", name="bad_ret", arguments="{}")
        )
        assert res.is_error is True
        assert res.content and isinstance(res.content[0], TextContent)
        assert "Tool execution failed" in res.content[0].text

    # Handler exception -> readable error without traceback.
    def boom() -> str:
        raise ValueError("disk full")

    res_boom = await FunctionTool(boom).ainvoke(
        LLMToolCall(call_id="boom", name="boom", arguments="{}")
    )
    assert res_boom.is_error is True
    assert "ValueError" in res_boom.content[0].text
    assert "disk full" in res_boom.content[0].text
    assert "Traceback" not in res_boom.content[0].text


async def test_argument_errors_stop_before_handler_and_avoid_leaking_raw_input() -> (
    None
):
    called = False

    def login(secret_code: int) -> str:
        nonlocal called
        called = True
        return str(secret_code)

    t = FunctionTool(login)
    bad_payloads = [
        "{not json",
        "[1, 2, 3]",
        '"plain string"',
        '{"secret_code": 1, "secret_code": 2}',
        '{"secret_code": NaN}',
        "{}",
        '{"secret_code": "TOP_SECRET_VALUE_999"}',
        '{"secret_code": 1, "extra": "nope"}',
    ]
    for idx, raw_args in enumerate(bad_payloads):
        res = await t.ainvoke(
            LLMToolCall(call_id=f"e-{idx}", name="login", arguments=raw_args)
        )
        assert res.is_error is True
        assert res.call_id == f"e-{idx}"
        assert res.name == "login"
        assert "Invalid tool arguments" in res.content[0].text
        assert "TOP_SECRET_VALUE_999" not in res.content[0].text
    assert not called


def test_definition_returns_detached_copy() -> None:
    def greet(name: str) -> str:
        return name

    t = FunctionTool(greet, policy=ToolPolicy())
    defn = t.definition
    defn.parameters["properties"]["injected"] = {"type": "string"}
    assert "injected" not in t.definition.parameters["properties"]


async def test_r9_internal_name_collision_annotated_alias_and_typed_kwargs() -> None:
    # 1. Internal generated field name must never collide with user parameter `autoagent_arg_0`.
    def with_colliding_names(
        _value: int, autoagent_arg_0: str, model_dump: int = 1
    ) -> dict[str, Any]:
        return {
            "_value": _value,
            "autoagent_arg_0": autoagent_arg_0,
            "model_dump": model_dump,
        }

    t_col = FunctionTool(with_colliding_names)
    props = t_col.definition.parameters["properties"]
    assert set(props) == {"_value", "autoagent_arg_0", "model_dump"}
    prep_col = prepare_tool_call(
        t_col,
        LLMToolCall(
            call_id="c1",
            name="with_colliding_names",
            arguments='{"_value": "7", "autoagent_arg_0": "hello", "model_dump": "3"}',
        ),
    )
    assert prep_col.arguments == {
        "_value": 7,
        "autoagent_arg_0": "hello",
        "model_dump": 3,
    }
    res_col = await t_col.ainvoke_prepared(prep_col)
    assert json.loads(res_col.content[0].text) == {
        "_value": 7,
        "autoagent_arg_0": "hello",
        "model_dump": 3,
    }

    # 2. R3/R9: Annotated alias on underscore & BaseModel-reserved params is preserved.
    def with_annotated_aliases(
        _value: Annotated[int, Field(alias="custom")] = 5,
        model_dump: Annotated[str, Field(alias="dumpMode")] = "a",
        _ser_only: Annotated[int, Field(serialization_alias="outOnly")] = 2,
    ) -> dict[str, Any]:
        return {
            "_value": _value,
            "model_dump": model_dump,
            "_ser_only": _ser_only,
        }

    t_alias = FunctionTool(with_annotated_aliases)
    alias_props = t_alias.definition.parameters["properties"]
    assert set(alias_props) == {"custom", "dumpMode", "_ser_only"}
    prep_alias = prepare_tool_call(
        t_alias,
        LLMToolCall(
            call_id="c2",
            name="with_annotated_aliases",
            arguments='{"custom": "9", "dumpMode": "full", "_ser_only": "4"}',
        ),
    )
    assert prep_alias.arguments == {"custom": 9, "dumpMode": "full", "_ser_only": 4}
    res_alias = await t_alias.ainvoke_prepared(prep_alias)
    assert json.loads(res_alias.content[0].text) == {
        "_value": 9,
        "model_dump": "full",
        "_ser_only": 4,
    }

    # 3. R9: Typed **kwargs validates values, coerces types, and emits matching JSON Schema.
    def with_typed_kwargs(
        base: int, **weights: Annotated[int, Field(ge=0)]
    ) -> dict[str, Any]:
        return {"base": base, "weights": weights}

    t_kw = FunctionTool(with_typed_kwargs)
    assert t_kw.definition.parameters["additionalProperties"] == {
        "minimum": 0,
        "type": "integer",
    }

    prep_kw_ok = prepare_tool_call(
        t_kw,
        LLMToolCall(
            call_id="c3",
            name="with_typed_kwargs",
            arguments='{"base": "1", "alpha": "5", "beta": 2}',
        ),
    )
    assert prep_kw_ok.is_valid
    assert prep_kw_ok.arguments == {"base": 1, "alpha": 5, "beta": 2}
    res_kw_ok = await t_kw.ainvoke_prepared(prep_kw_ok)
    assert json.loads(res_kw_ok.content[0].text) == {
        "base": 1,
        "weights": {"alpha": 5, "beta": 2},
    }

    for bad_args in (
        '{"base": 1, "alpha": "not-an-int"}',
        '{"base": 1, "alpha": -3}',
    ):
        prep_kw_bad = prepare_tool_call(
            t_kw,
            LLMToolCall(call_id="c4", name="with_typed_kwargs", arguments=bad_args),
        )
        assert not prep_kw_bad.is_valid
        assert prep_kw_bad.error is not None and prep_kw_bad.error.is_error

    # Nested Pydantic model in **kwargs emits $defs and validates/projects properly.
    def with_model_kwargs(**places: _Address) -> dict[str, str]:
        return {k: v.city for k, v in places.items()}

    t_mkw = FunctionTool(with_model_kwargs)
    assert "_Address" in t_mkw.definition.parameters.get("$defs", {})
    prep_mkw = prepare_tool_call(
        t_mkw,
        LLMToolCall(
            call_id="c5",
            name="with_model_kwargs",
            arguments='{"home": {"city": "Berlin", "zipCode": "10115"}}',
        ),
    )
    assert prep_mkw.arguments == {"home": {"city": "Berlin", "zipCode": "10115"}}
    res_mkw = await t_mkw.ainvoke_prepared(prep_mkw)
    assert json.loads(res_mkw.content[0].text) == {"home": "Berlin"}
