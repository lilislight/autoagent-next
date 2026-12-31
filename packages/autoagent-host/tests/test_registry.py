"""Workflow registration, compilation reuse, versioning, failure isolation, and Host execution tests."""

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
    Host,
    HostError,
    WorkflowAlreadyRegisteredError,
    WorkflowInfo,
    WorkflowNotFoundError,
    get_definition,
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


async def test_register_workflow_compiles_once_and_runs_via_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compile_calls = 0
    real_compile = WorkflowCompiler.compile

    def _counting_compile(self: WorkflowCompiler, wf: Workflow) -> WorkflowIR:
        nonlocal compile_calls
        compile_calls += 1
        return real_compile(self, wf)

    monkeypatch.setattr(WorkflowCompiler, "compile", _counting_compile)

    workflow = _linear_workflow("math", version="1")
    async with Host() as host:
        assert await host.register(workflow) is None
        assert compile_calls == 1

        page = await host.list_workflows()
        assert len(page.items) == 1
        assert isinstance(page.items[0], WorkflowInfo)
        assert (
            page.items[0].workflow_id,
            page.items[0].version,
            page.items[0].runnable,
        ) == (
            "math",
            "1",
            True,
        )

        inv1 = await host.create_invocation("math", version="1", input=5)
        inv2 = await host.create_invocation("math", version="1", input=10)
        first = await host.run(inv1)
        second = await host.run(inv2)
        assert compile_calls == 1

    direct = await Invocation(workflow, input=5).run()
    assert first.outputs == {"finish": 11}
    assert first.outputs == direct.outputs
    assert second.outputs == {"finish": 21}


async def test_register_ir_reuses_exact_instance_without_recompiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compiled = WorkflowCompiler().compile(_linear_workflow("precompiled", version="2"))

    def _forbid_compile(_self: WorkflowCompiler, _wf: Workflow) -> WorkflowIR:
        raise AssertionError(
            "WorkflowCompiler.compile must not be called for WorkflowIR"
        )

    monkeypatch.setattr(WorkflowCompiler, "compile", _forbid_compile)

    async with Host() as host:
        assert await host.register(compiled) is None
        assert host._registry.resolve_ir("precompiled", "2")[0] is compiled
        meta = await host.get_workflow_metadata("precompiled", "2")
        assert (meta["workflow_id"], meta["version"]) == ("precompiled", "2")

        inv_id = await host.create_invocation("precompiled", version="2", input=3)
        res = await host.run(inv_id)
        assert res.outputs == {"finish": 7}


async def test_multiple_versions_coexist_without_latest_inference() -> None:
    wf_v1 = _linear_workflow("pipeline", version="1", operator=DOUBLE)
    wf_v2 = _linear_workflow("pipeline", version="2.0-beta+exp", operator=INC)
    other_v1 = _linear_workflow("other", version="1", operator=INC)

    async with Host((wf_v1,)) as host:
        await host.register(wf_v2)
        await host.register(other_v1)

        listed = (await host.list_workflows()).items
        assert [(item.workflow_id, item.version) for item in listed] == [
            ("other", "1"),
            ("pipeline", "1"),
            ("pipeline", "2.0-beta+exp"),
        ]
        assert all(item.runnable is True for item in listed)

        res_v1 = await host.run(
            await host.create_invocation("pipeline", version="1", input=4)
        )
        res_v2 = await host.run(
            await host.create_invocation("pipeline", version="2.0-beta+exp", input=4)
        )
        assert res_v1.outputs == {"finish": 9}
        assert res_v2.outputs == {"finish": 6}

        with pytest.raises(WorkflowNotFoundError) as exc_info:
            await host.get_workflow_metadata("pipeline", "latest")
        assert (exc_info.value.workflow_id, exc_info.value.version) == (
            "pipeline",
            "latest",
        )
        assert isinstance(exc_info.value, HostError)
        assert isinstance(exc_info.value, LookupError)

        with pytest.raises(WorkflowNotFoundError):
            await host.create_invocation("pipeline", version="latest", input=4)


