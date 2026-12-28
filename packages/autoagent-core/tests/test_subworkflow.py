"""Compile-time composition through ordinary Core execution and recovery."""

import asyncio
import subprocess
import sys
import weakref
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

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
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    RuntimeEvent,
    RuntimeEventLevel,
    Stream,
    StreamContext,
    SubWorkflow,
    Suspension,
    TimeoutPolicy,
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
    WorkflowGroupIR,
    WorkflowIR,
)
from autoagent.core.compiler import WorkflowGroupIR as CompilerGroupIR

from .event_helpers import handlers


def identity(value: int) -> int:
    return value


def add_one(value: int) -> int:
    return value + 1


def ask(value: int) -> Suspension:
    return RuntimeAPI.current().suspend(request=value, output=value)


def answer(value: int, response: int) -> int:
    return value + response


ECHO = Operator("identity", identity)
STEP = Operator("add-one", add_one)


class Sink:
    collect_user = True

    def __init__(self, level: RuntimeEventLevel | None = "full") -> None:
        self.runtime_level = level
        self.collect_runtime = level is not None
        self.runtime: list[RuntimeEvent] = []
        self.user: list[UserEvent] = []

    def record_runtime(self, event: RuntimeEvent) -> None:
        self.runtime.append(event)

    def record_user(self, event: UserEvent) -> None:
        self.user.append(event)


def plain(*names: str) -> tuple[Node, ...]:
    return tuple(Node(name, ECHO) for name in names)


def embedded(
    child: Workflow,
    *,
    entry_node_id: str | None = None,
    exit_node_id: str | None = None,
) -> Workflow:
    return Workflow(
        "root", (SubWorkflow("box", child, entry_node_id, exit_node_id),), ()
    )


def test_group_exports_and_existing_ir_constructors() -> None:
    assert CompilerGroupIR is WorkflowGroupIR
    ir = WorkflowCompiler().compile(Workflow("root", plain("one"), (), version="2"))
    assert ir.groups == ()
    assert (
        WorkflowIR("root", ir.nodes, (), ("one",), ("one",), (), "fail_fast", "2", None)
        == ir
    )
    assert (
        WorkflowIR(
            workflow_id="root",
            nodes=ir.nodes,
            edges=(),
            entry_node_ids=("one",),
            exit_node_ids=("one",),
            version="2",
        )
        == ir
    )


@pytest.mark.parametrize("root_node", [False, True])
def test_pruned_group_cannot_reclaim_reused_node_id(root_node: bool) -> None:
    leaf = Workflow("leaf", plain("x"), ())
    branch = Workflow("branch", (Node("keep", ECHO), SubWorkflow("b", leaf)), ())
    reuse = Node("a/b/x", ECHO) if root_node else SubWorkflow("a/b", leaf)
    root = Workflow("root", (SubWorkflow("a", branch, entry_node_id="keep"), reuse), ())
    ir = WorkflowCompiler().compile(root)
    assert ir.entry_node_ids == ("a/keep", "a/b/x")
    expected = [("a", None, ("a/keep",))]
    if not root_node:
        expected.append(("a/b", None, ("a/b/x",)))
    assert [(g.label, g.parent_group_id, g.node_ids) for g in ir.groups] == expected


def test_special_placement_paths_are_distinct_and_reproducible() -> None:
    label = 'b":/雪\\n'

    def definition() -> Workflow:
        leaf = Workflow("leaf", plain("x"), ())
        wrapper = Workflow("wrapper", (SubWorkflow(label, leaf),), ())
        sibling = Workflow("other", plain("y"), ())
        return Workflow(
            "root", (SubWorkflow("a", wrapper), SubWorkflow("a/" + label, sibling)), ()
        )

    compiler = WorkflowCompiler()
    groups = compiler.compile(definition()).groups
    assert groups == compiler.compile(definition()).groups
    outer, nested, direct = groups
    assert len({g.id for g in groups}) == 3
    assert outer.node_ids == () and outer.parent_group_id is None
    assert (nested.label, nested.parent_group_id, nested.node_ids) == (
        label,
        outer.id,
        (f"a/{label}/x",),
    )
    assert (direct.label, direct.parent_group_id, direct.node_ids) == (
        "a/" + label,
        None,
        (f"a/{label}/y",),
    )


def test_outer_entry_can_retain_only_part_of_an_inner_group() -> None:
    leaf = Workflow(
        "leaf", plain("unused", "start", "end"), (Edge("next", "start", "end"),)
    )
    wrapper = Workflow(
        "wrapper", (SubWorkflow("inner", leaf, entry_node_id="start"),), ()
    )
    outer = Workflow(
        "outer",
        (
            Node("begin", ECHO),
            SubWorkflow("kept", wrapper),
            SubWorkflow("removed", wrapper),
            Node("finish", ECHO),
        ),
        (Edge("jump", "begin", "kept/inner/end"), Edge("out", "kept", "finish")),
    )
    ir = WorkflowCompiler().compile(embedded(outer, entry_node_id="begin"))
    assert tuple(n.id for n in ir.nodes) == (
        "box/begin",
        "box/kept/inner/end",
        "box/finish",
    )
    box, kept, _ = ir.groups
    assert [(g.label, g.parent_group_id, g.node_ids) for g in ir.groups] == [
        ("box", None, ("box/begin", "box/finish")),
        ("kept", box.id, ()),
        ("inner", kept.id, ("box/kept/inner/end",)),
    ]


