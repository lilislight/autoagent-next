"""Phase 3.3 cross-package validation of Host Codec & Storage with real Agent models."""

from __future__ import annotations

import json
from typing import Any

import pytest

from autoagent.agent.context import MailboxMessage, TokenAnchor
from autoagent.agent.models import (
    AudioContent,
    ImageContent,
    LLMMessage,
    LLMReasoning,
    LLMRequest,
    LLMResponse,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    LLMUsage,
    TextContent,
    VideoContent,
)
from autoagent.agent.orchestration import (
    AgentOutput,
    AgentState,
    PendingToolApproval,
    ToolApprovalRequest,
    ToolApprovalResponse,
)
from autoagent.agent.tools import ToolDecision
from autoagent.core import (
    Invocation,
    Node,
    Operator,
    RuntimeAPI,
    Suspension,
    UserEvent,
    Workflow,
    WorkflowCompiler,
)
from autoagent.host import (
    CheckpointRecord,
    CodecError,
    DefaultCodec,
    InvocationRecord,
    MemoryStorage,
    StorageOptions,
    UserEventRecord,
    WorkflowRecord,
    should_persist_user_event,
)


def _json_roundtrip(encoded: Any) -> Any:
    return json.loads(json.dumps(encoded, allow_nan=False))


def _sample_agent_models() -> dict[str, Any]:
    """Construct realistic nested Agent payloads locally (zero network/LLM calls)."""
    tool_def = LLMToolDefinition(
        name="read_file",
        description="Read a UTF-8 text file",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    )
    tool_call = LLMToolCall(
        call_id="call_001",
        name="read_file",
        arguments='{"path": "README.md"}',
        native={"provider_id": "tc-1"},
    )
    tool_result = LLMToolResult(
        call_id="call_001",
        name="read_file",
        content=[TextContent(text="# AutoAgent\n")],
        is_error=False,
    )
    user_msg = LLMMessage(
        role="user",
        content=[
            TextContent(text="Inspect the attachment"),
            ImageContent(data="aW1hZ2U=", mime_type="image/png"),
            AudioContent(data="YXVkaW8=", mime_type="audio/wav"),
            VideoContent(data="dmlkZW8=", mime_type="video/mp4"),
        ],
    )
    reasoning = LLMReasoning(
        text="Checking README first", native={"encrypted": "opaque-token"}
    )
    assistant_msg = LLMMessage(
        role="assistant",
        content=[TextContent(text="README contains the project title.")],
    )
    usage = LLMUsage(
        input_tokens=120,
        output_tokens=45,
        total_tokens=165,
        reasoning_tokens=15,
        cache_read_tokens=60,
        cache_write_tokens=0,
    )
    request = LLMRequest(
        model="gpt-5-mini",
        instructions="Be concise.",
        input=[user_msg, reasoning, tool_call, tool_result],
        tools=[tool_def],
        temperature=0.2,
        top_p=0.95,
        max_output_tokens=1024,
        output_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        provider_options={"store": False},
    )
    response = LLMResponse(
        model="gpt-5-mini",
        output=[reasoning, tool_call, assistant_msg],
        finish_reason="stop",
        usage=usage,
        native={"id": "resp_123"},
    )
    anchor = TokenAnchor(
        fingerprint="sha256:abc123",
        input_tokens=120,
        item_count=4,
        ephemeral_tokens=10,
    )
    agent_state = AgentState(
        step=2,
        max_steps=10,
        output_repairs=0,
        last_usage=usage,
        token_anchor=anchor,
        pending_response=response,
    )
    agent_output = AgentOutput(
        response=response,
        text=response.text,
        parsed={"ok": True},
        steps=2,
        stop_reason="completed",
    )
    approval_req = ToolApprovalRequest(
        call=tool_call,
        decision=ToolDecision(action="ask", reason="Needs user confirmation"),
    )
    approval_resp = ToolApprovalResponse(approved=True, reason="looks safe")
    pending_approval = PendingToolApproval(
        call=tool_call, definition_hash="hash_read_file_v1"
    )
    mailbox_msg = MailboxMessage(
        message_id="mb-1",
        channel="user",
        sender_id="u-1",
        content=[TextContent(text="Focus on tests")],
        reply_requested=True,
        accepted_at_us=1000,
        accepted_sequence=1,
    )
    stream_delta = LLMStreamDelta(
        item_key="msg-1", kind="text", delta="Hello ", content_index=0
    )
    stream_item = LLMStreamItem(item_key="tc-1", item=tool_call)
    stream_completed = LLMStreamCompleted(response=response)

    return {
        "request": request,
        "response": response,
        "agent_state": agent_state,
        "agent_output": agent_output,
        "approval_req": approval_req,
        "approval_resp": approval_resp,
        "pending_approval": pending_approval,
        "mailbox_msg": mailbox_msg,
        "stream_delta": stream_delta,
        "stream_item": stream_item,
        "stream_completed": stream_completed,
    }


