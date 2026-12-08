"""Tests for structured output validation, multimodal embeddings, and packaging."""

from __future__ import annotations

import sys

import pytest
from pydantic import BaseModel, ValidationError

import autoagent.agent
from autoagent.agent.models import (
    EmbeddingItem,
    EmbeddingProviderOptions,
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
    EmbeddingVector,
    ImageContent,
    LLMJsonFormat,
    LLMJsonSchemaFormat,
    LLMMessage,
    LLMResponse,
    LLMStructuredOutputError,
    LLMTextFormat,
    RefusalContent,
    TextContent,
    URLSource,
    parse_response,
    response_json,
    validate_response,
)


class _Summary(BaseModel):
    title: str
    count: int


def _text_response(text: str, *, finish_reason: str = "stop") -> LLMResponse:
    return LLMResponse(
        model="test-model",
        output=(LLMMessage(role="assistant", content=(TextContent(text=text),)),),
        finish_reason=finish_reason,  # type: ignore[arg-type]
    )


def test_structured_parse_and_validate_success() -> None:
    resp = _text_response('{"title": "ok", "count": 3}')
    parsed = resp.parse(_Summary)
    assert parsed == _Summary(title="ok", count=3)

    fmt = LLMJsonSchemaFormat.from_type(_Summary)
    assert resp.validate_output(fmt) == {"title": "ok", "count": 3}
    assert resp.validate_output(LLMJsonFormat()) == {"title": "ok", "count": 3}
    assert resp.validate_output(LLMTextFormat()) is None


def test_structured_output_error_kinds_and_security_guards() -> None:
    refusal = LLMResponse(
        model="m",
        output=(
            LLMMessage(
                role="assistant",
                content=(RefusalContent(text="nope"), TextContent(text='{"a":1}')),
            ),
        ),
        finish_reason="stop",
    )
    with pytest.raises(LLMStructuredOutputError) as exc:
        response_json(refusal)
    assert exc.value.kind == "refusal"

    with pytest.raises(LLMStructuredOutputError) as exc:
        response_json(_text_response('{"a": 1}', finish_reason="length"))
    assert exc.value.kind == "truncated"

    with pytest.raises(LLMStructuredOutputError) as exc:
        response_json(_text_response("   "))
    assert exc.value.kind == "no_text"

    # Reject duplicate JSON keys and NaN.
    with pytest.raises(LLMStructuredOutputError) as exc:
        response_json(_text_response('{"a": 1, "a": 2}'))
    assert exc.value.kind == "invalid_json"

    with pytest.raises(LLMStructuredOutputError) as exc:
        response_json(_text_response('{"a": NaN}'))
    assert exc.value.kind == "invalid_json"

    with pytest.raises(LLMStructuredOutputError) as exc:
        parse_response(_text_response('{"title": "ok", "count": "3"}'), _Summary)
    assert exc.value.kind == "schema_mismatch"

    # Reject remote $ref retrieval in JSON Schema validation.
    remote_schema = LLMJsonSchemaFormat(
        name="Remote",
        json_schema={
            "type": "object",
            "properties": {"x": {"$ref": "https://example.com/schema.json"}},
        },
    )
    with pytest.raises(LLMStructuredOutputError) as exc:
        validate_response(_text_response('{"x": 1}'), remote_schema)
    assert exc.value.kind == "schema_mismatch"


def test_embedding_request_text_tokens_and_multimodal() -> None:
    single_text = EmbeddingRequest(model="embed-1", input="hello")
    batch_text = EmbeddingRequest(model="embed-1", input=("a", "b"))
    single_tokens = EmbeddingRequest(model="embed-1", input=(1, 2, 3))
    batch_tokens = EmbeddingRequest(model="embed-1", input=((1, 2), (3, 4)))

    mm_item = EmbeddingItem(
        content=(
            TextContent(text="diagram"),
            ImageContent(source=URLSource(url="https://example.com/d.png")),
        )
    )
    single_mm = EmbeddingRequest(
        model="gemini-embedding-2",
        input=mm_item,
        task_type="RETRIEVAL_DOCUMENT",
        provider_options=EmbeddingProviderOptions(
            protocol="google.genai",
            values={"auto_truncate": True},
        ),
    )
    batch_mm = EmbeddingRequest(model="gemini-embedding-2", input=(mm_item, mm_item))

    assert single_text.input_count == 1
    assert batch_text.input_count == 2
    assert single_tokens.input_count == 1
    assert batch_tokens.input_count == 2
    assert single_mm.input_count == 1
    assert batch_mm.input_count == 2
    assert (
        EmbeddingRequest.model_validate(single_mm.model_dump(mode="json")) == single_mm
    )

    with pytest.raises(ValidationError):
        EmbeddingProviderOptions(protocol="google.genai", values={"task_type": "x"})


def test_embedding_response_invariants() -> None:
    resp = EmbeddingResponse(
        model="embed-1",
        data=(
            EmbeddingVector(index=0, embedding=(0, 1.5)),
            EmbeddingVector(index=1, embedding=(2.0, 3.0)),
        ),
        usage=EmbeddingUsage(input_tokens=4, total_tokens=4),
    )
    assert resp.vectors == ((0.0, 1.5), (2.0, 3.0))

    with pytest.raises(ValidationError):
        EmbeddingResponse(
            model="embed-1",
            data=(EmbeddingVector(index=1, embedding=(0.1,)),),
        )
    with pytest.raises(ValidationError):
        EmbeddingResponse(
            model="embed-1",
            data=(
                EmbeddingVector(index=0, embedding=(0.1, 0.2)),
                EmbeddingVector(index=1, embedding=(0.3,)),
            ),
        )


def test_package_import_isolation_and_minimal_top_level() -> None:
    assert autoagent.agent.__all__ == ["__version__"]
    for forbidden_sdk in ("openai", "anthropic", "google.genai", "litellm", "mcp"):
        assert forbidden_sdk not in sys.modules