async def test_child_identity_is_descriptive_only() -> None:
    compiler = WorkflowCompiler()
    child = Workflow("", plain("work"), (), version=" ")
    ir = compiler.compile(embedded(child))
    (group,) = ir.groups
    assert group == WorkflowGroupIR(group.id, None, "box", "", " ", ("box/work",))
    inv = Invocation(ir, input=3)
    saved = inv.checkpoint()
    assert "groups" not in saved
    assert (saved["workflow_id"], saved["workflow_version"]) == ("root", "1")
    inv.unload()
    updated = compiler.compile(embedded(replace(child, id="new", version="99")))
    inv.load(saved, workflow=updated)
    assert (await inv.run()).outputs == {"box/work": 3}


async def test_compile_reuse_and_rewire_nested_first_and_last_placements() -> None:
    first = Node("prepare", STEP)
    last = Node("finish", STEP)
    internal = Edge("inside", "prepare", "finish")
    child = Workflow("child-version-unused", (first, last), (internal,), version="99")
    middle = Workflow("wrapper", (SubWorkflow("inner", child),), ())
    workflow = Workflow(
        "outer",
        (
            SubWorkflow("left", middle),
            Node("middle", ECHO),
            SubWorkflow("right", middle),
        ),
        (
            Edge("enter-middle", "left", "middle"),
            Edge("enter-right", "middle", "right"),
        ),
        version="2",
    )
    compiler = WorkflowCompiler()
    ir = compiler.compile(workflow)
    assert ir == compiler.compile(workflow)
    left, first_inner, right, last_inner = ir.groups
    assert len({g.id for g in ir.groups}) == 4
    assert ir.groups == (
        WorkflowGroupIR(left.id, None, "left", "wrapper", "1", ()),
        WorkflowGroupIR(
            first_inner.id,
            left.id,
            "inner",
            "child-version-unused",
            "99",
            ("left/inner/prepare", "left/inner/finish"),
        ),
        WorkflowGroupIR(right.id, None, "right", "wrapper", "1", ()),
        WorkflowGroupIR(
            last_inner.id,
            right.id,
            "inner",
            "child-version-unused",
            "99",
            ("right/inner/prepare", "right/inner/finish"),
        ),
    )
    assert [node.id for node in ir.nodes] == [
        "left/inner/prepare",
        "left/inner/finish",
        "middle",
        "right/inner/prepare",
        "right/inner/finish",
    ]
    assert [(edge.id, edge.source, edge.target) for edge in ir.edges] == [
        ("left/inner/inside", "left/inner/prepare", "left/inner/finish"),
        ("right/inner/inside", "right/inner/prepare", "right/inner/finish"),
        ("enter-middle", "left/inner/finish", "middle"),
        ("enter-right", "middle", "right/inner/prepare"),
    ]
    assert (ir.entry_node_ids, ir.exit_node_ids) == (
        ("left/inner/prepare",),
        ("right/inner/finish",),
    )
    assert (ir.workflow_id, ir.version) == ("outer", "2")
    assert ir.node("left/inner/prepare").definition.operator is first.operator
    assert ir.node("right/inner/prepare").entry is ir.node("left/inner/prepare").entry
    assert child.nodes == (first, last) and child.edges == (internal,)
    assert first.id == "prepare" and internal.source == "prepare"
    invocations = [Invocation(ir, input=value) for value in (0, 7)]
    assert all(inv._ir is ir for inv in invocations)
    results = await asyncio.gather(*(inv.run() for inv in invocations))
    assert [result.outputs for result in results] == [
        {"right/inner/finish": 4},
        {"right/inner/finish": 11},
    ]


def test_references_are_not_limited_by_python_recursion_depth() -> None:
    workflow = Workflow("leaf", plain("work"), ())
    for _ in range(sys.getrecursionlimit() + 1):
        workflow = Workflow("level", (SubWorkflow("box", workflow),), ())
    ir = WorkflowCompiler().compile(workflow)
    assert len(ir.groups) == sys.getrecursionlimit() + 1
    assert ir.groups[0].parent_group_id is None
    assert all(
        child.parent_group_id == parent.id and not parent.node_ids
        for parent, child in zip(ir.groups[:-1], ir.groups[1:], strict=True)
    )
    assert ir.groups[-1].node_ids == ir.entry_node_ids
    assert (
        ir.entry_node_ids
        == ir.exit_node_ids
        == (("box/" * (sys.getrecursionlimit() + 1)) + "work",)
    )


