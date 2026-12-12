"""Regression coverage for failure routing in legal shared-Header loops."""

import asyncio
import pickle
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from autoagent.core import Edge, Invocation, Node, Operator, RuntimeAPI, Workflow
from autoagent.core.runtime import runtime as runtime_module


def identity(value):
    return value


def advance(value):
    return value + 1


def yes(_):
    return True


def no(_):
    return False


def broken(_):
    raise ValueError("condition probe")


def join(ctx):
    return sum(ctx.incoming.values())


def park(value):
    return RuntimeAPI.current().suspend(request=value, output=value)


def continue_a(value, response):
    return value + response


def node(name, handler=identity, **options):
    return Node(name, Operator(name, handler), **options)


def workflow(name, nodes, edges, policy="continue_running_branch"):
    return Workflow(name, tuple(nodes), tuple(edges), failure_policy=policy)


def _dormant_sibling_graph(a, b):
    return workflow(
        "r1",
        [
            node("start"),
            node("h"),
            node("a"),
            node("b"),
            node("join", input_mapping=join),
            node("end-b"),
        ],
        [
            Edge("enter", "start", "h"),
            Edge("seed", "start", "join"),
            Edge("to-a", "h", "a", no),
            Edge("to-b", "h", "b", broken),
            Edge(a, "a", "h", yes),
            Edge(b, "b", "h", yes),
            Edge("a-out", "a", "join", no),
            Edge("b-out", "b", "end-b", no),
        ],
    )


def _failed_switch_graph():
    def to_a(ctx):
        if ctx.output == 1:
            return broken(ctx)
        return True

    return workflow(
        "r2",
        [
            node("start"),
            node("h"),
            node("a", advance),
            node("b"),
            node("end-a"),
            node("join-b", input_mapping=join),
        ],
        [
            Edge("enter", "start", "h"),
            Edge("seed", "start", "join-b"),
            Edge("to-a", "h", "a", to_a),
            Edge("to-b", "h", "b", lambda ctx: ctx.output == 1),
            Edge("b1", "a", "h", yes),
            Edge("b2", "b", "h", no),
            Edge("a-out", "a", "end-a", no),
            Edge("b-out", "b", "join-b", yes),
        ],
    )


def _late_dependency_graph(extra, switch, called, header_exit=False, late_seed=False):
    seed_gate = asyncio.Event()

    def to_b(ctx):
        if ctx.output == 0:
            return broken(ctx)
        return switch

    def first_out(ctx):
        return not switch

    def observed(name):
        def handler(value):
            called.append((name, value))
            if name == "b":
                seed_gate.set()
            return value

        return handler

    async def seed(value):
        await seed_gate.wait()
        called.append(("seed", value))
        return value

    nodes = [
        node("start"),
        node("h"),
        node("a", advance),
        node("b", observed("b")),
        node("healthy"),
        node("next", observed("next"), input_mapping=join),
        node("latch"),
        node("end"),
    ]
    edges = [
        Edge("enter", "start", "h"),
        Edge("to-a", "h", "a", lambda ctx: ctx.output == 0),
        Edge("to-b", "h", "b", to_b),
        Edge("b1", "a", "h", yes if (switch or header_exit) else no),
        Edge("b2", "b", "h", no),
        Edge("into-next", "b", "next", yes),
        Edge(
            "healthy",
            "h" if header_exit else "a",
            "healthy",
            (lambda ctx: ctx.output == 1) if header_exit else first_out,
        ),
        Edge("next-work", "next", "latch"),
        Edge("next-back", "latch", "next", no),
        Edge("next-out", "latch", "end", yes),
    ]
    if extra and late_seed:
        nodes.append(node("seed", seed))
        edges.extend(
            (Edge("start-seed", "start", "seed"), Edge("seed", "seed", "next"))
        )
    elif extra:
        edges.append(Edge("seed", "start", "next"))
    return workflow("r3", nodes, edges)


