"""Compiler diagnostics for authored contracts and callable shapes."""

from collections.abc import AsyncIterator, Iterator
from itertools import pairwise
from typing import Annotated, Any, NotRequired

import pytest
from pydantic import BaseModel, ConfigDict, Field
from pydantic import JsonValue as PydanticJsonValue
from typing_extensions import TypedDict

from autoagent.core import (
    ConditionContext,
    ContextPatch,
    Edge,
    InputMappingContext,
    Invocation,
    JsonValue,
    Map,
    Node,
    Operator,
    OperatorContract,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    Stream,
    StreamContext,
    Suspension,
    ValueContract,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)


def single(operator: Operator, **options: Any) -> Workflow:
    return Workflow("single", (Node("work", operator, **options),), ())


def identity(value: int) -> int:
    return value


def route(ctx: ConditionContext) -> bool:
    return True


def choose_input(ctx: InputMappingContext) -> int:
    return next(iter(ctx.incoming.values()))


def graph(
    names: str,
    links: tuple[tuple[str, str], ...],
    *,
    workflow_id: str = "graph",
    mapped: tuple[str, ...] = (),
    conditional: bool = False,
) -> Workflow:
    operator = Operator("identity", identity)
    return Workflow(
        workflow_id,
        tuple(
            Node(name, operator, input_mapping=choose_input if name in mapped else None)
            for name in names.split(",")
        ),
        tuple(
            Edge(str(index), source, target, route if conditional else None)
            for index, (source, target) in enumerate(links)
        ),
    )


@pytest.mark.parametrize(
    ("workflow", "code"),
    [
        (Workflow("empty", (), ()), "WORKFLOW_WITHOUT_ENTRY"),
        (graph("a,a", ()), "NODE_ID_DUPLICATE"),
        (graph("a,b", (("a", "b"), ("a", "b"))), "EDGE_DUPLICATE_ENDPOINTS"),
        (graph("a,b", (("missing", "b"),)), "EDGE_ENDPOINT_UNKNOWN"),
        (graph("a,b", (("a", "missing"),)), "EDGE_ENDPOINT_UNKNOWN"),
        (
            graph("a,b,end", (("a", "b"), ("b", "a"), ("b", "end"))),
            "WORKFLOW_WITHOUT_ENTRY",
        ),
        (graph("s,h", (("s", "h"), ("h", "h"))), "WORKFLOW_WITHOUT_EXIT"),
        (
            graph("s,end,a,b", (("s", "end"), ("a", "b"), ("b", "a"))),
            "WORKFLOW_UNREACHABLE_NODE",
        ),
        (graph("a,b,join", (("a", "join"), ("b", "join"))), "INPUT_MAPPING_REQUIRED"),
    ],
)
def test_invalid_graph_structure(workflow: Workflow, code: str) -> None:
    with pytest.raises(WorkflowCompileError) as caught:
        WorkflowCompiler().compile(workflow)
    assert caught.value.code == code


@pytest.mark.parametrize("label", ["Workflow", "Node", "Edge"])
def test_blank_graph_ids_are_rejected(label: str) -> None:
    op = Operator("identity", identity)
    workflow = Workflow(
        " " if label == "Workflow" else "graph",
        (Node(" " if label == "Node" else "s", op), Node("end", op)),
        (Edge(" " if label == "Edge" else "next", "s", "end"),),
    )
    with pytest.raises(WorkflowCompileError, match=rf"{label} ID must be"):
        WorkflowCompiler().compile(workflow)


def test_duplicate_edge_ids_are_rejected_even_with_different_endpoints() -> None:
    op = Operator("identity", identity)
    workflow = Workflow(
        "duplicate",
        (Node("s", op), Node("middle", op), Node("end", op)),
        (Edge("next", "s", "middle"), Edge("next", "middle", "end")),
    )
    with pytest.raises(WorkflowCompileError) as caught:
        WorkflowCompiler().compile(workflow)
    assert caught.value.code == "EDGE_ID_DUPLICATE"


def test_missing_annotations_require_explicit_contracts() -> None:
    def unspecified(value):
        return value

    def unspecified_return(value: int):
        return value

    compiler = WorkflowCompiler()
    with pytest.raises(WorkflowCompileError, match="input requires"):
        compiler.compile(single(Operator("untyped", unspecified)))
    with pytest.raises(WorkflowCompileError, match="output requires"):
        compiler.compile(single(Operator("untyped", unspecified_return)))
    contract = OperatorContract(ValueContract(int), ValueContract(int))
    compiler.compile(single(Operator("explicit", unspecified, contract)))

    with pytest.raises(WorkflowCompileError, match="disagrees"):
        compiler.compile(
            single(
                Operator(
                    "wrong",
                    identity,
                    OperatorContract(ValueContract(float), ValueContract(int)),
                )
            )
        )


