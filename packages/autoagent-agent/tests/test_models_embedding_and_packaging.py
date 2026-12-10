"""Unit tests for embedding models, Core ValueContract compatibility, and import isolation."""

import json
import subprocess
import sys

from autoagent.agent.models import (
    AudioContent,
    EmbeddingRequest,
    EmbeddingResponse,
    ImageContent,
    LLMContent,
    LLMItem,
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
    VideoContent,
)
from autoagent.core import ValueContract


def test_embedding_request_and_response_round_trip() -> None:
    single = EmbeddingRequest(model="text-embedding-3-small", input=["hello world"])
    batch = EmbeddingRequest(
        model="text-embedding-3-small",
        input=["first", "second"],
        dimensions=256,
        provider_options={"encoding_format": "float", "user": "u-1"},
    )
    empty = EmbeddingRequest(model="text-embedding-3-small", input=[])

    for req in (single, batch, empty):
        assert EmbeddingRequest.model_validate(req.model_dump(mode="json")) == req
        assert EmbeddingRequest.model_validate_json(req.model_dump_json()) == req

    resp = EmbeddingResponse(
        model="text-embedding-3-small",
        vectors=[[0.1, -0.2, 0.3], [0.4, 0.5, -0.6]],
        usage=LLMUsage(input_tokens=12, total_tokens=12),
        native={"object": "list"},
    )
    assert EmbeddingResponse.model_validate(resp.model_dump(mode="json")) == resp
    assert EmbeddingResponse.model_validate_json(resp.model_dump_json()) == resp


def test_core_value_contract_capture_materialize_and_serde() -> None:
    req = LLMRequest(
        model="gpt-5",
        instructions="Follow schema.",
        input=[
            LLMMessage(
                role="user",
                content=[
                    TextContent(text="Check this", native={"part_id": "p0"}),
                    ImageContent(data="aW1n", mime_type="image/png"),
                    AudioContent(data="YXVk", mime_type="audio/wav"),
                    VideoContent(data="dmlk", mime_type="video/mp4"),
                ],
            ),
            LLMReasoning(text=None, native={"encrypted_content": "enc_blob"}),
            LLMToolCall(
                call_id="c1",
                name="lookup",
                arguments='{"k": 1}',
                native={"signature": "sig_1"},
            ),
            LLMToolResult(call_id="c1", name="lookup"),
        ],
        tools=[
            LLMToolDefinition(
                name="lookup",
                description="Lookup",
                parameters={"type": "object", "properties": {"k": {"type": "integer"}}},
            )
        ],
        output_schema={"type": "object"},
        provider_options={"tool_choice": "auto", "extra": [1, True, None, {"a": "b"}]},
    )
    resp = LLMResponse(
        model="gpt-5",
        output=[
            LLMReasoning(text="done", native={"encrypted_content": "enc_2"}),
            LLMMessage(role="assistant", content=[TextContent(text="ok")]),
        ],
        finish_reason="stop",
        usage=LLMUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        native={"response_id": "resp_1"},
    )
    tool_def = req.tools[0]
    emb_req = EmbeddingRequest(
        model="text-embedding-3-small",
        input=["alpha", "beta"],
        dimensions=3,
        provider_options={"task_type": "RETRIEVAL_QUERY"},
    )
    emb_resp = EmbeddingResponse(
        model="text-embedding-3-small",
        vectors=[[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]],
        usage=LLMUsage(input_tokens=4, total_tokens=4),
        native={"model_version": "v1"},
    )

    samples: list[tuple[object, object]] = [
        (LLMContent, ImageContent(data="aW1n", mime_type="image/png", native={"d": 1})),
        (
            LLMItem,
            LLMToolCall(
                call_id="c1", name="run", arguments="{raw", native={"sig": "x"}
            ),
        ),
        (LLMStreamChunk, LLMStreamDelta(item_key="m0", kind="text", delta="hi")),
        (
            LLMStreamChunk,
            LLMStreamItem(
                item_key="r0",
                item=LLMReasoning(native={"encrypted_content": "enc_stream"}),
            ),
        ),
        (LLMStreamChunk, LLMStreamCompleted(response=resp)),
        (LLMToolDefinition, tool_def),
        (LLMRequest, req),
        (LLMResponse, resp),
        (EmbeddingRequest, emb_req),
        (EmbeddingResponse, emb_resp),
    ]

    for annotation, value in samples:
        contract = ValueContract(annotation)
        snapshot = contract.capture(value)
        materialized = contract.materialize(snapshot)
        assert materialized == value
        assert type(materialized) is type(value)
        assert materialized is not value

        record = contract.serialize(value)
        json_wire = json.loads(json.dumps(record, allow_nan=False))
        restored = contract.deserialize(json_wire)
        assert restored == value
        assert type(restored) is type(value)


def test_import_isolation_and_exports_in_clean_subprocess() -> None:
    script = """
import sys
import autoagent.agent as agent

assert agent.__all__ == ["__version__"]
assert "autoagent.agent.models" not in sys.modules

forbidden = {
    "openai",
    "anthropic",
    "google.genai",
    "httpx",
    "jsonschema",
    "referencing",
}
assert forbidden.isdisjoint(sys.modules), forbidden & set(sys.modules)

import autoagent.agent.models as models

assert forbidden.isdisjoint(sys.modules), forbidden & set(sys.modules)
expected = {
    "AudioContent",
    "EmbeddingRequest",
    "EmbeddingResponse",
    "ImageContent",
    "LLMContent",
    "LLMItem",
    "LLMMessage",
    "LLMReasoning",
    "LLMRequest",
    "LLMResponse",
    "LLMRole",
    "LLMStreamChunk",
    "LLMStreamCompleted",
    "LLMStreamDelta",
    "LLMStreamItem",
    "LLMToolCall",
    "LLMToolDefinition",
    "LLMToolResult",
    "LLMUsage",
    "Model",
    "TextContent",
    "VideoContent",
}
assert set(models.__all__) == expected
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
