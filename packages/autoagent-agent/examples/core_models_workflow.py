"""Minimal offline Core Workflow example using Phase 1 Agent Models (standard + streaming)."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from pydantic import BaseModel

from autoagent.agent.models import (
    LLMMessage,
    LLMReasoning,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
    LLMStreamDelta,
    LLMStreamItem,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    LLMUsage,
    TextContent,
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


class Summary(BaseModel):
    topic: str
    answer: str


class LLMResponseReducer:
    """Reduce native LLMStreamChunk objects into the final authoritative LLMResponse."""

    def initial(self, ctx: StreamContext) -> Any:
        return None

    def add(self, ctx: StreamContext, state: Any, chunk: Any) -> Any:
        if chunk.type == "delta":
            print(f"[stream:{chunk.kind}] {chunk.delta}", end="")
            if chunk.kind == "reasoning":
                print()
        elif chunk.type == "completed":
            return chunk.response
        return state

    def finish(self, ctx: StreamContext, state: Any) -> LLMResponse:
        if state is None:
            raise ValueError("Missing completed chunk.")
        return state


def mock_standard_llm(request: LLMRequest) -> LLMResponse:
    if any(isinstance(item, LLMToolResult) for item in request.input):
        return LLMResponse(
            model=request.model,
            output=[
                LLMMessage(
                    role="assistant",
                    content=[
                        TextContent(
                            text=json.dumps(
                                {
                                    "topic": "core",
                                    "answer": "Models run directly on Core.",
                                }
                            )
                        )
                    ],
                )
            ],
            finish_reason="stop",
            usage=LLMUsage(input_tokens=32, output_tokens=14, total_tokens=46),
        )
    return LLMResponse(
        model=request.model,
        output=[
            LLMReasoning(native={"encrypted_content": "enc_demo"}),
            LLMToolCall(
                call_id="call_1",
                name="lookup_doc",
                arguments='{"topic": "core"}',
                native={"sig": "sig_1"},
            ),
        ],
        finish_reason="tool_calls",
    )


def run_mock_tool(response: LLMResponse) -> LLMRequest:
    [tc] = response.tool_calls
    tool_result = LLMToolResult(
        call_id=tc.call_id,
        name=tc.name,
        content=[TextContent(text="Core supports mutable Pydantic DTOs natively.")],
    )
    return LLMRequest(
        model=response.model,
        instructions="Return JSON matching Summary.",
        input=[*response.output, tool_result],
        output_schema=Summary.model_json_schema(),
    )


async def mock_streaming_llm(request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
    rsn = LLMReasoning(text="Drafting reply", native={"encrypted_content": "enc_s"})
    msg = LLMMessage(
        role="assistant",
        content=[TextContent(text="Streaming works on real Core!")],
    )
    yield LLMStreamDelta(item_key="r0", kind="reasoning", delta="Drafting reply")
    yield LLMStreamItem(item_key="r0", item=rsn)
    yield LLMStreamDelta(
        item_key="m0", kind="text", delta="Streaming ", content_index=0
    )
    yield LLMStreamDelta(
        item_key="m0", kind="text", delta="works on real Core!", content_index=0
    )
    yield LLMStreamItem(item_key="m0", item=msg)
    yield LLMStreamCompleted(
        response=LLMResponse(
            model=request.model,
            output=[rsn, msg],
            finish_reason="stop",
            usage=LLMUsage(input_tokens=10, output_tokens=6, total_tokens=16),
        )
    )


def format_stream_output(response: LLMResponse) -> str:
    return f"{response.model}: {response.text}"


async def main() -> None:
    # 1. Standard non-streaming LLM -> Tool -> LLM workflow
    standard_workflow = Workflow(
        id="example-standard",
        nodes=(
            Node("llm_1", Operator("llm_1", mock_standard_llm)),
            Node("tool", Operator("tool", run_mock_tool)),
            Node("llm_2", Operator("llm_2", mock_standard_llm)),
        ),
        edges=(
            Edge("e1", "llm_1", "tool"),
            Edge("e2", "tool", "llm_2"),
        ),
    )
    standard_req = LLMRequest(
        model="demo-llm",
        instructions="Use lookup_doc when needed.",
        input=[
            LLMMessage(
                role="user", content=[TextContent(text="How do models work on Core?")]
            )
        ],
        tools=[
            LLMToolDefinition(
                name="lookup_doc",
                description="Read doc snippet",
                parameters={
                    "type": "object",
                    "properties": {"topic": {"type": "string"}},
                },
            )
        ],
        provider_options={"tool_choice": "auto"},
    )
    standard_res = await Invocation(standard_workflow, input=standard_req).run()
    assert standard_res.state.status == "completed"
    final_response = standard_res.outputs["llm_2"]
    assert isinstance(final_response, LLMResponse)
    parsed = final_response.parse(Summary)
    assert parsed == Summary(topic="core", answer="Models run directly on Core.")
    print(f"[standard] parsed={parsed}")

    # 2. Streaming LLMChunk -> StreamReducer -> LLMResponse workflow
    streaming_workflow = Workflow(
        id="example-streaming",
        nodes=(
            Node(
                "stream_llm",
                Operator("stream_llm", mock_streaming_llm),
                stream=Stream(LLMResponseReducer()),
            ),
            Node("format", Operator("format", format_stream_output)),
        ),
        edges=(Edge("s1", "stream_llm", "format"),),
    )
    stream_req = LLMRequest(
        model="demo-llm",
        input=[
            LLMMessage(role="user", content=[TextContent(text="Stream a greeting.")])
        ],
    )
    stream_res = await Invocation(streaming_workflow, input=stream_req).run()
    print()
    assert stream_res.state.status == "completed"
    assert stream_res.outputs["format"] == "demo-llm: Streaming works on real Core!"
    print(f"[streaming] output={stream_res.outputs['format']}")


if __name__ == "__main__":
    asyncio.run(main())