def test_multiple_boundaries_and_unreachable_exit_selectors() -> None:
    child = Workflow(
        "choices",
        plain("left", "right", "success", "side", "discarded"),
        (
            Edge("success", "left", "success"),
            Edge("side", "left", "side"),
            Edge("discard", "right", "discarded"),
        ),
    )
    compiler = WorkflowCompiler()
    failures = (
        (None, None, "SUBWORKFLOW_ENTRY_REQUIRED"),
        ("missing", None, "SUBWORKFLOW_ENTRY_INVALID"),
        ("success", None, "SUBWORKFLOW_ENTRY_INVALID"),
        ("left", None, "SUBWORKFLOW_EXIT_REQUIRED"),
        ("left", "discarded", "SUBWORKFLOW_EXIT_INVALID"),
        ("left", "left", "SUBWORKFLOW_EXIT_INVALID"),
    )
    for entry, exit_id, code in failures:
        with pytest.raises(WorkflowCompileError) as caught:
            compiler.compile(embedded(child, entry_node_id=entry, exit_node_id=exit_id))
        assert caught.value.code == code
    ir = compiler.compile(embedded(child, entry_node_id="left", exit_node_id="success"))
    assert tuple(node.id for node in ir.nodes) == (
        "box/left",
        "box/success",
        "box/side",
    )
    assert ir.exit_node_ids == ("box/success", "box/side")
    assert ir.groups[0].node_ids == ("box/left", "box/success", "box/side")


async def test_entry_pruning_removes_other_incoming_edges_without_evaluating_conditions() -> (
    None
):
    visits = []

    def condition(ctx: ConditionContext) -> bool:
        visits.append(ctx.source_node_id)
        return True

    child = Workflow(
        "pruned",
        (*plain("selected", "join"), Node("other", Operator("unused", lambda x, y: x))),
        (Edge("kept", "selected", "join", condition), Edge("removed", "other", "join")),
    )
    ir = WorkflowCompiler().compile(embedded(child, entry_node_id="selected"))
    assert visits == []
    assert [edge.id for edge in ir.edges] == ["box/kept"]
    assert (await Invocation(ir, input=5).run()).outputs == {"box/join": 5}
    assert visits == ["selected"]


def test_entry_selection_cannot_hide_expanded_identity_collisions() -> None:
    leaf = Workflow("leaf", plain("work"), ())
    child = Workflow(
        "child",
        (Node("kept", ECHO), Node("inner/work", ECHO), SubWorkflow("inner", leaf)),
        (),
    )
    with pytest.raises(WorkflowCompileError) as caught:
        WorkflowCompiler().compile(embedded(child, entry_node_id="kept"))
    assert caught.value.code == "NODE_ID_DUPLICATE"


async def test_conflicting_incoming_ids_use_fixed_global_namespace_for_whole_node() -> (
    None
):
    captured = []

    def branch(ctx: InputMappingContext) -> int:
        assert tuple(ctx.incoming) == ("branch",)
        return ctx.incoming["branch"]

    def join(ctx: InputMappingContext) -> int:
        captured.append(dict(ctx.incoming))
        return sum(ctx.incoming.values())

    def add_external(ctx: ConditionContext) -> bool:
        return ctx.output == 5

    child = Workflow(
        "child",
        (
            Node("start", STEP),
            Node("branch", STEP, input_mapping=branch),
            Node("join", ECHO, input_mapping=join),
        ),
        (
            Edge("x", "start", "join"),
            Edge("branch", "start", "branch"),
            Edge("y", "branch", "join"),
        ),
    )
    workflow = Workflow(
        "root",
        (Node("root", ECHO), SubWorkflow("review", child)),
        (
            Edge("enter", "root", "review"),
            Edge("x", "root", "review/join", add_external),
        ),
    )
    ir = WorkflowCompiler().compile(workflow)
    assert (await Invocation(ir, input=5).run()).outputs == {"review/join": 18}
    assert (await Invocation(ir, input=0).run()).outputs == {"review/join": 3}
    assert captured == [
        {"review/x": 6, "x": 5, "review/y": 7},
        {"review/x": 1, "review/y": 2},
    ]


async def test_selected_exit_advances_while_another_export_is_suspended() -> None:
    child = Workflow(
        "fork",
        (
            *plain("enter", "main"),
            Node("side", Operator("park", ask, continuations={"answer": answer})),
        ),
        (Edge("main", "enter", "main"), Edge("side", "enter", "side")),
    )
    workflow = Workflow(
        "parent",
        (SubWorkflow("branch", child, exit_node_id="main"), Node("after", STEP)),
        (Edge("leave", "branch", "after"),),
    )
    invocation = Invocation(workflow, input=10)
    first = await invocation.run()
    assert first.state.status == "suspended"
    assert first.outputs == {"after": 11}
    [sid] = first.state.suspensions
    final = await invocation.resume({sid: 3})
    assert final.outputs == {"branch/side": 13, "after": 11}


async def test_nested_exit_selector_uses_the_definition_level_placeholder() -> None:
    inner = Workflow(
        "inner",
        plain("start", "selected", "other"),
        (Edge("a", "start", "selected", lambda _: False), Edge("b", "start", "other")),
    )
    middle = Workflow(
        "middle",
        (SubWorkflow("inside", inner, exit_node_id="selected"),),
        (),
    )
    workflow = Workflow(
        "root",
        (
            SubWorkflow(
                "middle", middle, entry_node_id="inside", exit_node_id="inside"
            ),
            Node("after", STEP),
        ),
        (Edge("leave", "middle", "after"),),
    )
    ir = WorkflowCompiler().compile(workflow)
    assert ir.edge("leave").source == "middle/inside/selected"
    assert (await Invocation(ir, input=5).run()).outputs == {"middle/inside/other": 5}


