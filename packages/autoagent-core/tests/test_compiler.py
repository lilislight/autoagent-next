"""Compiler diagnostics for authored contracts and callable shapes."""

from collections.abc import AsyncIterator, Iterator
from itertools import pairwise
from typing import Annotated, Any, NotRequired, TypedDict

import pytest

from autoagent.core import (
    ConditionContext,
    ContextPatch,
    Edge,
    InputMappingContext,
    Invocation,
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


async def test_unannotated_operators_and_explicit_contract_metadata() -> None:
    def unspecified(value):
        return value

    def unspecified_return(value: int):
        return value

    compiler = WorkflowCompiler()
    ir_untyped = compiler.compile(single(Operator("untyped", unspecified)))
    assert ir_untyped.node("work").contract == OperatorContract(Any, Any)
    assert (await Invocation(ir_untyped, input=42).run()).outputs == {"work": 42}

    ir_partial = compiler.compile(single(Operator("partial", unspecified_return)))
    assert ir_partial.node("work").contract == OperatorContract(int, Any)

    contract = OperatorContract(int, int)
    ir_explicit = compiler.compile(single(Operator("explicit", unspecified, contract)))
    assert ir_explicit.node("work").contract == contract

    with pytest.raises(WorkflowCompileError, match="does not match operator arity"):
        compiler.compile(
            single(Operator("wrong", identity, OperatorContract(None, int)))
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


async def test_output_binding_and_condition_skip_static_return_annotation_checks() -> (
    None
):
    from typing import Literal

    class CustomPatch(ContextPatch):
        pass

    def returns_int(ctx: OutputBindingContext) -> int:
        return 1

    def returns_unresolved(
        ctx: "UnknownBindingCtx",  # noqa: F821
    ) -> "UnknownPatchReturn":  # noqa: F821
        return None

    def returns_subclass(ctx: OutputBindingContext) -> CustomPatch:
        return CustomPatch(set={"sub": ctx.output})

    def literal_true(ctx: ConditionContext) -> Literal[True]:
        return True

    def cond_returns_str(ctx: ConditionContext) -> str:
        return "not-a-bool"

    def cond_unresolved(
        ctx: "UnknownCondCtx",  # noqa: F821
    ) -> "UnknownCondReturn":  # noqa: F821
        return True

    compiler = WorkflowCompiler()
    # Static return annotations on OutputBinding and Condition never block compilation.
    for binding in (returns_int, returns_unresolved, returns_subclass):
        compiler.compile(single(Operator("identity", identity), output_binding=binding))

    op = Operator("identity", identity)
    for cond in (literal_true, cond_returns_str, cond_unresolved):
        compiler.compile(
            Workflow(
                "condition",
                (Node("s", op), Node("end", op)),
                (Edge("edge", "s", "end", cond),),
            )
        )

    # Valid runtime returns (including Literal[True] and ContextPatch subclass) succeed.
    def read_sub(ctx: InputMappingContext) -> int:
        return ctx.context["sub"]

    wf = Workflow(
        "subclass-patch",
        (
            Node("a", op, output_binding=returns_subclass),
            Node("b", op, input_mapping=read_sub),
        ),
        (Edge("ab", "a", "b", condition=literal_true),),
    )
    res = await Invocation(wf, input=42).run()
    assert res.state.status == "completed" and res.outputs == {"b": 42}

    # Invalid runtime returns are still caught at runtime with the right phase.
    bad_bind = await Invocation(single(op, output_binding=returns_int), input=1).run()
    assert bad_bind.state.status == "failed"
    assert bad_bind.errors[0].phase == "output_binding"
    assert bad_bind.errors[0].type == "ContractError"

    bad_cond = await Invocation(
        Workflow(
            "bad-cond",
            (Node("s", op), Node("end", op)),
            (Edge("edge", "s", "end", cond_returns_str),),
        ),
        input=1,
    ).run()
    assert bad_cond.state.status == "failed"
    assert bad_cond.errors[0].phase == "condition"
    assert bad_cond.errors[0].edge_id == "edge"
    assert bad_cond.errors[0].type == "ContractError"


async def test_single_arg_none_annotation_with_unresolved_return_keeps_one_arg_protocol() -> (
    None
):
    """R2 regression (without future annotations): None param annotation != zero-arg."""
    seen: list[Any] = []

    def execute(data: None) -> "UnknownType":  # noqa: F821
        seen.append(data)
        return data

    def zero() -> "UnknownType":  # noqa: F821
        return 1

    compiler = WorkflowCompiler()
    ir = compiler.compile(single(Operator("exec", execute)))
    node = ir.node("work")
    assert node.accepts_input is True
    assert node.entry.inputs == (type(None),)
    assert node.contract.input is type(None)
    assert node.contract.accepts_input is True
    assert node.contract.output == "UnknownType"

    result = await Invocation(ir, input=None).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs == {"work": None}
    assert seen == [None]

    # Explicit OperatorContract(type(None), ...) matches 1-arg; OperatorContract(None, ...) matches 0-arg.
    ir_explicit = compiler.compile(
        single(Operator("exec", execute, OperatorContract(type(None), int)))
    )
    assert ir_explicit.node("work").accepts_input is True
    assert ir_explicit.node("work").contract.input is type(None)

    with pytest.raises(WorkflowCompileError, match="does not match operator arity"):
        compiler.compile(single(Operator("bad", execute, OperatorContract(None, int))))

    ir_zero = compiler.compile(single(Operator("zero", zero)))
    assert ir_zero.node("work").accepts_input is False
    assert ir_zero.node("work").entry.inputs == ()
    assert ir_zero.node("work").contract.input is None
    assert (await Invocation(ir_zero).run()).outputs == {"work": 1}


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


async def test_unannotated_aggregation_compiles_with_any_metadata() -> None:
    ir = WorkflowCompiler().compile(
        single(Operator("identity", identity), map=Map(1, aggregate=lambda ctx: 0))
    )
    assert ir.node("work").output_type is Any
    assert (await Invocation(ir, input=[1, 2]).run()).outputs == {"work": 0}


class NumberFields(TypedDict):
    number: int
    other: NotRequired[int]


class MixedFields(TypedDict):
    text: str


def direct_connection(source: Any, target: Any) -> Workflow:
    def transfer(value: Any) -> Any:
        return value

    def operator(name: str, annotation: Any) -> Operator:
        return Operator(name, transfer, OperatorContract(annotation, annotation))

    return Workflow(
        "direct",
        (
            Node("s", operator("produce", source)),
            Node("end", operator("consume", target)),
        ),
        (Edge("direct", "s", "end"),),
    )


@pytest.mark.parametrize(
    ("source", "target", "value"),
    [
        (int, Any, 4),
        (list[int], list, [4]),
        (dict[str, int], dict, {"number": 4}),
        (NumberFields, dict[str, int], {"number": 4, "other": 5}),
        (float, int, 4.5),
        (bool, int, True),
        (list[int], list[str], [1, "a"]),
        (MixedFields, dict[str, int], {"text": "ok"}),
        (dict[str, int], NumberFields, {"number": 7}),
        (tuple[int, ...], set[int], (1, 2)),
    ],
)
async def test_direct_edge_passes_native_values_regardless_of_annotations(
    source: Any, target: Any, value: Any
) -> None:
    ir = WorkflowCompiler().compile(direct_connection(source, target))
    assert ir.node("s").output_type == source
    assert ir.node("end").contract.input == target
    result = await Invocation(ir, input=value).run()
    assert result.state.status == "completed", result.errors
    assert result.outputs["end"] is value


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


async def test_suspend_only_operator_defers_invalid_suspension_target_to_runtime() -> (
    None
):
    calls = []

    def entry(value: int) -> Suspension:
        calls.append(value)
        return RuntimeAPI.current().suspend(request=value, output=value)

    for contract in (None, OperatorContract(int, int)):
        calls.clear()
        compiled = WorkflowCompiler().compile(
            single(Operator("wait", entry, contract), retry=RetryPolicy(3))
        )
        result = await Invocation(compiled, input=4).run()
        assert result.state.status == "failed" and result.state.suspensions == {}
        assert [error.phase for error in result.errors] == ["suspension_contract"]
        assert calls == [4]


def test_multiple_terminal_annotations_combine_or_use_explicit_metadata() -> None:
    positive = Annotated[int, "gt0"]

    def entry(value: int) -> positive | Suspension:
        return value

    def shared(value: int, response: int) -> positive:
        return value + response

    def different(value: int, response: int) -> str:
        return str(value + response)

    compiler = WorkflowCompiler()
    inferred_shared = compiler.compile(
        single(Operator("shared", entry, continuations={"finish": shared}))
    )
    assert inferred_shared.node("work").output_type == positive

    inferred_diff = compiler.compile(
        single(Operator("diff", entry, continuations={"finish": different}))
    )
    assert inferred_diff.node("work").output_type == (positive | str)

    explicit = compiler.compile(
        single(
            Operator(
                "explicit",
                entry,
                OperatorContract(int, positive),
                {"finish": different},
            )
        )
    )
    assert explicit.node("work").output_type == positive
    assert explicit.node("work").continuations["finish"].inputs == (int, int)
