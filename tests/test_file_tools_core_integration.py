"""Cross-package integration tests for FileTools, Providers (multimodal), and Core UserEvents."""

import asyncio
import json
import queue
import struct
import zlib
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import httpx
import pytest

from autoagent.agent.builtins import FileChange, FileTools
from autoagent.agent.models import (
    ImageContent,
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMToolCall,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.providers import HTTPLLMProvider
from autoagent.agent.providers.adapters import ChatCompletionsAdapter, ResponsesAdapter
from autoagent.agent.tools import ToolSet
from autoagent.core import (
    AggregationContext,
    ContextPatch,
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RuntimeEvent,
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
)


def _make_png() -> bytes:
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\xff\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


class _RecordingSink:
    runtime_level = "standard"
    runtime_event_enabled = False
    user_event_enabled = True

    def __init__(self) -> None:
        self.user_events: list[UserEvent] = []

    def append_runtime_event(self, event: RuntimeEvent) -> None:
        pass

    def append_user_event(self, event: UserEvent) -> None:
        self.user_events.append(event)


async def test_png_file_tools_to_responses_and_chat_completions_adapters(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    png_bytes = _make_png()
    (ws / "diagram.png").write_bytes(png_bytes)

    files = FileTools(ws)
    tool_res = await files.read_file.ainvoke(
        LLMToolCall(
            call_id="call_png_1",
            name="read_file",
            arguments='{"path": "diagram.png"}',
        )
    )
    assert not tool_res.is_error
    assert len(tool_res.content) == 2
    assert isinstance(tool_res.content[0], TextContent)
    assert isinstance(tool_res.content[1], ImageContent)
    img_b64 = tool_res.content[1].data

    captured_responses: list[dict[str, Any]] = []
    captured_chat: list[dict[str, Any]] = []

    def responses_server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured_responses.append(body)
        return httpx.Response(
            200,
            json={
                "id": "resp_img_1",
                "status": "completed",
                "model": body["model"],
                "output": [
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Saw the PNG."}],
                    }
                ],
            },
        )

    def chat_server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured_chat.append(body)
        return httpx.Response(
            200,
            json={
                "id": "cmpl_img_1",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Image cannot be viewed on Chat Completions.",
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    req = LLMRequest(
        model="gpt-4.1",
        input=[
            LLMMessage(role="user", content=[TextContent(text="Inspect diagram.png")]),
            LLMToolCall(
                call_id="call_png_1",
                name="read_file",
                arguments='{"path": "diagram.png"}',
            ),
            tool_res,
        ],
    )

    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(responses_server),
    ) as resp_client:
        resp_provider = HTTPLLMProvider(ResponsesAdapter(), client=resp_client)
        r_resp = await resp_provider.ainvoke(req)
        assert r_resp.text == "Saw the PNG."

    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(chat_server),
    ) as chat_client:
        chat_provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=chat_client)
        r_chat = await chat_provider.ainvoke(req)
        assert "Chat Completions" in r_chat.text

    # ResponsesAdapter sends structured input_text + input_image array.
    fn_out = captured_responses[0]["input"][-1]
    assert fn_out == {
        "type": "function_call_output",
        "call_id": "call_png_1",
        "output": [
            {
                "type": "input_text",
                "text": f"File: diagram.png (image/png, {len(png_bytes)} bytes)",
            },
            {
                "type": "input_image",
                "image_url": f"data:image/png;base64,{img_b64}",
                "detail": "auto",
            },
        ],
    }

    # ChatCompletionsAdapter preserves role=tool/tool_call_id and degrades cleanly to text error without Base64.
    chat_tool_msg = captured_chat[0]["messages"][-1]
    assert chat_tool_msg["role"] == "tool"
    assert chat_tool_msg["tool_call_id"] == "call_png_1"
    assert (
        f"File: diagram.png (image/png, {len(png_bytes)} bytes)"
        in chat_tool_msg["content"]
    )
    assert "not supported by the Chat Completions protocol" in chat_tool_msg["content"]
    assert img_b64 not in chat_tool_msg["content"]
    assert tool_res.is_error is False