@pytest.mark.parametrize("indirect", [False, True])
def test_only_ancestral_workflow_reference_is_recursive(indirect: bool) -> None:
    root = Workflow("root", (), ())
    nested = Workflow("nested", (SubWorkflow("again", root),), ()) if indirect else root
    object.__setattr__(root, "nodes", (SubWorkflow("box", nested),))
    with pytest.raises(WorkflowCompileError) as caught:
        WorkflowCompiler().compile(root)
    assert caught.value.code == "SUBWORKFLOW_RECURSION"


@pytest.mark.parametrize(
    ("workflow", "code"),
    [
        (
            Workflow(
                "root",
                (
                    Node("box", ECHO),
                    SubWorkflow("box", Workflow("child", plain("x"), ())),
                ),
                (),
            ),
            "NODE_ID_DUPLICATE",
        ),
        (
            Workflow(
                "root",
                (
                    Node("box/x", ECHO),
                    SubWorkflow("box", Workflow("child", plain("x"), ())),
                ),
                (),
            ),
            "NODE_ID_DUPLICATE",
        ),
        (
            Workflow(
                "root",
                (
                    SubWorkflow(
                        "box",
                        Workflow("child", plain("x", "y"), (Edge("edge", "x", "y"),)),
                    ),
                    Node("z", ECHO),
                ),
                (Edge("box/edge", "box", "z"),),
            ),
            "EDGE_ID_DUPLICATE",
        ),
        (
            embedded(Workflow("child", plain("yes", "yes"), ()), entry_node_id="yes"),
            "NODE_ID_DUPLICATE",
        ),
        (
            embedded(
                Workflow(
                    "child",
                    plain("entry", "end"),
                    (Edge("fine", "entry", "end"), Edge("bad", "entry", "missing")),
                )
            ),
            "EDGE_ENDPOINT_UNKNOWN",
        ),
        (
            embedded(
                Workflow(
                    "child-dangling-source",
                    plain("entry", "end"),
                    (Edge("fine", "entry", "end"), Edge("bad", "missing", "end")),
                )
            ),
            "EDGE_ENDPOINT_UNKNOWN",
        ),
        (
            embedded(
                Workflow(
                    "cycle",
                    plain("a", "b"),
                    (Edge("a-b", "a", "b"), Edge("b-a", "b", "a")),
                )
            ),
            "SUBWORKFLOW_ENTRY_MISSING",
        ),
        (
            embedded(
                Workflow(
                    "no-exit",
                    plain("a", "b"),
                    (Edge("a-b", "a", "b"), Edge("b-b", "b", "b")),
                )
            ),
            "SUBWORKFLOW_EXIT_MISSING",
        ),
    ],
)
def test_invalid_placement_uses_graph_and_boundary_errors(
    workflow: Workflow, code: str
) -> None:
    with pytest.raises(WorkflowCompileError) as caught:
        WorkflowCompiler().compile(workflow)
    assert caught.value.code == code


def _first_incoming(ctx: InputMappingContext) -> int:
    return next(iter(ctx.incoming.values()))