def test_generator_mode_mismatch_fails_before_invocation() -> None:
    def wrong(value: int) -> AsyncIterator[int]:
        yield value

    with pytest.raises(WorkflowCompileError, match="synchronous|sync stream"):
        WorkflowCompiler().compile(single(Operator("wrong", wrong)))


async def async_hook(ctx: Any) -> None:
    pass


def generator_hook(ctx: Any) -> Iterator[None]:
    yield None


@pytest.mark.parametrize("hook", [async_hook, generator_hook])
@pytest.mark.parametrize(
    "role", ["input_mapping", "output_binding", "condition", "aggregate"]
)
def test_hooks_must_be_synchronous_non_generators(hook: Any, role: str) -> None:
    op = Operator("identity", identity)
    if role == "condition":
        workflow = Workflow(
            "hook", (Node("s", op), Node("end", op)), (Edge("edge", "s", "end", hook),)
        )
    elif role == "aggregate":
        workflow = single(op, map=Map(1, aggregate=hook))
    else:
        workflow = single(op, **{role: hook})
    with pytest.raises(
        WorkflowCompileError, match="synchronous, non-generator"
    ) as caught:
        WorkflowCompiler().compile(workflow)
    assert caught.value.code == "HOOK_INVALID"


async def test_binding_return_annotation_accepts_context_patch_or_none_only() -> None:
    from typing import Optional

    class CustomPatch(ContextPatch):
        pass

    def returns_int(ctx: OutputBindingContext) -> int:
        return 1

    def returns_dict(ctx: OutputBindingContext) -> dict[str, Any]:
        return {}

    def returns_patch_or_int(ctx: OutputBindingContext) -> ContextPatch | int:
        return 1

    def returns_str_or_none(ctx: OutputBindingContext) -> str | None:
        return None

    def returns_patch(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch()

    def returns_optional(ctx: OutputBindingContext) -> ContextPatch | None:
        return None

    def returns_any(ctx: OutputBindingContext) -> Any:
        return None

    def returns_any_or_none(ctx: OutputBindingContext) -> Any | None:
        return None

    def returns_optional_any(ctx: OutputBindingContext) -> Optional[Any]:  # noqa: UP045
        return None

    def returns_subclass(ctx: OutputBindingContext) -> CustomPatch:
        return CustomPatch(set={"sub": ctx.output})

    def returns_optional_subclass(
        ctx: OutputBindingContext,
    ) -> Optional[CustomPatch]:  # noqa: UP045
        return CustomPatch(set={"sub": ctx.output})

    def returns_annotated_subclass(
        ctx: OutputBindingContext,
    ) -> Annotated[CustomPatch | None, "meta"]:
        return CustomPatch(set={"sub": ctx.output})

    def returns_annotated_any_or_none(
        ctx: OutputBindingContext,
    ) -> Annotated[Any, "meta"] | None:
        return None

    def returns_none(ctx: OutputBindingContext) -> None:
        return None

    def unannotated(ctx: OutputBindingContext):
        return None

    for invalid in (
        returns_int,
        returns_dict,
        returns_patch_or_int,
        returns_str_or_none,
    ):
        with pytest.raises(
            WorkflowCompileError,
            match="OutputBinding must return ContextPatch or None",
        ):
            WorkflowCompiler().compile(
                single(Operator("identity", identity), output_binding=invalid)
            )
    for valid in (
        returns_patch,
        returns_optional,
        returns_any,
        returns_any_or_none,
        returns_optional_any,
        returns_subclass,
        returns_optional_subclass,
        returns_annotated_subclass,
        returns_annotated_any_or_none,
        returns_none,
        unannotated,
    ):
        WorkflowCompiler().compile(
            single(Operator("identity", identity), output_binding=valid)
        )

    # Confirm a ContextPatch subclass executes end-to-end as well.
    def read_sub(ctx: InputMappingContext) -> int:
        return ctx.context["sub"]

    wf = Workflow(
        "subclass-patch",
        (
            Node("a", Operator("identity", identity), output_binding=returns_subclass),
            Node("b", Operator("identity", identity), input_mapping=read_sub),
        ),
        (Edge("ab", "a", "b"),),
    )
    res = await Invocation(wf, input=42).run()
    assert res.state.status == "completed" and res.outputs == {"b": 42}


def test_condition_must_return_bool() -> None:
    def condition(ctx: ConditionContext) -> str:
        return "true"

    op = Operator("identity", identity)
    workflow = Workflow(
        "condition",
        (Node("s", op), Node("end", op)),
        (Edge("edge", "s", "end", condition),),
    )
    with pytest.raises(
        WorkflowCompileError, match=r"Edge 'edge' Condition must return bool"
    ) as caught:
        WorkflowCompiler().compile(workflow)
    assert caught.value.code == "HOOK_INVALID"


@pytest.mark.parametrize("method", ["initial", "add", "finish"])
def test_reducer_requires_all_callbacks(method: str) -> None:
    def generate(value: int) -> Iterator[int]:
        yield value

    class Reducer:
        def initial(self, ctx: StreamContext) -> int:
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            return state + chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    delattr(Reducer, method)
    with pytest.raises(WorkflowCompileError, match=rf"StreamReducer\.{method}"):
        WorkflowCompiler().compile(
            single(Operator("source", generate), stream=Stream(Reducer()))
        )


def test_aggregation_requires_a_return_annotation() -> None:
    with pytest.raises(
        WorkflowCompileError, match="Aggregation requires a return annotation"
    ):
        WorkflowCompiler().compile(
            single(Operator("identity", identity), map=Map(1, aggregate=lambda ctx: 0))
        )


class NumberFields(TypedDict):
    number: int
    other: NotRequired[int]


class MixedFields(TypedDict):
    text: str


class OpenNumberFields(TypedDict):
    __pydantic_config__ = ConfigDict(extra="allow")
    number: int


class NumberModel(BaseModel):
    number: int


class ModelFields(TypedDict):
    model: NumberModel


def direct_connection(source: Any, target: Any) -> Workflow:
    def transfer(value: Any) -> Any:
        return value

    def operator(name: str, annotation: Any) -> Operator:
        contract = ValueContract(annotation)
        return Operator(name, transfer, OperatorContract(contract, contract))

    return Workflow(
        "compatible",
        (
            Node("s", operator("produce", source)),
            Node("end", operator("consume", target)),
        ),
        (Edge("direct", "s", "end"),),
    )


@pytest.mark.parametrize(
    ("source", "target", "value"),
    [
        (int, JsonValue, 4),
        (int, PydanticJsonValue, 4),
        (list[int], list, [4]),
        (dict[str, int], dict, {"number": 4}),
        (NumberFields, dict[str, int], {"number": 4, "other": 5}),
        (OpenNumberFields, dict, {"number": 4, "extra": "text"}),
        (dict[str, list[NumberFields]], JsonValue, {"nested": [{"number": 4}]}),
    ],
)
async def test_direct_edge_accepts_compatible_contracts(
    source: Any, target: Any, value: Any
) -> None:
    ir = WorkflowCompiler().compile(direct_connection(source, target))
    result = await Invocation(ir, input=value).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["end"] == value


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (float, int),
        (bool, int),
        (list[int], list[str]),
        (dict[str, int], dict[str, str]),
        (MixedFields, dict[str, int]),
        (OpenNumberFields, dict[str, int]),
        (NumberModel, JsonValue),
        (NumberModel, Any),
        (ModelFields, dict[str, Any]),
        (list[NumberModel], list),
        (dict[str, NumberModel], dict),
        (dict[str, int], NumberFields),
    ],
)
def test_direct_edge_rejects_incompatible_contracts(source: Any, target: Any) -> None:
    with pytest.raises(
        WorkflowCompileError, match="Edge 'direct'.*incompatible"
    ) as caught:
        WorkflowCompiler().compile(direct_connection(source, target))
    assert caught.value.code == "EDGE_CONTRACT_INVALID"


