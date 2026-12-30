"""Create and consume native Agent model objects without a runtime."""

from autoagent.agent.models import LLMMessage, LLMRequest, TextContent

request = LLMRequest(
    model="demo",
    input=[LLMMessage(role="user", content=[TextContent(text="Hello")])],
)
print(request.model_dump_json(indent=2))