@pytest.mark.parametrize(
    "workflow",
    [
        # 1. Child invalid source collides with parent node name.
        Workflow(
            "parent-source-collision",
            (
                Node("missing", Operator("seed", lambda: 1)),
                SubWorkflow(
                    "stage",
                    Workflow(
                        "child",
                        (
                            Node("entry", ECHO),
                            Node("end", ECHO, input_mapping=_first_incoming),
                        ),
                        (
                            Edge("fine", "entry", "end"),
                            Edge("bad", "missing", "end"),
                        ),
                    ),
                ),
            ),
            (Edge("start", "missing", "stage"),),
        ),
        # 2. Child invalid target collides with parent node name.
        Workflow(
            "parent-target-collision",
            (
                Node("missing", ECHO, input_mapping=_first_incoming),
                SubWorkflow(
                    "stage",
                    Workflow(
                        "child",
                        plain("entry", "end"),
                        (
                            Edge("fine", "entry", "end"),
                            Edge("bad", "entry", "missing"),
                        ),
                    ),
                ),
            ),
            (Edge("finish", "stage", "missing"),),
        ),
        # 3a. Multi-level nested invalid source collides with root ancestor node name.
        Workflow(
            "ancestor-source-collision",
            (
                Node("missing", Operator("seed", lambda: 1)),
                SubWorkflow(
                    "outer",
                    Workflow(
                        "middle",
                        (
                            SubWorkflow(
                                "inner",
                                Workflow(
                                    "leaf",
                                    (
                                        Node("entry", ECHO),
                                        Node(
                                            "end", ECHO, input_mapping=_first_incoming
                                        ),
                                    ),
                                    (
                                        Edge("fine", "entry", "end"),
                                        Edge("bad", "missing", "end"),
                                    ),
                                ),
                            ),
                        ),
                        (),
                    ),
                ),
            ),
            (Edge("start", "missing", "outer"),),
        ),
        # 3b. Multi-level nested invalid target collides with root ancestor node name (including prefixed ID).
        Workflow(
            "ancestor-target-collision",
            (
                SubWorkflow(
                    "outer",
                    Workflow(
                        "middle",
                        (
                            SubWorkflow(
                                "inner",
                                Workflow(
                                    "leaf",
                                    plain("entry", "end"),
                                    (
                                        Edge("fine", "entry", "end"),
                                        Edge("bad", "entry", "missing"),
                                    ),
                                ),
                            ),
                        ),
                        (),
                    ),
                ),
                Node("outer/inner/missing", ECHO, input_mapping=_first_incoming),
                Node("missing", ECHO, input_mapping=_first_incoming),
            ),
            (
                Edge("to_prefixed", "outer", "outer/inner/missing"),
                Edge("to_plain", "outer", "missing"),
            ),
        ),
        # 4a. Sibling SubWorkflow collision via sibling expanded ID.
        Workflow(
            "sibling-expanded-collision",
            (
                SubWorkflow(
                    "first",
                    Workflow(
                        "c1",
                        plain("entry", "end"),
                        (
                            Edge("fine", "entry", "end"),
                            Edge("bad", "entry", "second/work"),
                        ),
                    ),
                ),
                SubWorkflow(
                    "second",
                    Workflow(
                        "c2",
                        (Node("work", ECHO, input_mapping=_first_incoming),),
                        (),
                    ),
                ),
            ),
            (Edge("link", "first", "second"),),
        ),
        # 4b. Sibling SubWorkflow prefix-concatenation collision ("a" + "b/x" == "a/b" + "x").
        Workflow(
            "sibling-prefix-collision",
            (
                SubWorkflow(
                    "a",
                    Workflow(
                        "c1",
                        plain("entry", "end"),
                        (Edge("fine", "entry", "end"), Edge("bad", "entry", "b/x")),
                    ),
                ),
                SubWorkflow(
                    "a/b",
                    Workflow(
                        "c2",
                        (Node("x", ECHO, input_mapping=_first_incoming),),
                        (),
                    ),
                ),
            ),
            (Edge("link", "a", "a/b"),),
        ),
        # 5a. Self-mount prefix collision on target ("a/end" inside SubWorkflow("a", ...)).
        Workflow(
            "self-prefix-target-collision",
            (
                SubWorkflow(
                    "a",
                    Workflow(
                        "child",
                        (
                            *plain("entry", "mid"),
                            Node("end", ECHO, input_mapping=_first_incoming),
                        ),
                        (
                            Edge("e1", "entry", "mid"),
                            Edge("e2", "mid", "end"),
                            Edge("bad", "entry", "a/end"),
                        ),
                    ),
                ),
            ),
            (),
        ),
        # 5b. Self-mount prefix collision on source ("a/entry" inside SubWorkflow("a", ...)).
        Workflow(
            "self-prefix-source-collision",
            (
                SubWorkflow(
                    "a",
                    Workflow(
                        "child",
                        (
                            *plain("entry", "mid"),
                            Node("end", ECHO, input_mapping=_first_incoming),
                        ),
                        (
                            Edge("e1", "entry", "mid"),
                            Edge("e2", "mid", "end"),
                            Edge("bad", "a/entry", "end"),
                        ),
                    ),
                ),
            ),
            (),
        ),
        # 5c. Self-mount prefix collision with existing direct edge must not drift to EDGE_DUPLICATE_ENDPOINTS.
        Workflow(
            "self-prefix-duplicate-pair-collision",
            (
                SubWorkflow(
                    "a",
                    Workflow(
                        "child",
                        (
                            Node("entry", ECHO),
                            Node("end", ECHO, input_mapping=_first_incoming),
                        ),
                        (
                            Edge("fine", "entry", "end"),
                            Edge("bad", "entry", "a/end"),
                        ),
                    ),
                ),
            ),
            (),
        ),
        # 5d. Multi-level self-mount prefix collision from leaf ("a/b/end" inside "a" -> "b").
        Workflow(
            "ancestor-self-prefix-leaf-collision",
            (
                SubWorkflow(
                    "a",
                    Workflow(
                        "middle",
                        (
                            SubWorkflow(
                                "b",
                                Workflow(
                                    "leaf",
                                    (
                                        *plain("entry", "mid"),
                                        Node(
                                            "end", ECHO, input_mapping=_first_incoming
                                        ),
                                    ),
                                    (
                                        Edge("e1", "entry", "mid"),
                                        Edge("e2", "mid", "end"),
                                        Edge("bad", "entry", "a/b/end"),
                                    ),
                                ),
                            ),
                        ),
                        (),
                    ),
                ),
            ),
            (),
        ),
        # 5e. Multi-level self-mount prefix collision from middle ("a/b/end" instead of "b/end" inside "a").
        Workflow(
            "ancestor-self-prefix-middle-collision",
            (
                SubWorkflow(
                    "a",
                    Workflow(
                        "middle",
                        (
                            Node("start", ECHO),
                            SubWorkflow(
                                "b",
                                Workflow(
                                    "leaf",
                                    (
                                        Node("entry", ECHO),
                                        Node(
                                            "end", ECHO, input_mapping=_first_incoming
                                        ),
                                    ),
                                    (Edge("fine", "entry", "end"),),
                                ),
                            ),
                        ),
                        (
                            Edge("e1", "start", "b"),
                            Edge("bad", "start", "a/b/end"),
                        ),
                    ),
                ),
            ),
            (),
        ),
    ],
    ids=[
        "parent-source",
        "parent-target",
        "ancestor-source",
        "ancestor-target",
        "sibling-expanded",
        "sibling-prefix",
        "self-prefix-target",
        "self-prefix-source",
        "self-prefix-duplicate-pair",
        "ancestor-self-prefix-leaf",
        "ancestor-self-prefix-middle",
    ],
)
def test_subworkflow_invalid_endpoints_cannot_resolve_outside_their_scope(
    workflow: Workflow,
) -> None:
    with pytest.raises(WorkflowCompileError) as caught:
        WorkflowCompiler().compile(workflow)
    assert caught.value.code == "EDGE_ENDPOINT_UNKNOWN"