@pytest.mark.parametrize(
    ("nodes", "links", "code"),
    [
        (
            "s,h,body,end",
            (("s", "h"), ("s", "body"), ("h", "body"), ("body", "h"), ("body", "end")),
            "LOOP_NON_HEADER_ENTRY",
        ),
        (
            "s,t,h,body,end",
            (("s", "h"), ("t", "body"), ("h", "body"), ("body", "h"), ("body", "end")),
            "LOOP_NON_HEADER_ENTRY",
        ),
        (
            "s,h,a,b,end",
            (
                ("s", "h"),
                ("h", "a"),
                ("h", "b"),
                ("a", "b"),
                ("b", "a"),
                ("b", "h"),
                ("b", "end"),
            ),
            "LOOP_IRREDUCIBLE",
        ),
        (
            "s,h,a,b,end",
            (
                ("s", "h"),
                ("h", "a"),
                ("a", "b"),
                ("b", "a"),
                ("a", "h"),
                ("b", "h"),
                ("b", "end"),
            ),
            "LOOP_MULTIPLE_BACK_EDGES",
        ),
        (
            "s,h,child,outer,latch,end",
            (
                ("s", "h"),
                ("h", "child"),
                ("h", "outer"),
                ("child", "h"),
                ("child", "outer"),
                ("outer", "latch"),
                ("latch", "h"),
                ("latch", "end"),
            ),
            "LOOP_REGION_OVERLAP",
        ),
        (
            "s,h,left,right,cross,end",
            (
                ("s", "h"),
                ("h", "left"),
                ("h", "right"),
                ("left", "h"),
                ("left", "cross"),
                ("cross", "right"),
                ("right", "h"),
                ("right", "end"),
            ),
            "LOOP_REGION_OVERLAP",
        ),
        (
            "s,h,body,end",
            (("s", "h"), ("s", "end"), ("h", "body"), ("body", "h")),
            "LOOP_WITHOUT_EXIT",
        ),
    ],
    ids=[
        "header-bypass",
        "multiple-entries-with-bypass",
        "nested-irreducible",
        "multiple-backs",
        "nested-shared-header-bypass",
        "sibling-cross-edge",
        "no-loop-exit",
    ],
)
def test_illegal_loop_topologies(
    nodes: str, links: tuple[tuple[str, str], ...], code: str
) -> None:
    workflow = graph(nodes, links, mapped=("a", "b"), conditional=True)
    with pytest.raises(WorkflowCompileError) as caught:
        WorkflowCompiler().compile(workflow)
    assert caught.value.code == code


