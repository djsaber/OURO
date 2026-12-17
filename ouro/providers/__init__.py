"""Concrete provider adapters and their construction factory."""

from typing import TYPE_CHECKING, Any

from ouro.providers.factory import build_runtime_adapter
from ouro.providers.faux import FauxProvider

if TYPE_CHECKING:
    from ouro.providers.anthropic_messages.adapter import AnthropicMessagesProvider
    from ouro.providers.openai_chat_completions.adapter import OpenAIChatCompletionsProvider
    from ouro.providers.openai_responses.adapter import OpenAIResponsesProvider

__all__ = [
    "AnthropicMessagesProvider",
    "FauxProvider",
    "OpenAIChatCompletionsProvider",
    "OpenAIResponsesProvider",
    "build_runtime_adapter",
]


def __getattr__(name: str) -> Any:
    """Keep package-level imports available without loading every HTTP protocol."""
    if name == "AnthropicMessagesProvider":
        from ouro.providers.anthropic_messages.adapter import AnthropicMessagesProvider

        return AnthropicMessagesProvider
    if name == "OpenAIChatCompletionsProvider":
        from ouro.providers.openai_chat_completions.adapter import OpenAIChatCompletionsProvider

        return OpenAIChatCompletionsProvider
    if name == "OpenAIResponsesProvider":
        from ouro.providers.openai_responses.adapter import OpenAIResponsesProvider

        return OpenAIResponsesProvider
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
