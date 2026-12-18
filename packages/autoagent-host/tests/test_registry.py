"""Registry registration, compilation reuse, versioning, failure isolation, and Core execution tests."""

from __future__ import annotations

import pytest

from autoagent.core import (
    Edge,
    Invocation,
    Node,
    Operator,
    OperatorContract,
    SubWorkflow,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
    WorkflowIR,
)
from autoagent.core.compiler.ir import HandlerIR, NodeIR
from autoagent.host import (
    HostError,
    WorkflowAlreadyRegisteredError,
    WorkflowNotFoundError,
    WorkflowRegistry,
)


def _double(value: int) -> int:
    return value * 2


def _increment(value: int) -> int:
    return value + 1


DOUBLE = Operator("double", _double)
INC = Operator("inc", _increment)


def _linear_workflow(
    workflow_id: str = "calc",
    *,
    version: str = "1",
    operator: Operator = DOUBLE,
) -> Workflow:
    return Workflow(
        id=workflow_id,
        nodes=(Node("start", operator), Node("finish", INC)),
        edges=(Edge("e1", "start", "finish"),),
        version=version,
    )


async def test_register_workflow_compiles_once_and_runs_with_core_invocation() -> None:
    registry = WorkflowRegistry()
    workflow = _linear_workflow("math", version="1")

    ir = registry.register(workflow)
    assert isinstance(ir, WorkflowIR)
    assert registry.get_ir("math", "1") is ir
    assert len(registry) == 1

    first = await Invocation(registry.get_ir("math", "1"), input=5).run()
    second = await Invocation(registry.get_ir("math", "1"), input=10).run()
    direct = await Invocation(workflow, input=5).run()
    assert first.outputs == {"finish": 11}
    assert first.outputs == direct.outputs
    assert second.outputs == {"finish": 21}


def test_register_ir_reuses_exact_instance_without_recompiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compiled = WorkflowCompiler().compile(_linear_workflow("precompiled", version="2"))
    registry = WorkflowRegistry()

    def _forbid_compile(_self: WorkflowCompiler, _wf: Workflow) -> WorkflowIR:
        raise AssertionError(
            "WorkflowCompiler.compile must not be called for WorkflowIR"
        )

    monkeypatch.setattr(WorkflowCompiler, "compile", _forbid_compile)

    returned = registry.register(compiled)
    assert returned is compiled
    assert registry.get_ir("precompiled", "2") is compiled
    meta = registry.get_metadata("precompiled", "2")
    assert (meta["workflow_id"], meta["version"]) == ("precompiled", "2")


async def test_multiple_versions_coexist_without_latest_inference() -> None:
    wf_v1 = _linear_workflow("pipeline", version="1", operator=DOUBLE)
    wf_v2 = _linear_workflow("pipeline", version="2.0-beta+exp", operator=INC)
    other_v1 = _linear_workflow("other", version="1", operator=INC)

    registry = WorkflowRegistry((wf_v1,))
    registry.register(wf_v2)
    registry.register(other_v1)

    assert len(registry) == 3
    listed = registry.list_registered()
    assert [(item["workflow_id"], item["version"]) for item in listed] == [
        ("pipeline", "1"),
        ("pipeline", "2.0-beta+exp"),
        ("other", "1"),
    ]
    assert all(item["runnable"] is True for item in listed)

    res_v1 = await Invocation(registry.get_ir("pipeline", "1"), input=4).run()
    res_v2 = await Invocation(
        registry.get_ir("pipeline", "2.0-beta+exp"), input=4
    ).run()
    assert res_v1.outputs == {"finish": 9}
    assert res_v2.outputs == {"finish": 6}

    with pytest.raises(WorkflowNotFoundError) as exc_info:
        registry.get_ir("pipeline", "latest")
    assert (exc_info.value.workflow_id, exc_info.value.version) == (
        "pipeline",
        "latest",
    )
    assert isinstance(exc_info.value, HostError)
    assert isinstance(exc_info.value, LookupError)