def test_agent_models_codec_json_view_trust_boundary_and_storage_roundtrip() -> None:
    samples = _sample_agent_models()
    agent_codec = DefaultCodec(trusted_modules=("autoagent.agent",))
    default_codec = DefaultCodec()

    # 1. Strict encode -> real JSON dumps/loads -> automatic decode with trusted_modules.
    encoded = agent_codec.encode(samples, strict=True)
    wire = _json_roundtrip(encoded)
    decoded = agent_codec.decode(wire)

    assert isinstance(decoded["request"], LLMRequest)
    assert decoded["request"] == samples["request"]
    assert isinstance(decoded["response"], LLMResponse)
    assert decoded["response"] == samples["response"]
    assert decoded["response"].text == "README contains the project title."
    assert len(decoded["response"].tool_calls) == 1
    assert decoded["response"].tool_calls[0].call_id == "call_001"
    assert len(decoded["response"].reasoning) == 1
    assert isinstance(decoded["agent_state"], AgentState)
    assert decoded["agent_state"] == samples["agent_state"]
    assert isinstance(decoded["agent_output"], AgentOutput)
    assert decoded["agent_output"] == samples["agent_output"]
    assert isinstance(decoded["approval_req"], ToolApprovalRequest)
    assert decoded["approval_req"] == samples["approval_req"]
    assert isinstance(decoded["approval_resp"], ToolApprovalResponse)
    assert decoded["approval_resp"] == samples["approval_resp"]
    assert isinstance(decoded["pending_approval"], PendingToolApproval)
    assert decoded["pending_approval"] == samples["pending_approval"]
    assert isinstance(decoded["mailbox_msg"], MailboxMessage)
    assert decoded["mailbox_msg"] == samples["mailbox_msg"]
    assert isinstance(decoded["stream_delta"], LLMStreamDelta)
    assert isinstance(decoded["stream_item"], LLMStreamItem)
    assert isinstance(decoded["stream_completed"], LLMStreamCompleted)

    # 2. DefaultCodec() without trusted_modules REJECTS automatic decode even though
    # autoagent.agent is loaded in sys.modules!
    with pytest.raises(CodecError, match="Untrusted type"):
        default_codec.decode(wire["response"])

    # 3. json_view works with DefaultCodec() (no trusted_modules) and exposes zero markers.
    view = default_codec.json_view(wire)
    assert "__aa__" not in json.dumps(view)
    assert view["request"]["model"] == "gpt-5-mini"
    assert len(view["request"]["input"]) == 4
    assert view["response"]["usage"]["total_tokens"] == 165
    assert view["approval_req"]["decision"]["action"] == "ask"

    # 4. Explicit as_type decodes plain json_view back into native Agent Pydantic models
    # without needing trusted_modules!
    assert (
        default_codec.decode(view["request"], as_type=LLMRequest) == samples["request"]
    )
    assert (
        default_codec.decode(view["response"], as_type=LLMResponse)
        == samples["response"]
    )
    assert (
        default_codec.decode(view["agent_state"], as_type=AgentState)
        == samples["agent_state"]
    )
    assert (
        default_codec.decode(view["agent_output"], as_type=AgentOutput)
        == samples["agent_output"]
    )


