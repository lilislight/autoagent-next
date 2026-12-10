"""Offline example running HTTPLLMProvider (standard + streaming) in real AutoAgent Core Workflows."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from pydantic import JsonValue

from autoagent.agent.models import (
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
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
    Node,
    Operator,
    Stream,
    StreamContext,
    Workflow,
)


class ExampleAdapter:
    """Minimal stateless HTTP JSON/SSE adapter used for offline demonstration."""

    def build_request(self, request: LLMRequest, *, stream: bool) -> HTTPRequestSpec:
        prompt = ""
        if request.input and isinstance(request.input[0], LLMMessage):
            part = request.input[0].content[0]
            if isinstance(part, TextContent):
                prompt = part.text
        return HTTPRequestSpec(
            method="POST",
            path="example/chat",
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
        )

    async def parse_stream(
        self, events: AsyncIterator[SSEEvent], *, request: LLMRequest
    ) -> AsyncIterator[LLMStreamChunk]:
        chunks: list[str] = []
        async for event in events:
            data = json.loads(event.data)
            if event.event == "delta":
                chunks.append(data["delta"])
                yield LLMStreamDelta(
                    item_key="m0", kind="text", delta=data["delta"], content_index=0
                )
            elif event.event == "done":
                msg = LLMMessage(
                    role="assistant", content=[TextContent(text="".join(chunks))]
                )
                yield LLMStreamItem(item_key="m0", item=msg)
                yield LLMStreamCompleted(
                    response=LLMResponse(
                        model=request.model, output=[msg], finish_reason="stop"
                    )
                )
                return
        raise ProviderProtocolError("Stream ended without done event")


class LLMResponseReducer:
    """Reduce streamed native LLMStreamChunk objects into the final LLMResponse."""

    def initial(self, ctx: StreamContext) -> Any:
        return None

    def add(self, ctx: StreamContext, state: Any, chunk: Any) -> Any:
        if chunk.type == "delta":
            print(chunk.delta, end="")
        elif chunk.type == "completed":
            return chunk.response
        return state

    def finish(self, ctx: StreamContext, state: Any) -> LLMResponse:
        if state is None:
            raise ValueError("Missing completed chunk")
        return state


def mock_server(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    if body["stream"]:
        sse = (
            b'event: delta\ndata: {"delta": "Hello "}\n\n'
            b'event: delta\ndata: {"delta": "from HTTPLLMProvider!"}\n\n'
            b"event: done\ndata: {}\n\n"
        )
        return httpx.Response(200, content=sse)
    return httpx.Response(
        200, json={"text": f"[{body['model']}] echoed: {body['prompt']}"}
    )


def format_result(response: LLMResponse) -> str:
    return f"{response.model} -> {response.text}"


async def main() -> None:
    async with httpx.AsyncClient(
        base_url="https://api.example.com/v1/",
        headers={"Authorization": "Bearer demo-key"},
        transport=httpx.MockTransport(mock_server),
    ) as client:
        provider = HTTPLLMProvider(ExampleAdapter(), client=client)

        # 1. Standard non-streaming invocation on real Core Workflow (two models, one provider)
        sync_wf = Workflow(
            id="provider-sync-example",
            nodes=(
                Node("call", Operator("call_llm", provider.ainvoke)),
                Node("fmt", Operator("format", format_result)),
            ),
            edges=(Edge("e1", "call", "fmt"),),
        )
        for model_name in ("model-alpha", "model-beta"):
            req = LLMRequest(
                model=model_name,
                input=[LLMMessage(role="user", content=[TextContent(text="ping")])],
            )
            res = await Invocation(sync_wf, input=req).run()
            assert res.state.status == "completed"
            print(f"[standard] {res.outputs['fmt']}")

        # 2. Streaming SSE invocation reduced via Core StreamReducer to LLMResponse
        stream_wf = Workflow(
            id="provider-stream-example",
            nodes=(
                Node(
                    "call",
                    Operator("stream_llm", provider.astream),
                    stream=Stream(LLMResponseReducer()),
                ),
                Node("fmt", Operator("format", format_result)),
            ),
            edges=(Edge("e1", "call", "fmt"),),
        )
        print("[stream] ", end="")
        stream_req = LLMRequest(
            model="model-stream",
            input=[LLMMessage(role="user", content=[TextContent(text="greet")])],
        )
        stream_res = await Invocation(stream_wf, input=stream_req).run()
        print()
        assert stream_res.state.status == "completed"
        assert (
            stream_res.outputs["fmt"] == "model-stream -> Hello from HTTPLLMProvider!"
        )
        print(f"[reduced] {stream_res.outputs['fmt']}")


if __name__ == "__main__":
    asyncio.run(main())
