"""Cross-package integration tests verifying Agent Phase 1 Models on real AutoAgent Core."""

import json
from collections.abc import AsyncIterator
from typing import Any

from pydantic import BaseModel

from autoagent.agent.models import (
    EmbeddingRequest,
    EmbeddingResponse,
    ImageContent,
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
    ConditionContext,
    Edge,
    Invocation,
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
    WorkflowCompiler,
)


class WeatherAnswer(BaseModel):
    city: str
    temp_c: int


class _ChunkCollector:
    runtime_event_enabled = False
    user_event_enabled = True
    runtime_level = "basic"

    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def append_runtime_event(self, event: RuntimeEvent) -> None:
        raise AssertionError("Runtime events disabled in this test.")

    def append_user_event(self, event: UserEvent) -> None:
        self.events.append((event.kind, event.payload))


class _LLMResponseReducer:
    """Core StreamReducer extracting the final LLMResponse from native LLMStreamChunk objects."""

    def initial(self, ctx: StreamContext) -> Any:
        return None

    def add(self, ctx: StreamContext, state: Any, chunk: Any) -> Any:
        if isinstance(chunk, LLMStreamCompleted):
            return chunk.response
        return state

    def finish(self, ctx: StreamContext, state: Any) -> LLMResponse:
        if state is None:
            raise ValueError("Stream finished without a completed LLMResponse.")
        return state