async def test_local_slash_node_matching_mount_prefix_remains_valid() -> None:
    child = Workflow(
        "child",
        (Node("entry", STEP), Node("a/end", STEP)),
        (Edge("ok", "entry", "a/end"),),
    )
    workflow = Workflow("root", (SubWorkflow("a", child),), ())
    ir = WorkflowCompiler().compile(workflow)
    assert [(e.id, e.source, e.target) for e in ir.edges] == [
        ("a/ok", "a/entry", "a/a/end")
    ]
    result = await Invocation(ir, input=10).run()
    assert result.outputs == {"a/a/end": 12}


async def test_valid_explicit_expanded_refs_and_pruned_invalid_branches_preserved() -> (
    None
):
    inner = Workflow(
        "inner",
        (
            *plain("keep_start", "dead"),
            Node("keep_end", ECHO, input_mapping=_first_incoming),
        ),
        (
            Edge("keep", "keep_start", "keep_end"),
            # Unreachable branch references 'missing' which exists in parent; pruning drops it before validation.
            Edge("dead_out", "dead", "missing"),
            Edge("dead_in", "missing", "dead"),
        ),
    )
    middle = Workflow(
        "middle",
        (
            Node("begin", STEP),
            SubWorkflow("sub", inner, entry_node_id="keep_start"),
            Node("after", STEP),
        ),
        (
            Edge("explicit_in", "begin", "sub/keep_end"),
            Edge("explicit_out", "sub/keep_end", "after"),
        ),
    )
    root = Workflow(
        "root",
        (
            Node("missing", STEP),
            SubWorkflow("box", middle, entry_node_id="begin", exit_node_id="after"),
        ),
        (Edge("root_to_box", "missing", "box"),),
    )
    ir = WorkflowCompiler().compile(root)
    assert tuple(n.id for n in ir.nodes) == (
        "missing",
        "box/begin",
        "box/sub/keep_end",
        "box/after",
    )
    result = await Invocation(ir, input=10).run()
    assert result.outputs == {"box/after": 13}


def test_placeholder_has_no_execution_options_and_slashes_are_allowed() -> None:
    child = Workflow("child", plain("my/step"), ())
    with pytest.raises(TypeError):
        SubWorkflow("box", child, map=Map(2))
    workflow = Workflow(
        "root", (SubWorkflow("path/to", child), Node("ordinary/slash", ECHO)), ()
    )
    assert WorkflowCompiler().compile(workflow).entry_node_ids == (
        "path/to/my/step",
        "ordinary/slash",
    )


async def test_nested_hook_keys_context_patch_and_native_value() -> None:
    seen = []
    value = {"kept": []}

    def root_input(ctx: InputMappingContext) -> dict:
        assert ctx.invocation_input is value and not ctx.incoming
        return ctx.invocation_input

    def mapping(key: str):
        def read(ctx: InputMappingContext) -> dict:
            assert ctx.invocation_input is None
            assert list(ctx.incoming) == [key] and ctx.incoming[key] is value
            seen.append(key)
            return ctx.incoming[key]

        return read

    def bind(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"shared": ctx.output})

    def check(ctx: ConditionContext) -> bool:
        assert ctx.output is value and ctx.context["shared"] is value
        seen.append(ctx.source_node_id)
        return True

    inner = Workflow(
        "inner",
        (
            Node("prepare", ECHO, input_mapping=mapping("enter"), output_binding=bind),
            Node("consume", ECHO, input_mapping=mapping("local/link")),
        ),
        (Edge("local/link", "prepare", "consume", check),),
    )
    middle = Workflow(
        "middle",
        (
            SubWorkflow("inside", inner),
            Node("bridge", ECHO, input_mapping=mapping("bridge")),
        ),
        (Edge("bridge", "inside", "bridge", check),),
    )
    workflow = Workflow(
        "parent",
        (
            Node("start", ECHO, input_mapping=root_input),
            SubWorkflow("box", middle),
            Node("end", ECHO, input_mapping=mapping("leave")),
        ),
        (Edge("enter", "start", "box"), Edge("leave", "box", "end", check)),
    )
    ir = WorkflowCompiler().compile(workflow)
    assert ir.edge("box/inside/local/link").condition is check
    sink = Sink()
    result = await Invocation(ir, input=value, **handlers(sink)).run()
    assert result.outputs["end"] is value
    assert seen == [
        "enter",
        "prepare",
        "local/link",
        "inside",
        "bridge",
        "box",
        "leave",
    ]
    routed = {
        event.payload["node_id"]: tuple(event.payload["evaluated"])
        for event in sink.runtime
        if event.event_type == "RoutingResolved"
    }
    assert routed["box/inside/prepare"] == ("box/inside/local/link",)
    assert routed["box/inside/consume"] == ("box/bridge",)
    assert routed["box/bridge"] == ("leave",)


