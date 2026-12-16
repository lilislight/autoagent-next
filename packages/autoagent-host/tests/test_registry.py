"""Registration, compilation reuse, multi-version identity, failure isolation, and Core parity tests."""

from __future__ import annotations

import pytest

from autoagent.core import (
    ContractError,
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
    RegisteredWorkflow,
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


async def test_register_workflow_compiles_once_and_shares_executable_ir() -> None:
    registry = WorkflowRegistry()
    workflow = _linear_workflow("math", version="1")

    registered = registry.register(workflow)
    assert isinstance(registered, RegisteredWorkflow)
    assert (registered.workflow_id, registered.version) == ("math", "1")
    assert isinstance(registered.ir, WorkflowIR)
    assert registry.get_ir("math", "1") is registered.ir
    assert registry.find_ir("math", "1") is registered.ir
    assert registry.is_registered("math", "1") is True
    assert ("math", "1") in registry
    assert len(registry) == 1

    # Shared executable IR drives multiple independent Core Invocations identically.
    first = await Invocation(registry.get_ir("math", "1"), input=5).run()
    second = await Invocation(registry.get_ir("math", "1"), input=10).run()
    direct = await Invocation(workflow, input=5).run()
    assert first.outputs == {"finish": 11}
    assert first.outputs == direct.outputs
    assert second.outputs == {"finish": 21}


def test_register_ir_reuses_instance_without_recompiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compiled = WorkflowCompiler().compile(_linear_workflow("precompiled", version="2"))
    registry = WorkflowRegistry()

    def _forbid_compile(_self: WorkflowCompiler, _wf: Workflow) -> WorkflowIR:
        raise AssertionError(
            "WorkflowCompiler.compile must not be called for WorkflowIR"
        )

    monkeypatch.setattr(WorkflowCompiler, "compile", _forbid_compile)

    registered = registry.register(compiled)
    assert registered.ir is compiled
    assert registry.get_ir("precompiled", "2") is compiled
    assert registered.metadata.workflow_id == "precompiled"
    assert registered.metadata.version == "2"


async def test_multiple_versions_coexist_without_latest_inference() -> None:
    wf_v1 = _linear_workflow("pipeline", version="1", operator=DOUBLE)
    wf_v2 = _linear_workflow("pipeline", version="2.0-beta+exp", operator=INC)
    other_v1 = _linear_workflow("other", version="1", operator=INC)

    registry = WorkflowRegistry((wf_v1,))
    registry.register(wf_v2)
    registry.register(other_v1)

    assert len(registry) == 3
    assert registry.list_versions("pipeline") == ("1", "2.0-beta+exp")
    assert registry.list_versions("other") == ("1",)
    assert registry.list_versions("missing") == ()

    summaries = registry.list_registered()
    assert [(item.workflow_id, item.version) for item in summaries] == [
        ("pipeline", "1"),
        ("pipeline", "2.0-beta+exp"),
        ("other", "1"),
    ]
    assert all(item.runnable is True for item in summaries)

    pipeline_summaries = registry.list_registered(workflow_id="pipeline")
    assert [(item.workflow_id, item.version) for item in pipeline_summaries] == [
        ("pipeline", "1"),
        ("pipeline", "2.0-beta+exp"),
    ]

    res_v1 = await Invocation(registry.get_ir("pipeline", "1"), input=4).run()
    res_v2 = await Invocation(
        registry.get_ir("pipeline", "2.0-beta+exp"), input=4
    ).run()
    assert res_v1.outputs == {"finish": 9}
    assert res_v2.outputs == {"finish": 6}

    # Unregistered version raises WorkflowNotFoundError even when other versions exist.
    with pytest.raises(WorkflowNotFoundError) as exc_info:
        registry.get_ir("pipeline", "latest")
    assert exc_info.value.workflow_id == "pipeline"
    assert exc_info.value.version == "latest"
    assert isinstance(exc_info.value, HostError)
    assert isinstance(exc_info.value, LookupError)
    assert registry.find_ir("pipeline", "latest") is None
    assert registry.is_registered("pipeline", "latest") is False
    assert ("pipeline", "latest") not in registry


def test_duplicate_registration_raises_and_preserves_original_entry() -> None:
    wf_original = _linear_workflow("dup", version="1", operator=DOUBLE)
    wf_replacement = _linear_workflow("dup", version="1", operator=INC)
    ir_replacement = WorkflowCompiler().compile(wf_replacement)

    registry = WorkflowRegistry()
    original_entry = registry.register(wf_original)

    with pytest.raises(WorkflowAlreadyRegisteredError) as wf_exc:
        registry.register(wf_replacement)
    assert (wf_exc.value.workflow_id, wf_exc.value.version) == ("dup", "1")
    assert isinstance(wf_exc.value, HostError)

    with pytest.raises(WorkflowAlreadyRegisteredError):
        registry.register(ir_replacement)

    with pytest.raises(WorkflowAlreadyRegisteredError):
        registry.register(original_entry.ir)

    # Original IR and metadata remain completely intact.
    assert len(registry) == 1
    assert registry.get_ir("dup", "1") is original_entry.ir
    assert registry.get_node_definition("dup", "1", "start").operator_id == "double"


def test_registry_exposes_no_unregister_replace_or_revision_apis() -> None:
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


def test_compile_and_extraction_failures_leave_no_partial_registration() -> None:
    registry = WorkflowRegistry([_linear_workflow("healthy", version="1")])

    # 1. Invalid argument type.
    with pytest.raises(TypeError):
        registry.register("not-a-workflow")  # type: ignore[arg-type]

    # 2. Core compile errors preserve WorkflowCompileError & code.
    unreachable = Workflow(
        id="unreachable",
        nodes=(Node("entry", DOUBLE), Node("island", INC)),
        edges=(Edge("island_loop", "island", "island"),),
        version="1",
    )
    with pytest.raises(WorkflowCompileError) as unreachable_exc:
        registry.register(unreachable)
    assert unreachable_exc.value.code == "WORKFLOW_UNREACHABLE_NODE"
    assert not registry.is_registered("unreachable", "1")

    cyclic = Workflow(
        id="cyclic",
        nodes=(Node("a", DOUBLE),),
        edges=(Edge("self", "a", "a"),),
        version="1",
    )
    with pytest.raises(WorkflowCompileError) as compile_exc:
        registry.register(cyclic)
    assert compile_exc.value.code == "WORKFLOW_WITHOUT_ENTRY"
    assert not registry.is_registered("cyclic", "1")

    # 3. Manually forged WorkflowIR failing metadata extraction leaves nothing behind.
    node_def = Node("n", DOUBLE)
    mismatched_node_ir = NodeIR(
        definition=node_def,
        contract=OperatorContract(input=None, output=int),  # zero-arg contract
        unit_output_type=int,
        output_type=int,
        entry=HandlerIR(_double, is_async=False, stream_kind=None, inputs=(int,)),
        continuations={},
    )
    forged_ir = WorkflowIR(
        workflow_id="forged",
        nodes=(mismatched_node_ir,),
        edges=(),
        entry_node_ids=("n",),
        exit_node_ids=("n",),
        version="1",
    )
    with pytest.raises(ContractError):
        registry.register(forged_ir)
    assert not registry.is_registered("forged", "1")

    empty_version_ir = WorkflowIR(
        workflow_id="empty-ver",
        nodes=(
            NodeIR(
                definition=node_def,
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
    assert not registry.is_registered("empty-ver", "   ")

    # Registry still contains only the initial healthy workflow, and fixed "cyclic" can now register.
    assert len(registry) == 1
    assert registry.is_registered("healthy", "1")
    fixed_cyclic = _linear_workflow("cyclic", version="1")
    registry.register(fixed_cyclic)
    assert registry.is_registered("cyclic", "1")


def test_metadata_extraction_error_after_compile_leaves_no_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoagent.host.registry as registry_mod

    registry = WorkflowRegistry()
    wf = _linear_workflow("atomic-check", version="1")

    def _boom(_ir: WorkflowIR) -> None:
        raise RuntimeError("simulated metadata failure")

    monkeypatch.setattr(registry_mod, "extract_workflow_metadata", _boom)
    with pytest.raises(RuntimeError, match="simulated metadata failure"):
        registry.register(wf)

    assert len(registry) == 0
    assert not registry.is_registered("atomic-check", "1")
    assert registry.find_ir("atomic-check", "1") is None


def test_subworkflow_is_not_automatically_registered() -> None:
    child = _linear_workflow("child-wf", version="3")
    parent = Workflow(
        id="parent-wf",
        nodes=(Node("pre", INC), SubWorkflow("embedded", child)),
        edges=(Edge("e", "pre", "embedded"),),
        version="1",
    )
    registry = WorkflowRegistry()
    registry.register(parent)

    assert registry.is_registered("parent-wf", "1") is True
    assert registry.is_registered("child-wf", "3") is False
    assert len(registry) == 1


def test_key_type_validation_and_contains_behavior() -> None:
    registry = WorkflowRegistry([_linear_workflow("wf", version="1")])

    assert ("wf", "1") in registry
    assert ("wf",) not in registry  # type: ignore[comparison-overlap]
    assert ("wf", 1) not in registry  # type: ignore[comparison-overlap]
    assert "wf:1" not in registry  # type: ignore[comparison-overlap]

    with pytest.raises(TypeError):
        registry.is_registered("wf", 1)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        registry.get_ir(123, "1")  # type: ignore[arg-type]