def _direct_exit_graph(siblings, direct, inputs):
    def joined(ctx):
        inputs.append(tuple(ctx.incoming))
        return join(ctx)

    return workflow(
        "r4",
        [
            node("start"),
            node("h"),
            node("a"),
            node("end-a"),
            node("join", input_mapping=joined),
            *([node("b"), node("end-b")] if siblings else []),
        ],
        [
            Edge("enter", "start", "h"),
            Edge("seed", "start", "join"),
            Edge("fail-a", "h", "a", broken),
            Edge("a-back", "a", "h", yes),
            Edge("a-exit", "a", "end-a", no),
            Edge("direct", "h", "join", direct),
            *(
                [
                    Edge("to-b", "h", "b", no),
                    Edge("b-back", "b", "h", yes),
                    Edge("b-exit", "b", "end-b", no),
                ]
                if siblings
                else []
            ),
        ],
    )


def assert_condition_failure(result, edge_id):
    assert result.state.status == "failed"
    [error] = result.errors
    assert (error.node_id, error.phase, error.edge_id, error.type) == (
        "h",
        "condition",
        edge_id,
        "ValueError",
    )
    assert error.message == "condition probe"


@pytest.mark.parametrize(
    ("healthy", "failed"), [("a-back", "z-back"), ("z-back", "a-back")]
)
async def test_dormant_sibling_waits_for_failed_sibling_settlement(healthy, failed):
    invocation = Invocation(_dormant_sibling_graph(healthy, failed), input=0)
    result = await asyncio.wait_for(invocation.run(), 2)
    assert_condition_failure(result, "to-b")
    assert result.outputs == {}


@pytest.fixture
def settled_dependencies(monkeypatch):
    observed = []
    check_quiescence = runtime_module.check_quiescence

    def observe(workflow, state):
        observed.append((tuple(state.boundaries), tuple(state.resolutions)))
        check_quiescence(workflow, state)

    monkeypatch.setattr(runtime_module, "check_quiescence", observe)
    return observed


async def test_failed_active_scope_cannot_switch_to_a_dormant_sibling(
    settled_dependencies,
):
    invocation = Invocation(_failed_switch_graph(), input=0)
    result = await asyncio.wait_for(invocation.run(), 2)
    assert_condition_failure(result, "to-a")
    assert result.outputs == {}
    assert settled_dependencies == [((), ())]


@pytest.mark.parametrize(
    ("extra", "switch", "header_exit", "late_seed"),
    [
        (False, False, False, False),
        (False, False, True, False),
        (False, True, False, False),
        (True, False, False, False),
        (True, False, True, False),
        (True, True, False, False),
        (True, True, False, True),
    ],
)
async def test_healthy_sibling_switch_cannot_revive_failed_dependency(
    extra, switch, header_exit, late_seed, settled_dependencies
):
    called = []
    graph = _late_dependency_graph(extra, switch, called, header_exit, late_seed)
    result = await asyncio.wait_for(Invocation(graph, input=0).run(), 2)
    assert_condition_failure(result, "to-b")
    expected = [("b", 1)] if switch else []
    if late_seed:
        expected.append(("seed", 0))
    assert called == expected
    assert result.outputs == ({} if switch else {"healthy": 1})
    assert settled_dependencies == [((), ())]


@pytest.mark.parametrize(
    "policy", ["fail_fast", "continue_running_node", "continue_running_branch"]
)
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("direct", [False, True])
async def test_condition_failure_respects_policy_at_a_direct_exit(
    policy, shared, direct
):
    inputs = []
    evaluated = []

    def direct_exit(ctx):
        evaluated.append(ctx.output)
        return direct

    graph = _direct_exit_graph(shared, direct_exit, inputs)
    graph = replace(graph, failure_policy=policy)
    result = await asyncio.wait_for(Invocation(graph, input=4).run(), 2)
    assert_condition_failure(result, "fail-a")
    assert evaluated == ([4] if policy == "continue_running_branch" else [])
    if shared and policy == "continue_running_branch":
        # Record the current parent-Scope ownership for Review. The single
        # loop below covers the dependency owned by the failed Scope.
        assert inputs == ([("seed", "direct")] if direct else [("seed",)])
        assert result.outputs == {"join": 8 if direct else 4}
    else:
        assert not inputs
        assert result.outputs == {}


def _parked_sibling_graph(called):
    graph = _late_dependency_graph(True, True, called)
    return replace(
        graph,
        nodes=tuple(
            replace(
                item,
                operator=Operator("a", park, continuations={"continue": continue_a}),
            )
            if item.id == "a"
            else item
            for item in graph.nodes
        ),
    )


