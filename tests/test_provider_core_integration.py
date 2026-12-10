"""Cross-package integration tests running HTTPLLMProvider directly inside real AutoAgent Core Workflows."""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from pydantic import BaseModel

from autoagent.agent.models import (
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    LLMUsage,
    TextContent,
)
from autoagent.agent.providers import (
    HTTPLLMProvider,
    HTTPRequestSpec,
    ProviderProtocolError,
    SSEEvent,
)
from autoagent.core import (
    Edge,
    Invocation,
    JsonValue,
    Node,
    Operator,
    RuntimeEvent,
    Stream,
    StreamContext,
    UserEvent,
    UserEventContext,
    UserEvents,
    UserEventSpec,
    Workflow,
)


class Answer(BaseModel):
    topic: str
    ok: bool


class _MockProtocolAdapter:
    def build_request(self, request: LLMRequest, *, stream: bool) -> HTTPRequestSpec:
        prompt = ""
        if request.input and isinstance(request.input[0], LLMMessage):
            first = request.input[0].content[0]
            if isinstance(first, TextContent):
                prompt = first.text
        return HTTPRequestSpec(
            method="POST",
            path="llm/run",
            body={"model": request.model, "prompt": prompt, "stream": stream},
            headers={"Accept": "text/event-stream"} if stream else {},
        )

    def parse_response(
        self, payload: dict[str, JsonValue], *, request: LLMRequest
    ) -> LLMResponse:
        text = payload.get("text")
        if not isinstance(text, str):
            raise ProviderProtocolError("Missing text")
        return LLMResponse(
            model=request.model,
            output=[LLMMessage(role="assistant", content=[TextContent(text=text)])],
            finish_reason="stop",
            usage=LLMUsage(input_tokens=10, output_tokens=5, total_tokens=15),
            native={"transport": "mock-http"},
        )

    async def parse_stream(
        self, events: AsyncIterator[SSEEvent], *, request: LLMRequest
    ) -> AsyncIterator[LLMStreamChunk]:
        parts: list[str] = []
        async for event in events:
            data = json.loads(event.data)
            if event.event == "delta":
                parts.append(data["delta"])
                yield LLMStreamDelta(
                    item_key="m0", kind="text", delta=data["delta"], content_index=0
                )
            elif event.event == "done":
                msg = LLMMessage(
                    role="assistant", content=[TextContent(text="".join(parts))]
                )
                yield LLMStreamItem(item_key="m0", item=msg)
                yield LLMStreamCompleted(
                    response=LLMResponse(
                        model=request.model,
                        output=[msg],
                        finish_reason="stop",
                        native={"transport": "mock-sse"},
                    )
                )
                return
        raise ProviderProtocolError("Missing done event")


class _LLMResponseReducer:
    def initial(self, ctx: StreamContext) -> Any:
        return None

    def add(self, ctx: StreamContext, state: Any, chunk: Any) -> Any:
        if chunk.type == "completed":
            return chunk.response
        return state

    def finish(self, ctx: StreamContext, state: Any) -> LLMResponse:
        if state is None:
            raise ValueError("No completed response in stream")
        return state


class _DeltaSink:
    runtime_event_enabled = False
    user_event_enabled = True
    runtime_level = "basic"

    def __init__(self) -> None:
        self.deltas: list[str] = []

    def append_runtime_event(self, event: RuntimeEvent) -> None:
        raise AssertionError("Runtime events disabled")

    def append_user_event(self, event: UserEvent) -> None:
        if isinstance(event.payload, str):
            self.deltas.append(event.payload)


async def test_http_provider_standard_and_streaming_in_core_workflows() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["stream"]:
            sse = (
                b'event: delta\ndata: {"delta": "Core "}\n\n'
                b'event: delta\ndata: {"delta": "+ HTTP!"}\n\n'
                b"event: done\ndata: {}\n\n"
            )
            return httpx.Response(200, content=sse)
        return httpx.Response(200, json={"text": '{"topic": "http", "ok": true}'})

    async with httpx.AsyncClient(
        base_url="https://api.example.com/v1/",
        transport=httpx.MockTransport(handler),
    ) as client:
        provider = HTTPLLMProvider(_MockProtocolAdapter(), client=client)

        # 1. Standard non-streaming call via bound method directly on Core Operator
        def parse_answer(response: LLMResponse) -> str:
            assert isinstance(response, LLMResponse)
            assert response.native == {"transport": "mock-http"}
            parsed = response.parse(Answer)
            return f"{parsed.topic}:{parsed.ok}"

        sync_workflow = Workflow(
            id="http-provider-sync",
            nodes=(
                Node("llm", Operator("llm", provider.ainvoke)),
                Node("consume", Operator("consume", parse_answer)),
            ),
            edges=(Edge("e1", "llm", "consume"),),
        )
        sync_req = LLMRequest(
            model="demo-1",
            input=[LLMMessage(role="user", content=[TextContent(text="status")])],
        )
        sync_res = await Invocation(sync_workflow, input=sync_req).run()
        assert sync_res.state.status == "completed"
        assert sync_res.outputs["consume"] == "http:True"

        # 2. Streaming call via bound method + Core StreamReducer -> LLMResponse
        def read_stream_response(response: LLMResponse) -> str:
            assert isinstance(response, LLMResponse)
            assert response.native == {"transport": "mock-sse"}
            return f"{response.model}:{response.text}"

        def map_chunk(ctx: UserEventContext) -> UserEventSpec | None:
            if ctx.value.type == "delta":
                return UserEventSpec("delta", ctx.value.delta)
            return None

        sink = _DeltaSink()
        stream_workflow = Workflow(
            id="http-provider-stream",
            nodes=(
                Node(
                    "llm",
                    Operator("llm_stream", provider.astream),
                    stream=Stream(_LLMResponseReducer()),
                    user_events=UserEvents(chunk=map_chunk),
                ),
                Node("consume", Operator("consume", read_stream_response)),
            ),
            edges=(Edge("e1", "llm", "consume"),),
        )
        stream_req = LLMRequest(
            model="demo-2",
            input=[LLMMessage(role="user", content=[TextContent(text="stream")])],
        )
        stream_res = await Invocation(
            stream_workflow, input=stream_req, event_sink=sink
        ).run()
        assert stream_res.state.status == "completed"
        assert stream_res.outputs["consume"] == "demo-2:Core + HTTP!"
        assert sink.deltas == ["Core ", "+ HTTP!"]
