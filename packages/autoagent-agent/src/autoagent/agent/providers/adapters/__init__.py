"""Protocol adapters for HTTPLLMProvider."""

from autoagent.agent.providers.adapters.chat_completions import ChatCompletionsAdapter
from autoagent.agent.providers.adapters.responses import ResponsesAdapter

__all__ = ["ChatCompletionsAdapter", "ResponsesAdapter"]