async def test_core_workflow_parallel_file_calls_contextvar_user_events_and_queue(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "existing.txt").write_text("hello world\n", encoding="utf-8")

    # Independent thread-safe queue consumer + per-call ContextVar collector.
    independent_queue: queue.SimpleQueue[FileChange] = queue.SimpleQueue()
    current_changes: ContextVar[list[FileChange] | None] = ContextVar(
        "current_changes", default=None
    )

    def handle_change(change: FileChange) -> None:
        independent_queue.put(change)
        collected = current_changes.get()
        if collected is not None:
            collected.append(change)

    files = FileTools(ws, on_change=handle_change)
    tools = ToolSet(files)

    captured_turn2_messages: list[dict[str, Any]] = []

    def mock_llm(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        tool_msgs = [m for m in body["messages"] if m.get("role") == "tool"]
        if not tool_msgs:
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-par-1",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_write_a",
                                        "type": "function",
                                        "function": {
                                            "name": "write_file",
                                            "arguments": json.dumps(
                                                {"path": "a.txt", "content": "alpha\n"}
                                            ),
                                        },
                                    },
                                    {
                                        "id": "call_edit_existing",
                                        "type": "function",
                                        "function": {
                                            "name": "edit_file",
                                            "arguments": json.dumps(
                                                {
                                                    "path": "existing.txt",
                                                    "edits": [
                                                        {
                                                            "old_text": "world",
                                                            "new_text": "autoagent",
                                                        }
                                                    ],
                                                }
                                            ),
                                        },
                                    },
                                    {
                                        "id": "call_read_existing",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": json.dumps(
                                                {"path": "existing.txt"}
                                            ),
                                        },
                                    },
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                },
            )
        captured_turn2_messages.extend(tool_msgs)
        return httpx.Response(
            200,
            json={
                "id": "cmpl-par-2",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "All files updated.",
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async def execute_one_call(call: LLMToolCall) -> dict[str, Any]:
        collected: list[FileChange] = []
        token = current_changes.set(collected)
        try:
            selected = tools.get(call.name)
            if selected is None:
                raise ValueError(f"Unknown tool: {call.name}")
            result = await selected.ainvoke(call)
            return {
                "result": result,
                "file_changes": [c.model_dump(mode="json") for c in collected],
            }
        finally:
            current_changes.reset(token)

    def map_file_changes(ctx: UserEventContext) -> UserEventSpec | None:
        output = ctx.value
        if not output["file_changes"]:
            return None
        return UserEventSpec(
            type="file.changed",
            data={
                "tool_call_id": output["result"].call_id,
                "changes": output["file_changes"],
            },
        )

    def extract_results_only(ctx: AggregationContext) -> list[LLMToolResult]:
        return [unit["result"] for unit in ctx.outputs]

    def bind_conversation(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={"tool_results": ctx.output})

    def build_turn2(ctx: InputMappingContext) -> LLMRequest:
        turn1_resp = ctx.incoming["turn1_resp"]
        tool_results = ctx.incoming["tool_results"]
        assert isinstance(turn1_resp, LLMResponse)
        assert all(isinstance(r, LLMToolResult) for r in tool_results)
        return LLMRequest(
            model=turn1_resp.model,
            input=[*initial_req.input, *turn1_resp.output, *tool_results],
            tools=tools.definitions,
        )

    sink = _RecordingSink()
    async with httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        transport=httpx.MockTransport(mock_llm),
    ) as client:
        provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=client)
        workflow = Workflow(
            id="file-tools-user-events-flow",
            nodes=(
                Node("turn1", Operator("llm1", provider.ainvoke)),
                Node(
                    "split_calls",
                    Operator("split", lambda resp: list(resp.tool_calls)),
                ),
                Node(
                    "exec_tools",
                    Operator("exec_tool", execute_one_call),
                    map=Map(max_concurrency=3, aggregate=extract_results_only),
                    output_binding=bind_conversation,
                    user_events=UserEvents(call_output=map_file_changes),
                ),
                Node(
                    "turn2",
                    Operator("llm2", provider.ainvoke),
                    input_mapping=build_turn2,
                ),
            ),
            edges=(
                Edge("e_split", "turn1", "split_calls"),
                Edge("e_exec", "split_calls", "exec_tools"),
                Edge("turn1_resp", "turn1", "turn2"),
                Edge("tool_results", "exec_tools", "turn2"),
            ),
        )

        initial_req = LLMRequest(
            model="gpt-4.1",
            input=[LLMMessage(role="user", content=[TextContent(text="Update files")])],
            tools=tools.definitions,
        )
        inv = Invocation(workflow, input=initial_req, event_sink=sink)
        res = await inv.run()

    assert res.state.status == "completed"
    final_resp = res.outputs["turn2"]
    assert (
        isinstance(final_resp, LLMResponse) and final_resp.text == "All files updated."
    )

    # Exactly 2 file.changed UserEvents (write_file + edit_file); read_file emitted none!
    assert len(sink.user_events) == 2
    by_call_id = {ev.data["tool_call_id"]: ev for ev in sink.user_events}
    assert set(by_call_id) == {"call_write_a", "call_edit_existing"}
    for ev in sink.user_events:
        assert ev.type == "file.changed"
        # Verify Core UserEvent JSON roundtrip with new simplified envelope.
        assert UserEvent.from_json(ev.to_json()) == ev

    assert by_call_id["call_write_a"].data["changes"][0]["operation"] == "create"
    assert by_call_id["call_edit_existing"].data["changes"][0]["operation"] == "modify"
    assert (
        "+hello autoagent"
        in by_call_id["call_edit_existing"].data["changes"][0]["diff"]
    )

    # Independent queue received the exact same 2 FileChanges directly.
    queued: list[FileChange] = []
    while not independent_queue.empty():
        queued.append(independent_queue.get_nowait())
    assert {c.operation for c in queued} == {"create", "modify"}

    # Conversation sent to Turn 2 LLM contains ONLY LLMToolResult text (never FileChange payloads).
    assert len(captured_turn2_messages) == 3
    for msg in captured_turn2_messages:
        assert "file_changes" not in msg["content"]

    # Verify cancellation of an Operator before return does not fabricate call_output UserEvents.
    started = asyncio.Event()

    async def slow_op(call: LLMToolCall) -> dict[str, Any]:
        started.set()
        await asyncio.Future()
        return {"result": None, "file_changes": []}

    cancel_sink = _RecordingSink()
    cancel_wf = Workflow(
        id="cancel-check",
        nodes=(
            Node(
                "slow",
                Operator("slow", slow_op),
                user_events=UserEvents(call_output=map_file_changes),
            ),
        ),
        edges=(),
    )
    cancel_inv = Invocation(
        cancel_wf,
        input=LLMToolCall(call_id="c_x", name="write_file", arguments="{}"),
        event_sink=cancel_sink,
    )
    task = asyncio.create_task(cancel_inv.run())
    await asyncio.wait_for(started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancel_sink.user_events == []