def test_unconditional_continue_and_exit_conflict() -> None:
    workflow = graph("s,h,end", (("s", "h"), ("h", "h"), ("h", "end")))
    with pytest.raises(WorkflowCompileError, match="both continue and exit") as caught:
        WorkflowCompiler().compile(workflow)
    assert caught.value.code == "LOOP_STATIC_CONTROL_CONFLICT"


def test_unconditional_exits_cannot_close_different_scope_sets() -> None:
    op = Operator("identity", identity)
    workflow = Workflow(
        "cross-scope",
        tuple(
            Node(name, op) for name in ("s", "outer", "inner", "work", "latch", "end")
        ),
        (
            Edge("enter", "s", "outer"),
            Edge("begin-inner", "outer", "inner"),
            Edge("work", "inner", "work"),
            Edge("inner-back", "work", "inner", route),
            Edge("inner-exit", "work", "latch"),
            Edge("outer-exit", "work", "end"),
            Edge("outer-back", "latch", "outer", route),
        ),
    )
    with pytest.raises(
        WorkflowCompileError, match="different Loop scope sets"
    ) as caught:
        WorkflowCompiler().compile(workflow)
    assert caught.value.code == "LOOP_STATIC_CONTROL_CONFLICT"


@pytest.mark.parametrize("looped", [False, True], ids=["chain", "loop"])
def test_deep_workflow_compiles_iteratively(looped: bool) -> None:
    op = Operator("identity", identity)
    ids = tuple(str(i) for i in range(1602))
    edges = [Edge(f"next-{source}", source, target) for source, target in pairwise(ids)]
    if looped:
        edges.append(Edge("back", ids[-2], ids[1], route))
    ir = WorkflowCompiler().compile(
        Workflow("deep", tuple(Node(name, op) for name in ids), edges)
    )
    assert ir.entry_node_ids == (ids[0],)
    assert ir.exit_node_ids == (ids[-1],)
    if looped:
        assert ir.loop_regions[0].node_ids == set(ids[1:-1])


async def test_explicit_contract_defers_invalid_suspension_target_to_runtime() -> None:
    calls = []

    def entry(value: int) -> Suspension:
        calls.append(value)
        return RuntimeAPI.current().suspend(request=value, output=value)

    compiled = WorkflowCompiler().compile(
        single(
            Operator(
                "wait", entry, OperatorContract(ValueContract(int), ValueContract(int))
            ),
            retry=RetryPolicy(3),
        )
    )
    result = await Invocation(compiled, input=4).run()
    assert result.state.status == "failed" and result.state.suspensions == {}
    assert [error.phase for error in result.errors] == ["suspension_contract"]
    assert calls == [4]


def test_shared_annotated_alias_or_explicit_contract_resolves_terminal_annotations() -> (
    None
):
    positive = Annotated[int, Field(gt=0)]

    def entry(value: int) -> positive | Suspension:
        return value

    def shared(value: int, response: int) -> positive:
        return value + response

    def separate(value: int, response: int) -> Annotated[int, Field(gt=0)]:
        return value + response

    compiler = WorkflowCompiler()
    declarations = {"finish": separate}
    with pytest.raises(WorkflowCompileError, match="Reuse a shared type alias"):
        compiler.compile(
            single(Operator("separate", entry, continuations=declarations))
        )
    inferred = compiler.compile(
        single(Operator("shared", entry, continuations={"finish": shared}))
    )
    explicit = compiler.compile(
        single(
            Operator(
                "explicit",
                entry,
                OperatorContract(ValueContract(int), ValueContract(positive)),
                declarations,
            )
        )
    )
    for ir in (inferred, explicit):
        assert ir.node("work").output_contract.validate(1) == 1
        with pytest.raises(ValueError):
            ir.node("work").output_contract.validate(0)
