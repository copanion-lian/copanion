"""Base LLM client interface."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional


@dataclass
class CachePolicy:
    """Configuration for provider-side prompt caching.

    OpenAI / Azure cache automatically on prefix match — no header needed.
    Anthropic requires an explicit ``cache_control`` block on the last
    cacheable content; ``ttl_hint`` and ``scope`` are forwarded there.
    """

    enabled: bool = True
    ttl_hint: Literal["default", "1h"] = "default"
    scope: Literal["session", "global"] = "session"


class LLMClient(ABC):
    """Abstract base class for LLM clients."""

    @abstractmethod
    async def call(
        self,
        system_prompt: str,
        messages: List[Dict[str, str]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        cache_policy: Optional[CachePolicy] = None,
        thinking_policy: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Call the LLM.

        Args:
            system_prompt: System prompt
            messages: List of messages in conversation
            tools: List of available tools
            temperature: Temperature parameter
            max_tokens: Maximum tokens in response
            cache_policy: Prompt-cache policy. OpenAI/Azure use
                auto-prefix caching and ignore it; Anthropic uses it to
                place ``cache_control`` markers.
            thinking_policy: Reasoning / extended-thinking config.
                ``ThinkingPolicy`` instance or ``None``.

        Returns:
            Response dictionary with keys:
                - content: Response text
                - tool_calls: List of tool calls (if any)
                - usage: Token usage dict. Standardised fields:
                    * input_tokens (int)
                    * output_tokens (int)
                    * cached_input_tokens (int, default 0)
                    * cache_creation_tokens (int, default 0)
                    * reasoning_tokens (int, default 0)
        """
        pass

    @abstractmethod
    async def call_with_vision(
        self,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        image_path: Optional[str] = None,
        image_url: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Call the LLM with vision capabilities.

        Args:
            system_prompt: System prompt
            messages: List of messages in conversation
            image_path: Path to local image file
            image_url: URL of image
            tools: List of available tools
            temperature: Temperature parameter
            max_tokens: Maximum tokens in response

        Returns:
            Response dictionary with keys:
                - content: Response text
                - tool_calls: List of tool calls (if any)
                - usage: Token usage information
        """
        pass

    @abstractmethod
    def validate_config(self) -> bool:
        """Validate LLM configuration.

        Returns:
            True if configuration is valid
        """
        pass
