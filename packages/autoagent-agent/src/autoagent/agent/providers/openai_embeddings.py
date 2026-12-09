"""OpenAI-compatible Embeddings protocol adapter."""

from collections.abc import Mapping
from typing import Any

from autoagent.agent.models import (
    EmbeddingItem,
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
    EmbeddingVector,
    TextContent,
)
from autoagent.agent.providers._openai_common import (
    parse_openai_error,
    resolve_response_model,
)
from autoagent.agent.providers.base import (
    HTTPRequestSpec,
    collect_provider_options,
    extract_request_id,
    merge_provider_options,
)
from autoagent.agent.providers.errors import (
    ProviderError,
    ProviderProtocolError,
    ProviderUnsupportedError,
)


class OpenAIEmbeddingsAdapter:
    """Stateless adapter for OpenAI-compatible Embeddings APIs."""

    protocol: str = "openai.embeddings"

    def __init__(
        self,
        *,
        path: str = "/embeddings",
        headers: Mapping[str, str] | None = None,
        query: Mapping[str, Any] | None = None,
    ) -> None:
        self._path = path
        self._headers = dict(headers) if headers is not None else {}
        self._query = dict(query) if query is not None else {}

    def build_request(
        self, request: EmbeddingRequest, *, provider_id: str | None = None
    ) -> HTTPRequestSpec:
        if request.task_type is not None:
            raise ProviderUnsupportedError(
                "OpenAI-compatible Embeddings API does not support task_type",
                provider_id=provider_id,
                protocol=self.protocol,
            )

        body: dict[str, Any] = {
            "model": request.model,
            "input": self._encode_input(request.input, provider_id),
        }
        for attr in ("dimensions", "encoding_format", "user"):
            val = getattr(request, attr)
            if val is not None:
                body[attr] = val

        body = merge_provider_options(
            body,
            request.provider_options,
            protocol=self.protocol,
            provider_id=provider_id,
        )
        return HTTPRequestSpec(
            method="POST",
            path=self._path,
            json_body=body,
            headers=dict(self._headers),
            query=dict(self._query),
        )

    def parse_response(
        self,
        payload: dict[str, Any],
        *,
        request: EmbeddingRequest,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> EmbeddingResponse:
        request_id = extract_request_id(response_headers)
        raw_data = payload.get("data")
        if not isinstance(raw_data, list):
            raise ProviderProtocolError(
                "Embeddings response missing 'data' list",
                provider_id=provider_id,
                protocol=self.protocol,
                request_id=request_id,
            )

        vectors: list[EmbeddingVector] = []
        for entry in raw_data:
            if not isinstance(entry, dict):
                raise ProviderProtocolError(
                    "Embeddings data entry must be an object",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )
            index, raw_emb = entry.get("index"), entry.get("embedding")
            if not isinstance(index, int) or isinstance(index, bool):
                raise ProviderProtocolError(
                    "Embeddings data entry missing integer 'index'",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )
            if isinstance(raw_emb, str):
                values: tuple[float, ...] | str = raw_emb
            elif isinstance(raw_emb, list) and all(
                isinstance(x, (int, float)) and not isinstance(x, bool) for x in raw_emb
            ):
                values = tuple(float(x) for x in raw_emb)
            else:
                raise ProviderProtocolError(
                    "Embeddings data entry 'embedding' must be a list of numbers or string",
                    provider_id=provider_id,
                    protocol=self.protocol,
                    request_id=request_id,
                )
            vectors.append(EmbeddingVector(index=index, values=values))

        raw_usage = payload.get("usage")
        usage = (
            EmbeddingUsage(
                input_tokens=raw_usage.get("prompt_tokens"),
                total_tokens=raw_usage.get("total_tokens"),
                native=dict(raw_usage),
            )
            if isinstance(raw_usage, dict)
            else None
        )
        overrides = collect_provider_options(
            request.provider_options, protocol=self.protocol, provider_id=provider_id
        )
        return EmbeddingResponse(
            model=resolve_response_model(
                payload.get("model"),
                request_model=request.model,
                overrides=overrides,
            ),
            vectors=tuple(vectors),
            usage=usage,
            provider_metadata={"request_id": request_id} if request_id else {},
        )

    def parse_error(
        self,
        status_code: int,
        payload: Any,
        *,
        provider_id: str | None = None,
        response_headers: Mapping[str, str] | None = None,
    ) -> ProviderError:
        return parse_openai_error(
            status_code,
            payload,
            protocol=self.protocol,
            provider_id=provider_id,
            response_headers=response_headers,
        )

    def _encode_input(self, value: Any, provider_id: str | None) -> str | list[str]:
        if isinstance(value, str):
            return value
        if isinstance(value, EmbeddingItem):
            return self._encode_item(value, provider_id)
        return [
            entry if isinstance(entry, str) else self._encode_item(entry, provider_id)
            for entry in value
        ]

    def _encode_item(self, item: EmbeddingItem, provider_id: str | None) -> str:
        texts: list[str] = []
        for part in item.content:
            if not isinstance(part, TextContent):
                raise ProviderUnsupportedError(
                    "OpenAI-compatible Embeddings adapter does not support multimodal input",
                    provider_id=provider_id,
                    protocol=self.protocol,
                )
            texts.append(part.text)
        return "".join(texts)