@pytest.mark.parametrize("restore", ["resident", "load", "from_checkpoint", "process"])
@pytest.mark.parametrize("paused", [False, True])
async def test_failed_entry_survives_stable_boundary_before_sibling_switch(
    restore, paused, tmp_path
):
    called = []
    graph = _parked_sibling_graph(called)
    invocation = Invocation(graph, input=0)
    async with asyncio.timeout(2):
        boundary = await invocation.run()
        assert boundary.state.status == "suspended"
        assert [(error.phase, error.edge_id) for error in boundary.errors] == [
            ("condition", "to-b")
        ]
        [sid] = boundary.state.suspensions
        if paused:
            assert (await invocation.pause()).state.status == "paused"
        if restore == "load":
            checkpoint = invocation.checkpoint()
            invocation.unload()
            invocation.load(checkpoint)
        elif restore == "from_checkpoint":
            invocation = Invocation.from_checkpoint(graph, invocation.checkpoint())
        elif restore == "process":
            checkpoint_path = tmp_path / "failed-entry.pickle"
            checkpoint_path.write_bytes(pickle.dumps(invocation.checkpoint()))
            invocation.unload()
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                """
import asyncio
import pickle
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from test_correctness_scheduler import Invocation, _parked_sibling_graph, assert_condition_failure

async def resume():
    called = []
    data = pickle.loads(Path(sys.argv[2]).read_bytes())
    inv = Invocation.from_checkpoint(_parked_sibling_graph(called), data)
    assert inv.id == sys.argv[3] and inv.result.state.status == sys.argv[4]
    [sid] = inv.result.state.suspensions
    async with asyncio.timeout(2):
        result = await inv.resume({sid: 1})
    assert_condition_failure(result, "to-b")
    assert result.outputs == {} and called == [("b", 1)]

asyncio.run(resume())
""",
                str(Path(__file__).parent),
                str(checkpoint_path),
                invocation.id,
                "paused" if paused else "suspended",
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, errors = await child.communicate()
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
            assert child.returncode == 0, errors.decode()
            return
        result = await invocation.resume({sid: 1})
    assert_condition_failure(result, "to-b")
    assert result.outputs == {}
    assert called == [("b", 1)]


async def test_failed_entry_releases_at_its_parent_boundary_before_independent_work():
    called = []
    graph = _late_dependency_graph(False, False, called)
    a = Operator("a", park, continuations={"continue": continue_a})

    def park_peer(value):
        return RuntimeAPI.current().suspend(request="peer", output=value)

    graph = replace(
        graph,
        nodes=(
            *(
                replace(item, operator=a) if item.id == "a" else item
                for item in graph.nodes
            ),
            node("outer"),
            Node(
                "peer",
                Operator("peer", park_peer, continuations={"continue": continue_a}),
            ),
            node("independent", advance),
            node("done"),
        ),
        edges=(
            *(
                replace(edge, source="outer") if edge.source == "start" else edge
                for edge in graph.edges
            ),
            Edge("outer-enter", "start", "outer"),
            Edge("outer-back", "end", "outer", no),
            Edge("enter-peer", "start", "peer"),
            Edge("enter-independent", "peer", "independent"),
            Edge(
                "repeat-independent",
                "independent",
                "independent",
                lambda ctx: ctx.output < 4,
            ),
            Edge(
                "leave-independent", "independent", "done", lambda ctx: ctx.output == 4
            ),
        ),
    )
    invocation = Invocation(graph, input=0)
    async with asyncio.timeout(2):
        result = await invocation.run()
        assert result.state.status == "suspended"
        sids = {info.request: sid for sid, info in result.state.suspensions.items()}
        [((name, scope), missing)] = invocation._state.loop_failed_entries.items()
        assert name == "next" and not missing
        assert [frame.loop_region_id for frame in scope] == ["outer-back", "next-back"]
        result = await invocation.resume({sids[0]: 1})
        assert result.state.status == "suspended"
        assert list(result.state.suspensions) == [sids["peer"]]
        assert not invocation._state.loop_failed_entries
        assert not invocation._state.resolutions and not invocation._state.boundaries
        result = await invocation.resume({sids["peer"]: 1})
    assert_condition_failure(result, "to-b")
    assert result.outputs == {"done": 4}
    assert not called
