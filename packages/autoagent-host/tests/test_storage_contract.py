"""Reusable async Storage contract test suite (Phase 3.2) and MemoryStorage verification."""

from __future__ import annotations

from typing import Any

import pytest

from autoagent.core import (
    ErrorInfo,
    Node,
    Operator,
    RuntimeEventTiming,
    SuspensionInfo,
    Workflow,
    WorkflowCompiler,
)
from autoagent.host import (
    NOT_SAVED,
    UNSET,
    CheckpointRecord,
    CheckpointSummary,
    DefaultCodec,
    InvalidCursorError,
    InvocationRecord,
    InvocationSummary,
    InvocationUpdate,
    MemoryStorage,
    Page,
    RuntimeEventRecord,
    Storage,
    StorageConflictError,
    StorageError,
    StorageNotFoundError,
    StorageOptions,
    UserEventRecord,
    WorkflowRecord,
    WorkflowSummary,
    encode_suspensions,
)


def _make_wf_record(
    workflow_id: str,
    version: str,
    *,
    created_at: int = 100,
    node_name: str = "entry",
) -> WorkflowRecord:
    wf = Workflow(
        id=workflow_id,
        version=version,
        nodes=(Node(node_name, Operator("op", lambda x: x)),),
        edges=(),
    )
    ir = WorkflowCompiler().compile(wf)
    return WorkflowRecord.from_ir(ir, created_at=created_at)


