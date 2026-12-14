"""Call either standard HTTP adapter directly, using an offline mock server."""

import asyncio

import httpx

from autoagent.agent.models import LLMMessage, LLMRequest, TextContent
from autoagent.agent.providers import HTTPLLMProvider
from autoagent.agent.providers.adapters import ChatCompletionsAdapter, ResponsesAdapter


def mock_server(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/chat/completions"):
        return httpx.Response(
            200,
            json={
                "id": "chat-demo",
                "model": "demo",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )
    return httpx.Response(
        200,
        json={
            "id": "response-demo",
            "model": "demo",
            "status": "completed",
            "output": [
                {
                    "id": "message-demo",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "Hello"}],
                }
            ],
        },
    )


async def main() -> None:
    request = LLMRequest(
        model="demo",
        input=[LLMMessage(role="user", content=[TextContent(text="Say hello")])],
    )
    async with httpx.AsyncClient(
        base_url="https://example.invalid/v1/",
        transport=httpx.MockTransport(mock_server),
    ) as client:
        for adapter in (ChatCompletionsAdapter(), ResponsesAdapter()):
            provider = HTTPLLMProvider(adapter, client=client)
            response = await provider.ainvoke(request)
            print(type(adapter).__name__, response.text)


if __name__ == "__main__":
    asyncio.run(main())