async def test_agent_models_core_checkpoint_shared_history_and_storage_end_to_end() -> (
    None
):
    """End-to-end Core Workflow using real Agent models, Checkpoint, Storage, and Events."""
    samples = _sample_agent_models()
    codec = DefaultCodec(trusted_modules=("autoagent.agent",))
    storage = MemoryStorage()

    def request_tool_approval(history: list[Any]) -> Suspension:
        history.append(samples["response"].tool_calls[0])
        return RuntimeAPI.current().suspend(
            request=samples["approval_req"],
            output={
                "history": history,
                "pending": samples["pending_approval"],
            },
        )

    def execute_after_approval(
        payload: dict[str, Any], approval: ToolApprovalResponse
    ) -> AgentOutput:
        history: list[Any] = payload["history"]
        result_item = LLMToolResult(
            call_id=payload["pending"].call.call_id,
            name=payload["pending"].call.name,
            content=[
                TextContent(text="approved: README" if approval.approved else "denied")
            ],
            is_error=not approval.approved,
        )
        history.append(result_item)
        final_resp = LLMResponse(
            model="gpt-5-mini",
            output=[LLMMessage(role="assistant", content=[TextContent(text="Done.")])],
            finish_reason="stop",
            usage=LLMUsage(input_tokens=150, output_tokens=10, total_tokens=160),
        )
        history.append(final_resp.output[0])
        return AgentOutput(
            response=final_resp,
            text=final_resp.text,
            parsed={"approved": approval.approved},
            steps=2,
            stop_reason="completed",
        )

    wf = Workflow(
        id="agent-approval-wf",
        version="1.0",
        nodes=(
            Node(
                "turn",
                Operator(
                    "tool-turn",
                    request_tool_approval,
                    continuations={"approved": execute_after_approval},
                ),
            ),
        ),
        edges=(),
    )
    ir = WorkflowCompiler().compile(wf)
    await storage.save_workflow(WorkflowRecord.from_ir(ir, created_at=100))

    # Seed shared history list in BOTH input and Context["history"] alongside AgentState.
    initial_msg = LLMMessage(role="user", content=[TextContent(text="Read README")])
    history: list[Any] = [initial_msg]
    inv = Invocation(
        ir,
        input=history,
        context={"history": history, "agent_state": samples["agent_state"]},
    )
    susp_res = await inv.run()
    assert susp_res.state.status == "suspended"
    [sid] = susp_res.state.suspensions

    # Persist InvocationRecord (with save_context=False) and UserEvents respecting persist.
    opts = StorageOptions(save_context=False)
    inv_rec = InvocationRecord.from_result(
        susp_res,
        workflow_id="agent-approval-wf",
        workflow_version="1.0",
        created_at=200,
        input=history,
        storage_options=opts,
        codec=codec,
    )
    await storage.create_invocation(inv_rec)

    # Simulate Core UserEvents: ephemeral stream delta (persist=False) vs response (persist=True).
    ephemeral_delta = UserEvent(
        inv.id, 1, 210, "agent.response.delta", samples["stream_delta"], persist=False
    )
    persisted_approval = UserEvent(
        inv.id,
        2,
        220,
        "agent.approval.requested",
        samples["approval_req"],
        persist=True,
    )
    user_records = [
        UserEventRecord.from_core(ev, codec=codec)
        for ev in (ephemeral_delta, persisted_approval)
        if should_persist_user_event(ev, opts)
    ]
    await storage.append_user_events(user_records)
    stored_ue = await storage.list_user_events(inv.id)
    assert [e.sequence for e in stored_ue] == [2]
    assert codec.decode(_json_roundtrip(stored_ue[0].data)) == samples["approval_req"]

    # Persist strictly-encoded Checkpoint through JSON dumps/loads -> MemoryStorage -> recover.
    native_cp = inv.checkpoint()
    wire_cp = _json_roundtrip(codec.encode(native_cp, strict=True))
    await storage.save_checkpoint(
        CheckpointRecord(
            checkpoint_id="cp-agent-1",
            invocation_id=inv.id,
            workflow_id="agent-approval-wf",
            workflow_version="1.0",
            status="suspended",
            checkpoint=wire_cp,
            created_at=250,
        )
    )
    loaded_cp = await storage.get_checkpoint("cp-agent-1")
    assert loaded_cp is not None
    decoded_cp = codec.decode(loaded_cp.checkpoint)
    assert (
        decoded_cp["context"]["history"]
        is decoded_cp["waiting"][sid]["output"]["history"]
    )
    assert isinstance(decoded_cp["context"]["agent_state"], AgentState)

    restored = Invocation.from_checkpoint(ir, decoded_cp)
    final_res = await restored.resume({sid: samples["approval_resp"]})
    assert final_res.state.status == "completed"

    out: AgentOutput = final_res.outputs["turn"]
    assert isinstance(out, AgentOutput)
    assert out.text == "Done."
    assert out.parsed == {"approved": True}
    # Shared history list reflects ALL 4 items (user msg, tool call, tool result, assistant msg)!
    final_history = final_res.context["history"]
    assert len(final_history) == 4
    assert isinstance(final_history[0], LLMMessage)
    assert isinstance(final_history[1], LLMToolCall)
    assert isinstance(final_history[2], LLMToolResult)
    assert isinstance(final_history[3], LLMMessage)
    assert final_history[2].content[0].text == "approved: README"