class StorageContractSuite:
    """Backend-agnostic Storage contract tests reusable by DatabaseStorage in Phase 4."""

    @pytest.fixture
    def storage(self) -> Storage:
        raise NotImplementedError

    # ------------------------------------------------------------------
    # 1. Workflows: multi-version, idempotency, conflict, isolation, pagination
    # ------------------------------------------------------------------

    async def test_workflow_save_idempotency_conflict_isolation_and_pagination(
        self, storage: Storage
    ) -> None:
        assert await storage.get_workflow("missing", "1") is None
        empty_page = await storage.list_workflows()
        assert empty_page == Page(items=[], next_cursor=None)

        wf_a1 = _make_wf_record("alpha", "1", created_at=100)
        wf_a2 = _make_wf_record("alpha", "2", created_at=200)
        wf_b1 = _make_wf_record("beta", "1", created_at=300)

        await storage.save_workflow(wf_b1)
        await storage.save_workflow(wf_a2)
        await storage.save_workflow(wf_a1)

        # Write isolation: mutating source metadata after save must not affect stored record.
        wf_a1.metadata["nodes"].append({"id": "mutated"})
        loaded = await storage.get_workflow("alpha", "1")
        assert loaded is not None
        assert len(loaded.metadata["nodes"]) == 1

        # Read isolation: mutating returned metadata must not affect subsequent reads.
        loaded.metadata["nodes"].append({"id": "read-mutated"})
        loaded_again = await storage.get_workflow("alpha", "1")
        assert loaded_again is not None
        assert len(loaded_again.metadata["nodes"]) == 1

        # Idempotent save: same (workflow_id, version) with identical structure ignores
        # created_at and preserves the original record.
        wf_a1_dup_same = _make_wf_record("alpha", "1", created_at=999)
        await storage.save_workflow(wf_a1_dup_same)
        still_orig = await storage.get_workflow("alpha", "1")
        assert still_orig is not None
        assert still_orig.created_at == 100

        # Structural conflict raises StorageConflictError without overwriting.
        wf_a1_conflict = _make_wf_record(
            "alpha", "1", created_at=500, node_name="different_node"
        )
        with pytest.raises(StorageConflictError) as exc_info:
            await storage.save_workflow(wf_a1_conflict)
        assert isinstance(exc_info.value, StorageError)
        unchanged = await storage.get_workflow("alpha", "1")
        assert unchanged is not None
        assert unchanged.metadata["entry_node_ids"] == ["entry"]

        # Ascending (workflow_id, version) cursor pagination & filtering.
        p1 = await storage.list_workflows(limit=2)
        assert [(s.workflow_id, s.version) for s in p1.items] == [
            ("alpha", "1"),
            ("alpha", "2"),
        ]
        assert all(isinstance(s, WorkflowSummary) for s in p1.items)
        assert p1.next_cursor is not None

        # Insert an earlier workflow before cursor; page 2 must not repeat page 1 items.
        await storage.save_workflow(_make_wf_record("aardvark", "1", created_at=50))
        p2 = await storage.list_workflows(limit=2, cursor=p1.next_cursor)
        assert [(s.workflow_id, s.version) for s in p2.items] == [("beta", "1")]
        assert p2.next_cursor is None

        # Filter by workflow_id.
        only_alpha = await storage.list_workflows(workflow_id="alpha")
        assert [(s.workflow_id, s.version) for s in only_alpha.items] == [
            ("alpha", "1"),
            ("alpha", "2"),
        ]

        # Wrong cursor kind raises InvalidCursorError.
        with pytest.raises(InvalidCursorError):
            await storage.list_invocations(cursor=p1.next_cursor)
        with pytest.raises(InvalidCursorError):
            await storage.list_workflows(cursor="not-valid-base64!!!")

    # ------------------------------------------------------------------
    # 2. Invocations: independent writes, 4 field states, partial update, isolation
    # ------------------------------------------------------------------

    async def test_invocation_crud_four_field_states_partial_update_and_isolation(
        self, storage: Storage
    ) -> None:
        assert await storage.get_invocation("missing") is None
        with pytest.raises(StorageNotFoundError) as nf_exc:
            await storage.update_invocation(
                "missing", InvocationUpdate(status="paused")
            )
        assert isinstance(nf_exc.value, StorageError)
        # Missing update must not implicitly create a record.
        assert await storage.get_invocation("missing") is None

        codec = DefaultCodec()

        class _Opaque:
            pass

        susps = encode_suspensions(
            [SuspensionInfo("s-1", {"ask": "ok?", "bad": _Opaque()})], codec
        )

        # Independent write without saving Workflow first.
        src_input = {"nested": [1, 2]}
        src_outputs = {"exit": ["a"]}
        rec = InvocationRecord(
            invocation_id="inv-1",
            workflow_id="wf-unregistered",
            workflow_version="1",
            status="created",
            created_at=1000,
            updated_at=1000,
            entry="start",
            storage_options=StorageOptions(save_context=False),
            input=src_input,
            outputs=src_outputs,
            context=NOT_SAVED,
            suspensions=susps,
            errors=(ErrorInfo(type="ValueError", message="warn", node_id="n1"),),
        )
        await storage.create_invocation(rec)
        # No implicit Workflow record created.
        assert await storage.get_workflow("wf-unregistered", "1") is None

        # Duplicate create_invocation conflicts even with identical record.
        with pytest.raises(StorageConflictError):
            await storage.create_invocation(rec)

        # Write & read isolation on nested mutable fields (incl. suspension request).
        src_input["nested"].append(999)
        src_outputs["exit"].append("z")
        susps[0].request["ask"] = "mutated"

        loaded = await storage.get_invocation("inv-1")
        assert loaded is not None
        assert loaded.input == {"nested": [1, 2]}
        assert loaded.outputs == {"exit": ["a"]}
        assert loaded.context is NOT_SAVED
        assert loaded.suspensions[0].request["ask"] == "ok?"
        assert loaded.suspensions[0].request["bad"]["__aa__"] == "degraded"

        loaded.input["nested"].append(777)
        loaded.suspensions[0].request["ask"] = "read-mutated"
        loaded2 = await storage.get_invocation("inv-1")
        assert loaded2 is not None
        assert loaded2.input == {"nested": [1, 2]}
        assert loaded2.suspensions[0].request["ask"] == "ok?"

        # Partial update: update status & clear suspensions without touching input/context.
        await storage.update_invocation(
            "inv-1",
            InvocationUpdate(
                status="completed",
                updated_at=2000,
                outputs={"exit": ["final"]},
                suspensions=(),
            ),
        )
        updated = await storage.get_invocation("inv-1")
        assert updated is not None
        assert updated.status == "completed"
        assert updated.created_at == 1000
        assert updated.updated_at == 2000
        assert updated.input == {"nested": [1, 2]}
        assert updated.outputs == {"exit": ["final"]}
        assert updated.context is NOT_SAVED
        assert updated.suspensions == ()
        assert len(updated.errors) == 1

        # Explicitly set None, UNSET, NOT_SAVED, and colliding string literal "NOT_SAVED".
        await storage.update_invocation(
            "inv-1",
            InvocationUpdate(input=None, outputs=UNSET, context="NOT_SAVED"),
        )
        after_states = await storage.get_invocation("inv-1")
        assert after_states is not None
        assert after_states.input is None
        assert after_states.outputs is UNSET
        assert after_states.context == "NOT_SAVED"
        assert after_states.context is not NOT_SAVED

        # All four states survive distinct records cleanly.
        for inv_id, val in (
            ("state-not-saved", NOT_SAVED),
            ("state-unset", UNSET),
            ("state-none", None),
            ("state-value", {"v": 1}),
        ):
            await storage.create_invocation(
                InvocationRecord(
                    invocation_id=inv_id,
                    workflow_id="wf",
                    workflow_version="1",
                    status="created",
                    created_at=10,
                    updated_at=10,
                    input=val,
                )
            )
        assert (await storage.get_invocation("state-not-saved")).input is NOT_SAVED  # type: ignore[union-attr]
        assert (await storage.get_invocation("state-unset")).input is UNSET  # type: ignore[union-attr]
        assert (await storage.get_invocation("state-none")).input is None  # type: ignore[union-attr]
        assert (await storage.get_invocation("state-value")).input == {"v": 1}  # type: ignore[union-attr]

        # progress_version defaults to 0, survives unspecified partial updates, updates cleanly,
        # and rejects negative or non-int values.
        assert (await storage.get_invocation("inv-1")).progress_version == 0  # type: ignore[union-attr]
        await storage.update_invocation(
            "inv-1",
            InvocationUpdate(updated_at=3000, progress_version=7),
        )
        assert (await storage.get_invocation("inv-1")).progress_version == 7  # type: ignore[union-attr]
        await storage.update_invocation("inv-1", InvocationUpdate(updated_at=4000))
        assert (await storage.get_invocation("inv-1")).progress_version == 7  # type: ignore[union-attr]

        for bad_pv in (-1, True, "1"):
            with pytest.raises(ValueError, match="progress_version"):
                await storage.create_invocation(
                    InvocationRecord(
                        invocation_id="bad-pv",
                        workflow_id="wf",
                        workflow_version="1",
                        status="created",
                        created_at=10,
                        updated_at=10,
                        progress_version=bad_pv,  # type: ignore[arg-type]
                    )
                )
            with pytest.raises(ValueError, match="progress_version"):
                await storage.update_invocation(
                    "inv-1",
                    InvocationUpdate(progress_version=bad_pv),  # type: ignore[arg-type]
                )

    async def test_invocation_pagination_tie_break_insert_and_update_stability(
        self, storage: Storage
    ) -> None:
        # Tie on created_at=200 broken by invocation_id DESC ("inv-c" before "inv-b").
        for inv_id, wf_id, status, ts in (
            ("inv-a", "wf-1", "created", 100),
            ("inv-b", "wf-1", "paused", 200),
            ("inv-c", "wf-1", "running", 200),
            ("inv-d", "wf-2", "completed", 300),
        ):
            await storage.create_invocation(
                InvocationRecord(
                    invocation_id=inv_id,
                    workflow_id=wf_id,
                    workflow_version="1",
                    status=status,  # type: ignore[arg-type]
                    created_at=ts,
                    updated_at=ts,
                )
            )

        p1 = await storage.list_invocations(limit=2)
        assert [s.invocation_id for s in p1.items] == ["inv-d", "inv-c"]
        assert all(isinstance(s, InvocationSummary) for s in p1.items)
        assert p1.next_cursor is not None

        # Insert newer record AND update an existing record's status & updated_at:
        # neither may duplicate page 1 items or shift inv-b/inv-a cursor order.
        await storage.create_invocation(
            InvocationRecord(
                invocation_id="inv-newest",
                workflow_id="wf-1",
                workflow_version="1",
                status="created",
                created_at=999,
                updated_at=999,
            )
        )
        await storage.update_invocation(
            "inv-a", InvocationUpdate(status="completed", updated_at=5000)
        )

        p2 = await storage.list_invocations(limit=2, cursor=p1.next_cursor)
        assert [s.invocation_id for s in p2.items] == ["inv-b", "inv-a"]
        assert p2.items[1].status == "completed"
        assert p2.items[1].updated_at == 5000
        assert p2.next_cursor is None

        # Filtering by workflow_id & status.
        wf1_completed = await storage.list_invocations(
            workflow_id="wf-1", status="completed"
        )
        assert [s.invocation_id for s in wf1_completed.items] == ["inv-a"]

    # ------------------------------------------------------------------
    # 3. Checkpoints: independent writes, multiple per invocation, pagination
    # ------------------------------------------------------------------

    async def test_checkpoints_multiple_isolation_conflict_and_pagination(
        self, storage: Storage
    ) -> None:
        assert await storage.get_checkpoint("missing") is None
        assert await storage.list_checkpoints("inv-x") == Page(
            items=[], next_cursor=None
        )

        # Save multiple checkpoints without creating Invocation first.
        snap = {"version": 1, "context": {"items": [1, 2]}}
        cp1 = CheckpointRecord(
            checkpoint_id="cp-1",
            invocation_id="inv-x",
            workflow_id="wf",
            workflow_version="1",
            status="paused",
            checkpoint=snap,
            created_at=100,
        )
        cp2 = CheckpointRecord(
            checkpoint_id="cp-2",
            invocation_id="inv-x",
            workflow_id="wf",
            workflow_version="1",
            status="suspended",
            checkpoint={"version": 1, "step": 2},
            created_at=200,
        )
        cp3 = CheckpointRecord(
            checkpoint_id="cp-3",
            invocation_id="inv-x",
            workflow_id="wf",
            workflow_version="1",
            status="suspended",
            checkpoint={"version": 1, "step": 3},
            created_at=200,
        )
        cp_other = CheckpointRecord(
            checkpoint_id="cp-other",
            invocation_id="inv-y",
            workflow_id="wf",
            workflow_version="1",
            status="created",
            checkpoint={"version": 1},
            created_at=999,
        )

        for cp in (cp1, cp2, cp3, cp_other):
            await storage.save_checkpoint(cp)

        # Duplicate checkpoint_id conflicts even with identical record.
        with pytest.raises(StorageConflictError):
            await storage.save_checkpoint(cp1)

        # Write & read isolation on snapshot body.
        snap["context"]["items"].append(99)
        loaded_cp1 = await storage.get_checkpoint("cp-1")
        assert loaded_cp1 is not None
        assert loaded_cp1.checkpoint["context"]["items"] == [1, 2]
        loaded_cp1.checkpoint["context"]["items"].append(88)
        loaded_cp1_again = await storage.get_checkpoint("cp-1")
        assert loaded_cp1_again is not None
        assert loaded_cp1_again.checkpoint["context"]["items"] == [1, 2]

        # (created_at, checkpoint_id) DESC pagination scoped to invocation_id.
        page1 = await storage.list_checkpoints("inv-x", limit=2)
        assert [s.checkpoint_id for s in page1.items] == ["cp-3", "cp-2"]
        assert all(isinstance(s, CheckpointSummary) for s in page1.items)
        assert page1.next_cursor is not None

        # Insert newer checkpoint mid-pagination: page 2 must not repeat cp-3/cp-2.
        await storage.save_checkpoint(
            CheckpointRecord(
                checkpoint_id="cp-newest",
                invocation_id="inv-x",
                workflow_id="wf",
                workflow_version="1",
                status="paused",
                checkpoint={"version": 1},
                created_at=500,
            )
        )
        page2 = await storage.list_checkpoints(
            "inv-x", limit=2, cursor=page1.next_cursor
        )
        assert [s.checkpoint_id for s in page2.items] == ["cp-1"]
        assert page2.next_cursor is None

        # progress_version is preserved on CheckpointRecord and projected in CheckpointSummary.
        await storage.save_checkpoint(
            CheckpointRecord(
                checkpoint_id="cp-pv-4",
                invocation_id="inv-x",
                workflow_id="wf",
                workflow_version="1",
                status="paused",
                checkpoint={"version": 1},
                created_at=600,
                progress_version=4,
            )
        )
        loaded_pv = await storage.get_checkpoint("cp-pv-4")
        assert loaded_pv is not None and loaded_pv.progress_version == 4
        summaries_pv = await storage.list_checkpoints("inv-x", limit=10)
        assert summaries_pv.items[0].checkpoint_id == "cp-pv-4"
        assert summaries_pv.items[0].progress_version == 4
        assert summaries_pv.items[-1].progress_version == 0

        for bad_pv in (-1, False, "2"):
            with pytest.raises(ValueError, match="progress_version"):
                await storage.save_checkpoint(
                    CheckpointRecord(
                        checkpoint_id="cp-bad-pv",
                        invocation_id="inv-x",
                        workflow_id="wf",
                        workflow_version="1",
                        status="paused",
                        checkpoint={"version": 1},
                        created_at=700,
                        progress_version=bad_pv,  # type: ignore[arg-type]
                    )
                )

    # ------------------------------------------------------------------
    # 4. Events: independent channels, holes, range windows, cross-inv atomicity
    # ------------------------------------------------------------------

    async def test_events_channels_holes_windows_isolation_and_batch_atomicity(
        self, storage: Storage
    ) -> None:
        # Empty append is a no-op; missing invocation returns empty list.
        await storage.append_runtime_events([])
        await storage.append_user_events([])
        assert await storage.list_runtime_events("inv-1") == []
        assert await storage.list_user_events("inv-1") == []

        # Independent writes without prior Invocation; same sequence across channels
        # and across different invocations is legal.
        rt_payload: dict[str, Any] = {"tags": ["a"]}
        rt_data: dict[str, Any] = {"vals": [1]}
        rt_timing = RuntimeEventTiming(
            elapsed_ns=100,
            conditions={"e1": RuntimeEventTiming(elapsed_ns=20)},
        )
        await storage.append_runtime_events(
            [
                RuntimeEventRecord(
                    invocation_id="inv-1",
                    sequence=5,
                    event_type="NodeCompleted",
                    timestamp=500,
                    timing=rt_timing,
                    payload=rt_payload,
                    has_data=True,
                    data=rt_data,
                ),
                RuntimeEventRecord(
                    invocation_id="inv-1",
                    sequence=1,
                    event_type="InvocationCreated",
                    timestamp=100,
                    has_data=False,
                    data=None,
                ),
                RuntimeEventRecord(
                    invocation_id="inv-1",
                    sequence=3,
                    event_type="OutputBound",
                    timestamp=300,
                    has_data=True,
                    data=None,
                ),
                RuntimeEventRecord(
                    invocation_id="inv-2",
                    sequence=1,
                    event_type="InvocationCreated",
                    timestamp=150,
                ),
            ]
        )

        # Write & read isolation for runtime events.
        rt_payload["tags"].append("mutated")
        rt_data["vals"].append(999)
        rt_list = await storage.list_runtime_events("inv-1")
        assert [e.sequence for e in rt_list] == [1, 3, 5]
        assert rt_list[0].has_data is False and rt_list[0].data is None
        assert rt_list[1].has_data is True and rt_list[1].data is None
        assert rt_list[2].payload == {"tags": ["a"]}
        assert rt_list[2].data == {"vals": [1]}
        assert rt_list[2].timing == rt_timing

        rt_list[2].payload["tags"].append("read-mutated")
        rt_list[2].data["vals"].append(888)
        rt_list_again = await storage.list_runtime_events("inv-1")
        assert rt_list_again[2].payload == {"tags": ["a"]}
        assert rt_list_again[2].data == {"vals": [1]}

        # User channel can reuse the exact same (invocation_id, sequence) keys.
        ue_data = {"chunks": ["hi"]}
        await storage.append_user_events(
            [
                UserEventRecord("inv-1", 1, 100, "msg", ue_data, persist=True),
                UserEventRecord("inv-1", 5, 500, "msg", {"ok": True}, persist=False),
            ]
        )
        ue_data["chunks"].append("mutated")
        ue_list = await storage.list_user_events("inv-1")
        assert [e.sequence for e in ue_list] == [1, 5]
        assert ue_list[0].data == {"chunks": ["hi"]}
        assert ue_list[0].persist is True
        assert ue_list[1].persist is False

        # Cross-invocation batch atomicity: intra-batch duplicate rolls back ALL items.
        with pytest.raises(StorageConflictError):
            await storage.append_runtime_events(
                [
                    RuntimeEventRecord("inv-3", 1, "InvocationCreated", 10),
                    RuntimeEventRecord("inv-2", 9, "NodeStarted", 20),
                    RuntimeEventRecord("inv-2", 9, "NodeCompleted", 30),
                ]
            )
        assert await storage.list_runtime_events("inv-3") == []
        assert [e.sequence for e in await storage.list_runtime_events("inv-2")] == [1]

        # Cross-invocation batch atomicity: conflict with stored event rolls back ALL items.
        with pytest.raises(StorageConflictError):
            await storage.append_user_events(
                [
                    UserEventRecord("inv-3", 1, 10, "a", None),
                    UserEventRecord("inv-1", 2, 20, "b", None),
                    UserEventRecord("inv-1", 1, 30, "dup-with-stored", None),
                ]
            )
        assert await storage.list_user_events("inv-3") == []
        assert [e.sequence for e in await storage.list_user_events("inv-1")] == [1, 5]

        # Exact sequence windowing semantics (matching PHASE3.md §2.3 examples).
        await storage.append_user_events(
            [
                UserEventRecord("win", seq, seq * 10, "tick", seq)
                for seq in range(1, 601)
            ]
        )
        # Both bounds: strictly > 100 and < 500, first 50 -> 101..150 ascending.
        both_bounds = await storage.list_user_events(
            "win", after_sequence=100, before_sequence=500, limit=50
        )
        assert [e.sequence for e in both_bounds] == list(range(101, 151))

        # Only upper bound: strictly < 500, LAST 50 -> 450..499 ascending.
        only_before = await storage.list_user_events(
            "win", before_sequence=500, limit=50
        )
        assert [e.sequence for e in only_before] == list(range(450, 500))

        # Only lower bound: strictly > 580, first 50 -> 581..600 ascending.
        only_after = await storage.list_user_events("win", after_sequence=580, limit=50)
        assert [e.sequence for e in only_after] == list(range(581, 601))

        # Sequence holes with upper bound only: take last N strictly below upper bound.
        await storage.append_runtime_events(
            [
                RuntimeEventRecord("holes", seq, "NodeStarted", seq)
                for seq in (2, 7, 15, 21, 40)
            ]
        )
        hole_before = await storage.list_runtime_events(
            "holes", before_sequence=21, limit=2
        )
        assert [e.sequence for e in hole_before] == [7, 15]
        hole_both = await storage.list_runtime_events(
            "holes", after_sequence=2, before_sequence=40, limit=2
        )
        assert [e.sequence for e in hole_both] == [7, 15]


class TestMemoryStorageContract(StorageContractSuite):
    """Run the full Storage contract suite against MemoryStorage."""

    @pytest.fixture
    def storage(self) -> Storage:
        return MemoryStorage()
