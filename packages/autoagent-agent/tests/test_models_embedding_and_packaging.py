"""Unit tests for embedding models and package import isolation."""

import subprocess
import sys

import pytest
from pydantic import ValidationError

from autoagent.agent.models import (
    EmbeddingItem,
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
    EmbeddingVector,
    ImageContent,
    LLMProviderOptions,
    TextContent,
    URLSource,
)


def test_embedding_request_single_and_batch_round_trip() -> None:
    multimodal_item = EmbeddingItem(
        content=(
            TextContent(text="caption"),
            ImageContent(source=URLSource(url="https://example.com/cat.png")),
        )
    )
    options = (
        LLMProviderOptions(
            protocol="google.genai",
            values={"output_dimensionality": 256},
        ),
    )

    requests = (
        EmbeddingRequest(model="text-embedding-3-small", input="hello world"),
        EmbeddingRequest(model="gemini-embedding", input=multimodal_item),
        EmbeddingRequest(
            model="text-embedding-3-small",
            input=("first", "second"),
            dimensions=256,
            encoding_format="float",
            task_type="RETRIEVAL_DOCUMENT",
            user="user-1",
            provider_options=options,
        ),
        EmbeddingRequest(
            model="gemini-embedding",
            input=("plain text", multimodal_item),
            provider_options=options,
        ),
    )

    assert requests[0].input == "hello world"
    for req in requests:
        assert EmbeddingRequest.model_validate(req.model_dump(mode="json")) == req
        assert EmbeddingRequest.model_validate_json(req.model_dump_json()) == req


def test_embedding_validation_rejects_empty_item_or_batch() -> None:
    with pytest.raises(ValidationError):
        EmbeddingItem(content=())

    with pytest.raises(ValidationError):
        EmbeddingRequest(model="embed", input=())


def test_embedding_response_round_trip() -> None:
    resp = EmbeddingResponse(
        model="text-embedding-3-small",
        vectors=(
            EmbeddingVector(index=0, values=(0.1, -0.2, 0.3)),
            EmbeddingVector(index=1, values="AAAA"),
        ),
        usage=EmbeddingUsage(input_tokens=12, total_tokens=12, native={"billed": 12}),
        provider_metadata={"batch_id": "b1"},
    )

    assert EmbeddingResponse.model_validate(resp.model_dump(mode="json")) == resp
    assert EmbeddingResponse.model_validate_json(resp.model_dump_json()) == resp


def test_import_isolation_in_clean_subprocess() -> None:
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
assert "LLMRequest" in models.__all__
assert "RefusalContent" not in models.__all__
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