async def test_llm_request_response_tool_call_and_native_flow_in_core_workflow() -> (
    None
):
    def first_llm_call(request: LLMRequest) -> LLMResponse:
        assert isinstance(request, LLMRequest)
        assert request is req
        assert request.provider_options["tool_choice"] == "auto"
        assert request.tools[0].name == "get_weather"
        return LLMResponse(
            model=request.model,
            output=[
                LLMReasoning(
                    text=None,
                    native={
                        "protocol": "openai.responses",
                        "encrypted_content": "enc_turn_1",
                    },
                ),
                LLMToolCall(
                    call_id="call_weather_1",
                    name="get_weather",
                    arguments='{"city": "Tokyo"}',
                    native={"thought_signature": "sig_weather"},
                ),
                LLMMessage(
                    role="assistant",
                    content=[
                        TextContent(text="Looking up weather.", native={"part": 0})
                    ],
                ),
            ],
            finish_reason="tool_calls",
            usage=LLMUsage(input_tokens=20, output_tokens=10, total_tokens=30),
            native={"response_id": "resp_turn_1"},
        )

    def execute_tool(response: LLMResponse) -> LLMRequest:
        assert isinstance(response, LLMResponse)
        [tc] = response.tool_calls
        [rsn] = response.reasoning
        assert rsn.native == {
            "protocol": "openai.responses",
            "encrypted_content": "enc_turn_1",
        }
        assert tc.native == {"thought_signature": "sig_weather"}
        args = json.loads(tc.arguments)
        tool_result = LLMToolResult(
            call_id=tc.call_id,
            name=tc.name,
            content=[
                TextContent(
                    text=json.dumps({"city": args["city"], "temp_c": 22}),
                    native={"source": "weather-api"},
                )
            ],
            native={"cached": False},
        )
        return LLMRequest(
            model=response.model,
            instructions="Return JSON matching WeatherAnswer.",
            input=[*response.output, tool_result],
            output_schema=WeatherAnswer.model_json_schema(),
        )

    def final_llm_call(request: LLMRequest) -> LLMResponse:
        assert isinstance(request, LLMRequest)
        tool_results = [
            item for item in request.input if isinstance(item, LLMToolResult)
        ]
        reasonings = [item for item in request.input if isinstance(item, LLMReasoning)]
        tool_calls = [item for item in request.input if isinstance(item, LLMToolCall)]
        assert len(tool_results) == 1
        assert tool_results[0].native == {"cached": False}
        assert reasonings[0].native == {
            "protocol": "openai.responses",
            "encrypted_content": "enc_turn_1",
        }
        assert tool_calls[0].native == {"thought_signature": "sig_weather"}
        tool_text = tool_results[0].content[0]
        assert isinstance(tool_text, TextContent)
        assert tool_text.native == {"source": "weather-api"}
        return LLMResponse(
            model=request.model,
            output=[
                LLMMessage(
                    role="assistant",
                    content=[TextContent(text=tool_text.text)],
                )
            ],
            finish_reason="stop",
            usage=LLMUsage(input_tokens=45, output_tokens=12, total_tokens=57),
            native={"response_id": "resp_turn_2"},
        )

    def needs_tool(ctx: ConditionContext) -> bool:
        assert isinstance(ctx.output, LLMResponse)
        assert ctx.output.tool_calls[0].name == "get_weather"
        return ctx.output.finish_reason == "tool_calls"

    workflow = Workflow(
        id="llm-tool-flow",
        nodes=(
            Node("turn_1", Operator("first_llm", first_llm_call)),
            Node("tool", Operator("exec_tool", execute_tool)),
            Node("turn_2", Operator("final_llm", final_llm_call)),
        ),
        edges=(
            Edge("to_tool", "turn_1", "tool", condition=needs_tool),
            Edge("to_final", "tool", "turn_2"),
        ),
    )
    compiled = WorkflowCompiler().compile(workflow)

    req = LLMRequest(
        model="gpt-5",
        instructions="Use tools when helpful.",
        input=[
            LLMMessage(
                role="user",
                content=[
                    TextContent(text="What is the weather in Tokyo?"),
                    ImageContent(data="aW1n", mime_type="image/png"),
                ],
            )
        ],
        tools=[
            LLMToolDefinition(
                name="get_weather",
                description="Fetch weather by city",
                parameters={
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            )
        ],
        provider_options={"tool_choice": "auto"},
    )
    result = await Invocation(compiled, input=req).run()

    assert result.state.status == "completed"
    final_response = result.outputs["turn_2"]
    assert isinstance(final_response, LLMResponse)
    assert final_response.parse(WeatherAnswer) == WeatherAnswer(city="Tokyo", temp_c=22)
    assert final_response.native == {"response_id": "resp_turn_2"}


async def test_streaming_llm_chunks_reduced_to_llm_response_in_core_workflow() -> None:
    async def mock_stream_llm(request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        assert isinstance(request, LLMRequest)
        rsn = LLMReasoning(
            text="Planning reply",
            native={"encrypted_content": "enc_stream_1"},
        )
        msg = LLMMessage(
            role="assistant",
            content=[TextContent(text="Hello from stream!")],
        )
        yield LLMStreamDelta(item_key="r0", kind="reasoning", delta="Planning reply")
        yield LLMStreamItem(item_key="r0", item=rsn)
        yield LLMStreamDelta(
            item_key="m0", kind="text", delta="Hello ", content_index=0
        )
        yield LLMStreamDelta(
            item_key="m0", kind="text", delta="from stream!", content_index=0
        )
        yield LLMStreamItem(item_key="m0", item=msg)
        yield LLMStreamCompleted(
            response=LLMResponse(
                model=request.model,
                output=[rsn, msg],
                finish_reason="stop",
                usage=LLMUsage(input_tokens=8, output_tokens=4, total_tokens=12),
                native={"stream_id": "st_1"},
            )
        )

    def summarize_response(response: LLMResponse) -> str:
        assert isinstance(response, LLMResponse)
        assert response.reasoning[0].native == {"encrypted_content": "enc_stream_1"}
        assert response.native == {"stream_id": "st_1"}
        return response.text

    def chunk_mapper(ctx: UserEventContext) -> UserEventSpec | None:
        if isinstance(ctx.value, LLMStreamDelta):
            return UserEventSpec(
                "llm_delta",
                {"kind": ctx.value.kind, "delta": ctx.value.delta},
            )
        return None

    sink = _ChunkCollector()
    workflow = Workflow(
        id="llm-stream-flow",
        nodes=(
            Node(
                "stream_llm",
                Operator("mock_stream_llm", mock_stream_llm),
                stream=Stream(_LLMResponseReducer()),
                user_events=UserEvents(chunk=chunk_mapper),
            ),
            Node("consume", Operator("summarize", summarize_response)),
        ),
        edges=(Edge("stream_to_consume", "stream_llm", "consume"),),
    )

    req = LLMRequest(
        model="gpt-5",
        input=[LLMMessage(role="user", content=[TextContent(text="Say hello.")])],
    )
    result = await Invocation(workflow, input=req, event_sink=sink).run()

    assert result.state.status == "completed"
    assert result.outputs["consume"] == "Hello from stream!"
    assert sink.events == [
        ("llm_delta", {"kind": "reasoning", "delta": "Planning reply"}),
        ("llm_delta", {"kind": "text", "delta": "Hello "}),
        ("llm_delta", {"kind": "text", "delta": "from stream!"}),
    ]


async def test_embedding_dtos_flow_directly_in_core_workflow() -> None:
    def mock_embed(request: EmbeddingRequest) -> EmbeddingResponse:
        assert isinstance(request, EmbeddingRequest)
        vectors = [[float(idx + 1), 0.5] for idx, _ in enumerate(request.input)]
        return EmbeddingResponse(
            model=request.model,
            vectors=vectors,
            usage=LLMUsage(input_tokens=len(request.input) * 3, total_tokens=6),
            native={"encoding": "float"},
        )

    def inspect_embeddings(response: EmbeddingResponse) -> float:
        assert isinstance(response, EmbeddingResponse)
        assert response.native == {"encoding": "float"}
        assert response.usage is not None and response.usage.total_tokens == 6
        return sum(vec[0] for vec in response.vectors)

    workflow = Workflow(
        id="embedding-flow",
        nodes=(
            Node("embed", Operator("mock_embed", mock_embed)),
            Node("score", Operator("inspect_embeddings", inspect_embeddings)),
        ),
        edges=(Edge("embed_to_score", "embed", "score"),),
    )

    req = EmbeddingRequest(
        model="text-embedding-3-small",
        input=["alpha", "beta"],
        dimensions=2,
        provider_options={"user": "demo"},
    )
    result = await Invocation(workflow, input=req).run()

    assert result.state.status == "completed"
    assert result.outputs["score"] == 3.0