async def test_duplicate_registration_raises_and_preserves_original_entry() -> None:
    wf_original = _linear_workflow("dup", version="1", operator=DOUBLE)
    wf_other = _linear_workflow("dup", version="1", operator=INC)
    ir_original = WorkflowCompiler().compile(wf_original)
    ir_other = WorkflowCompiler().compile(wf_other)

    async with Host() as host:
        assert await host.register(wf_original) is None

        with pytest.raises(WorkflowAlreadyRegisteredError) as wf_exc:
            await host.register(wf_other)
        assert (wf_exc.value.workflow_id, wf_exc.value.version) == ("dup", "1")
        assert isinstance(wf_exc.value, HostError)

        with pytest.raises(WorkflowAlreadyRegisteredError):
            await host.register(ir_other)

        with pytest.raises(WorkflowAlreadyRegisteredError):
            await host.register(ir_original)

        assert len((await host.list_workflows()).items) == 1
        meta = await host.get_workflow_metadata("dup", "1")
        assert get_definition(meta, "node", "start")["operator_id"] == "double"
        res = await host.run(await host.create_invocation("dup", version="1", input=4))
        assert res.outputs == {"finish": 9}


def test_host_has_no_unregister_replace_latest_or_component_leak_apis() -> None:
    host = Host()
    for forbidden in (
        "unregister",
        "remove",
        "delete",
        "clear",
        "replace",
        "get_latest",
        "get_workflow",
        "get_workflow_ir",
        "registry",
        "storage",
        "codec",
        "history",
        "encode",
        "decode",
        "json_view",
    ):
        assert not hasattr(host, forbidden)


async def test_compile_and_extraction_failures_leave_no_partial_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoagent.host.registry as registry_mod

    async with Host([_linear_workflow("healthy", version="1")]) as host:
        with pytest.raises(TypeError):
            await host.register("not-a-workflow")  # type: ignore[arg-type]

        unreachable = Workflow(
            id="unreachable",
            nodes=(Node("entry", DOUBLE), Node("island", INC)),
            edges=(Edge("island_loop", "island", "island"),),
            version="1",
        )
        with pytest.raises(WorkflowCompileError) as exc_info:
            await host.register(unreachable)
        assert exc_info.value.code == "WORKFLOW_UNREACHABLE_NODE"
        with pytest.raises(WorkflowNotFoundError):
            await host.get_workflow_metadata("unreachable", "1")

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
            await host.register(empty_version_ir)

        # Simulated failure after compile during metadata extraction leaves no partial entry.
        real_extract = registry_mod.extract_workflow_metadata

        def _boom(_ir: WorkflowIR) -> dict[str, object]:
            raise RuntimeError("extraction boom")

        monkeypatch.setattr(registry_mod, "extract_workflow_metadata", _boom)
        with pytest.raises(RuntimeError, match="extraction boom"):
            await host.register(_linear_workflow("atomic", version="1"))
        monkeypatch.setattr(registry_mod, "extract_workflow_metadata", real_extract)

        with pytest.raises(WorkflowNotFoundError):
            await host.get_workflow_metadata("atomic", "1")
        with pytest.raises(WorkflowNotFoundError):
            await host.create_invocation("atomic", version="1", input=1)

        assert len((await host.list_workflows()).items) == 1
        # Fixing and registering previously failed identity works cleanly.
        await host.register(_linear_workflow("unreachable", version="1"))
        assert len((await host.list_workflows()).items) == 2


async def test_subworkflow_is_not_automatically_registered() -> None:
    child = _linear_workflow("child-wf", version="3")
    parent = Workflow(
        id="parent-wf",
        nodes=(Node("pre", INC), SubWorkflow("embedded", child)),
        edges=(Edge("e", "pre", "embedded"),),
        version="1",
    )
    async with Host([parent]) as host:
        assert [
            (w.workflow_id, w.version) for w in (await host.list_workflows()).items
        ] == [("parent-wf", "1")]
        assert (await host.get_workflow_metadata("parent-wf", "1"))[
            "workflow_id"
        ] == "parent-wf"
        with pytest.raises(WorkflowNotFoundError):
            await host.get_workflow_metadata("child-wf", "3")
        with pytest.raises(WorkflowNotFoundError):
            await host.create_invocation("child-wf", version="3", input=1)
