"""Offline example: FileTools standalone queue, multimodal image encoding, and Core UserEvents."""

import asyncio
import json
import queue
import struct
import tempfile
import zlib
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import httpx

from autoagent.agent.builtins import FileChange, FileTools
from autoagent.agent.models import (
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
    Edge,
    InputMappingContext,
    Invocation,
    Map,
    Node,
    Operator,
    RuntimeEvent,
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
)


def _sample_png() -> bytes:
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x80\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


class _PrintSink:
    runtime_level = "standard"
    runtime_event_enabled = False
    user_event_enabled = True

    def __init__(self) -> None:
        self.events: list[UserEvent] = []

    def append_runtime_event(self, event: RuntimeEvent) -> None:
        pass

    def append_user_event(self, event: UserEvent) -> None:
        self.events.append(event)


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp)
        (ws / "chart.png").write_bytes(_sample_png())

        # 1. Standalone thread-safe SimpleQueue callback (no Core or Provider required)
        q: queue.SimpleQueue[FileChange] = queue.SimpleQueue()
        standalone = FileTools(ws, on_change=q.put)
        await standalone.write_file.ainvoke(
            LLMToolCall(
                call_id="s1",
                name="write_file",
                arguments=json.dumps(
                    {"path": "notes.md", "content": "# Demo\nhello\n"}
                ),
            )
        )
        c0 = q.get_nowait()
        print(
            f"[queue] {c0.operation} {Path(c0.path).name} (+{c0.additions}/-{c0.deletions})"
        )

        # 2. Image read_file -> ResponsesAdapter vs ChatCompletionsAdapter
        img_res = await standalone.read_file.ainvoke(
            LLMToolCall(
                call_id="img1",
                name="read_file",
                arguments='{"path": "chart.png"}',
            )
        )
        img_req = LLMRequest(
            model="gpt-4.1",
            input=[
                LLMToolCall(
                    call_id="img1", name="read_file", arguments='{"path": "chart.png"}'
                ),
                img_res,
            ],
        )
        resp_body = ResponsesAdapter().build_request(img_req, stream=False).body
        chat_body = ChatCompletionsAdapter().build_request(img_req, stream=False).body
        print(
            "[adapters] responses_blocks=",
            len(resp_body["input"][-1]["output"]),
            "chat_degraded=",
            "not supported" in chat_body["messages"][-1]["content"],
        )

        # 3. Core Workflow parallel Map + ContextVar + UserEvents(call_output)
        current_changes: ContextVar[list[FileChange] | None] = ContextVar(
            "current_changes", default=None
        )

        def collect(change: FileChange) -> None:
            bucket = current_changes.get()
            if bucket is not None:
                bucket.append(change)

        files = FileTools(ws, on_change=collect)
        tools = ToolSet(files)

        def mock_llm(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if not any(m.get("role") == "tool" for m in body["messages"]):
                return httpx.Response(
                    200,
                    json={
                        "id": "demo-1",
                        "model": body["model"],
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "tc_edit",
                                            "type": "function",
                                            "function": {
                                                "name": "edit_file",
                                                "arguments": json.dumps(
                                                    {
                                                        "path": "notes.md",
                                                        "edits": [
                                                            {
                                                                "old_text": "hello",
                                                                "new_text": "world",
                                                            }
                                                        ],
                                                    }
                                                ),
                                            },
                                        },
                                        {
                                            "id": "tc_list",
                                            "type": "function",
                                            "function": {
                                                "name": "list_directory",
                                                "arguments": "{}",
                                            },
                                        },
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "id": "demo-2",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "Done editing notes.md.",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        async def run_tool_call(call: LLMToolCall) -> dict[str, Any]:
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

        def map_changes(ctx: UserEventContext) -> UserEventSpec | None:
            out = ctx.value
            if not out["file_changes"]:
                return None
            return UserEventSpec(
                type="file.changed",
                data={
                    "tool_call_id": out["result"].call_id,
                    "changes": out["file_changes"],
                },
            )

        def only_results(ctx: AggregationContext) -> list[LLMToolResult]:
            return [item["result"] for item in ctx.outputs]

        def make_turn2(ctx: InputMappingContext) -> LLMRequest:
            t1 = ctx.incoming["t1"]
            results = ctx.incoming["results"]
            return LLMRequest(
                model=t1.model,
                input=[*req.input, *t1.output, *results],
                tools=tools.definitions,
            )

        sink = _PrintSink()
        async with httpx.AsyncClient(
            base_url="https://api.openai.com/v1/",
            transport=httpx.MockTransport(mock_llm),
        ) as client:
            provider = HTTPLLMProvider(ChatCompletionsAdapter(), client=client)
            wf = Workflow(
                id="file-tools-demo",
                nodes=(
                    Node("turn1", Operator("llm1", provider.ainvoke)),
                    Node("split", Operator("split", lambda r: list(r.tool_calls))),
                    Node(
                        "exec",
                        Operator("exec", run_tool_call),
                        map=Map(max_concurrency=2, aggregate=only_results),
                        user_events=UserEvents(call_output=map_changes),
                    ),
                    Node(
                        "turn2",
                        Operator("llm2", provider.ainvoke),
                        input_mapping=make_turn2,
                    ),
                ),
                edges=(
                    Edge("e1", "turn1", "split"),
                    Edge("e2", "split", "exec"),
                    Edge("t1", "turn1", "turn2"),
                    Edge("results", "exec", "turn2"),
                ),
            )
            req = LLMRequest(
                model="gpt-4.1",
                input=[
                    LLMMessage(role="user", content=[TextContent(text="Edit notes")])
                ],
                tools=tools.definitions,
            )
            out = await Invocation(wf, input=req, event_sink=sink).run()
            assert out.state.status == "completed"
            final = out.outputs["turn2"]
            assert isinstance(final, LLMResponse)
            assert len(sink.events) == 1
            print(
                f"[core-user-event] type={sink.events[0].type} "
                f"call_id={sink.events[0].data['tool_call_id']} "
                f"final={final.text}"
            )


if __name__ == "__main__":
    asyncio.run(main())