def test_duplicate_registration_raises_and_preserves_original_entry() -> None:
    wf_original = _linear_workflow("dup", version="1", operator=DOUBLE)
    wf_other = _linear_workflow("dup", version="1", operator=INC)
    ir_other = WorkflowCompiler().compile(wf_other)

    registry = WorkflowRegistry()
    original_ir = registry.register(wf_original)

    with pytest.raises(WorkflowAlreadyRegisteredError) as wf_exc:
        registry.register(wf_other)
    assert (wf_exc.value.workflow_id, wf_exc.value.version) == ("dup", "1")
    assert isinstance(wf_exc.value, HostError)

    with pytest.raises(WorkflowAlreadyRegisteredError):
        registry.register(ir_other)

    with pytest.raises(WorkflowAlreadyRegisteredError):
        registry.register(original_ir)

    assert len(registry) == 1
    assert registry.get_ir("dup", "1") is original_ir
    assert (
        registry.get_definition("dup", "1", "node", "start")["operator_id"] == "double"
    )


def test_registry_has_no_unregister_replace_or_latest_apis() -> None:
    registry = WorkflowRegistry()
    for forbidden in (
        "unregister",
        "remove",
        "delete",
        "clear",
        "replace",
        "get_latest",
    ):
        assert not hasattr(registry, forbidden)


def test_compile_and_extraction_failures_leave_no_partial_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoagent.host.registry as registry_mod

    registry = WorkflowRegistry([_linear_workflow("healthy", version="1")])

    with pytest.raises(TypeError):
        registry.register("not-a-workflow")  # type: ignore[arg-type]

    unreachable = Workflow(
        id="unreachable",
        nodes=(Node("entry", DOUBLE), Node("island", INC)),
        edges=(Edge("island_loop", "island", "island"),),
        version="1",
    )
    with pytest.raises(WorkflowCompileError) as exc_info:
        registry.register(unreachable)
    assert exc_info.value.code == "WORKFLOW_UNREACHABLE_NODE"
    with pytest.raises(WorkflowNotFoundError):
        registry.get_ir("unreachable", "1")

    empty_version_ir = WorkflowIR(
        workflow_id="empty-ver",
        nodes=(
            NodeIR(
                definition=Node("n", DOUBLE),
                contract=OperatorContract(input=int, output=int),
                unit_output_type=int,
                output_type=int,
                entry=HandlerIR(
                    _double, is_async=False, stream_kind=None, inputs=(int,)
                ),
                continuations={},
            ),
        ),
        edges=(),
        entry_node_ids=("n",),
        exit_node_ids=("n",),
        version="   ",
    )
    with pytest.raises(ValueError, match="version"):
        registry.register(empty_version_ir)

    # Simulated failure after compile during metadata extraction leaves no partial entry.
    real_extract = registry_mod.extract_workflow_metadata

    def _boom(_ir: WorkflowIR) -> dict[str, object]:
        raise RuntimeError("extraction boom")

    monkeypatch.setattr(registry_mod, "extract_workflow_metadata", _boom)
    with pytest.raises(RuntimeError, match="extraction boom"):
        registry.register(_linear_workflow("atomic", version="1"))
    monkeypatch.setattr(registry_mod, "extract_workflow_metadata", real_extract)

    with pytest.raises(WorkflowNotFoundError):
        registry.get_ir("atomic", "1")

    assert len(registry) == 1
    # Fixing and registering previously failed identity works cleanly.
    registry.register(_linear_workflow("unreachable", version="1"))
    assert len(registry) == 2


def test_subworkflow_is_not_automatically_registered() -> None:
    child = _linear_workflow("child-wf", version="3")
    parent = Workflow(
        id="parent-wf",
        nodes=(Node("pre", INC), SubWorkflow("embedded", child)),
        edges=(Edge("e", "pre", "embedded"),),
        version="1",
    )
    registry = WorkflowRegistry([parent])

    assert len(registry) == 1
    assert registry.get_ir("parent-wf", "1").workflow_id == "parent-wf"
    with pytest.raises(WorkflowNotFoundError):
        registry.get_ir("child-wf", "3")