@pytest.mark.parametrize("level", [None, "basic", "standard", "full"])
async def test_nested_and_cross_boundary_loops_match_manual_graph(
    level: RuntimeEventLevel | None,
) -> None:
    def odd(ctx: ConditionContext) -> bool:
        return ctx.output % 2 != 0

    def even(ctx: ConditionContext) -> bool:
        return ctx.output % 2 == 0

    def again(ctx: ConditionContext) -> bool:
        return ctx.output < 4

    def done(ctx: ConditionContext) -> bool:
        return ctx.output >= 4

    def mapped(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec(
            type="work",
            data={"node_id": ctx.node_id, "scope": ctx.scope, "output": ctx.value},
        )

    work = Node("work", STEP, user_events=UserEvents(node_output=mapped))
    child = Workflow(
        "inner-loop",
        (Node("header", ECHO), work, Node("latch", ECHO)),
        (
            Edge("inner-start", "header", "work"),
            Edge("inner-back", "work", "work", odd),
            Edge("inner-exit", "work", "latch", even),
        ),
    )
    composed = Workflow(
        "loop",
        (Node("start", ECHO), SubWorkflow("group", child), Node("exit", ECHO)),
        (
            Edge("outer-start", "start", "group"),
            Edge("outer-back", "group", "group", again),
            Edge("outer-exit", "group", "exit", done),
        ),
    )
    manual = Workflow(
        "loop",
        (
            Node("start", ECHO),
            Node("group/header", ECHO),
            replace(work, id="group/work"),
            Node("group/latch", ECHO),
            Node("exit", ECHO),
        ),
        (
            Edge("group/inner-start", "group/header", "group/work"),
            Edge("group/inner-back", "group/work", "group/work", odd),
            Edge("group/inner-exit", "group/work", "group/latch", even),
            Edge("outer-start", "start", "group/header"),
            Edge("outer-back", "group/latch", "group/header", again),
            Edge("outer-exit", "group/latch", "exit", done),
        ),
    )
    compiler = WorkflowCompiler()
    composed_ir, manual_ir = compiler.compile(composed), compiler.compile(manual)
    assert composed_ir.loop_regions == manual_ir.loop_regions
    assert {region.id for region in composed_ir.loop_regions} == {
        "group/inner-back",
        "outer-back",
    }
    results = []
    for ir in (composed_ir, manual_ir):
        sink = Sink(level)
        result = await Invocation(
            ir, input=0, invocation_id="same", **handlers(sink)
        ).run()
        assert result.outputs == {"exit": 4} and result.errors == ()
        assert {event.data["node_id"] for event in sink.user} == {"group/work"}
        results.append(
            (
                [replace(event, timestamp=0, timing=None) for event in sink.runtime],
                [replace(event, timestamp=0) for event in sink.user],
            )
        )
    assert results[0] == results[1]


async def test_join_with_zero_argument_control_edge_and_parent_failure_policy() -> None:
    def control() -> int:
        return 90

    def fail(ctx: ConditionContext) -> bool:
        assert ctx.source_node_id == "start"
        raise ValueError("child edge failed")

    def join(ctx: InputMappingContext) -> int:
        assert ctx.incoming == {"data-join": 5, "control-join": 90}
        return sum(ctx.incoming.values())

    child = Workflow(
        "child",
        (
            *plain("start", "data", "bad"),
            Node("control", Operator("control", control)),
            Node("join", ECHO, input_mapping=join),
        ),
        (
            Edge("data", "start", "data"),
            Edge("control", "start", "control"),
            Edge("broken", "start", "bad", fail),
            Edge("data-join", "data", "join"),
            Edge("control-join", "control", "join"),
        ),
        failure_policy="fail_fast",
    )
    workflow = replace(
        embedded(child, exit_node_id="join"), failure_policy="continue_running_branch"
    )
    ir = WorkflowCompiler().compile(workflow)
    assert ir.control_edges == {"box/control"}
    sink = Sink()
    result = await Invocation(ir, input=5, **handlers(sink)).run()
    assert result.state.status == "failed" and result.outputs == {"box/join": 95}
    [error] = result.errors
    assert (error.node_id, error.edge_id, error.message) == (
        "box/start",
        "box/broken",
        "child edge failed",
    )
    [event] = [event for event in sink.runtime if event.event_type == "EdgeFailed"]
    assert event.payload["error"] is error


async def test_map_stream_retry_and_timeout_match_manual_nodes() -> None:
    class Sum:
        def initial(self, ctx: StreamContext) -> int:
            return 0

        def add(self, ctx: StreamContext, state: int, chunk: int) -> int:
            return state + chunk

        def finish(self, ctx: StreamContext, state: int) -> int:
            return state

    attempts = {}

    def stream(value: int) -> Iterator[int]:
        attempts[value] = attempts.get(value, 0) + 1
        if value == 2 and attempts[value] == 1:
            raise ValueError("retry")
        yield value
        yield value * 2

    node = Node(
        "work",
        Operator("stream", stream),
        map=Map(2),
        stream=Stream(Sum()),
        retry=RetryPolicy(2),
        timeout=TimeoutPolicy(1),
    )
    child = Workflow("child", (node,), ())
    outcomes = []
    for workflow in (
        embedded(child),
        Workflow("root", (replace(node, id="box/work"),), ()),
    ):
        attempts.clear()
        sink = Sink()
        result = await Invocation(workflow, input=[1, 2, 3], **handlers(sink)).run()
        assert result.outputs == {"box/work": [3, 6, 9]} and not result.errors
        assert attempts == {1: 1, 2: 2, 3: 1}
        outcomes.append(
            sorted(
                (
                    event.event_type,
                    event.payload.get("node_id"),
                    event.payload.get("attempt"),
                )
                for event in sink.runtime
                if event.event_type.startswith("OperatorCall")
            )
        )
    assert outcomes[0] == outcomes[1]


async def test_completed_child_intermediate_releases_by_consumer_lifetime() -> None:
    class Payload:
        pass

    refs = []

    def allocate(value: int) -> Payload:
        payload = Payload()
        refs.append(weakref.ref(payload))
        return payload

    def consume(value: Payload) -> int:
        assert value is refs[0]()
        return 2

    def park(value: int) -> Suspension:
        assert refs[0]() is None
        return ask(value)

    child = Workflow(
        "child",
        (
            Node("source", Operator("allocate", allocate)),
            Node("consume", Operator("consume", consume)),
        ),
        (Edge("temporary", "source", "consume"),),
    )
    workflow = Workflow(
        "outer",
        (
            SubWorkflow("box", child),
            Node("end", Operator("park", park, continuations={"answer": answer})),
        ),
        (Edge("next", "box", "end"),),
    )
    inv = Invocation(workflow, input=0)
    [sid] = (await inv.run()).state.suspensions
    assert refs[0]() is None
    assert (await inv.resume({sid: 1})).outputs == {"end": 3}


async def test_pause_and_checkpoint_recompile_nested_segment_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autoagent.core.runtime import checkpoint

    visited = []
    pausing = None

    def entry(value: int) -> Suspension:
        visited.append(("entry", value))
        return ask(value)

    async def continuation(value: int, response: int) -> int | Suspension:
        nonlocal pausing
        visited.append(("continuation", response))
        if response == 1:
            pausing = asyncio.eager_task_factory(
                asyncio.get_running_loop(), inv.pause()
            )
            return ask(value + response)
        return value + response

    def map_event(ctx: UserEventContext) -> UserEventSpec:
        return UserEventSpec("work", ctx.value)

    child = Workflow(
        "child",
        (
            Node(
                "work",
                Operator("park", entry, continuations={"again": continuation}),
                user_events=UserEvents(
                    responded=map_event, suspended=map_event, node_output=map_event
                ),
            ),
        ),
        (),
    )
    workflow = embedded(Workflow("middle", (SubWorkflow("inner", child),), ()))
    sink = Sink()
    inv = Invocation(workflow, entry="box/inner/work", input=8, **handlers(sink))
    [first_id] = (await inv.run()).state.suspensions
    boundary = await inv.resume({first_id: 1})
    assert boundary.state.status == (await pausing).state.status == "paused"
    [second_id] = boundary.state.suspensions
    saved = inv.checkpoint()
    inv.unload()
    restored_sink = Sink()
    parked_ns = 2_000_000_000
    monkeypatch.setattr(checkpoint, "time_ns", lambda: saved["at_wall_ns"] + parked_ns)
    inv.load(
        saved, workflow=WorkflowCompiler().compile(workflow), **handlers(restored_sink)
    )
    assert set(inv.result.state.suspensions) == {second_id}
    assert (await inv.resume({second_id: 5})).outputs == {"box/inner/work": 14}
    assert visited == [("entry", 8), ("continuation", 1), ("continuation", 5)]
    assert restored_sink.runtime[0].sequence == sink.runtime[-1].sequence + 1
    assert restored_sink.user[0].sequence == sink.user[-1].sequence + 1
    [started] = [
        event
        for event in restored_sink.runtime
        if event.event_type == "OperatorCallStarted"
    ]
    assert (started.payload["node_id"], started.payload["segment_index"]) == (
        "box/inner/work",
        3,
    )
    assert restored_sink.runtime[-1].timing.elapsed_ns >= (
        saved["event_progress"]["elapsed_ns"] + parked_ns
    )


def test_subworkflow_checkpoint_in_two_real_processes(tmp_path: Path) -> None:
    script = """
import asyncio
import pickle
import sys
from pathlib import Path
from autoagent.core import Invocation, Node, Operator, RuntimeAPI, SubWorkflow, Workflow

def ask(value):
    return RuntimeAPI.current().suspend(request=value, output=value)

def answer(value, response):
    return value + response

child = Workflow("inner", (Node("leaf", Operator("work", ask,
    continuations={"answer": answer})),), ())
workflow = Workflow("outer", (SubWorkflow("placement", child),), (), version="3")

async def main():
    path = Path(sys.argv[2])
    if sys.argv[1] == "save":
        inv = Invocation(workflow, invocation_id="portable", input=40)
        [sid] = (await inv.run()).state.suspensions
        inv.respond({sid: 2})
        path.write_bytes(pickle.dumps(inv.checkpoint()))
        inv.unload()
    else:
        inv = Invocation.from_checkpoint(workflow, pickle.loads(path.read_bytes()))
        assert inv.id == "portable"
        assert (await inv.run()).outputs == {"placement/leaf": 42}

asyncio.run(main())
"""
    path = tmp_path / "portable.pickle"
    for mode in ("save", "restore"):
        subprocess.run(
            [sys.executable, "-c", script, mode, str(path)],
            check=True,
            timeout=10,
            capture_output=True,
            text=True,
        )
