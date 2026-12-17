"""Shared client factory and helpers for vision tools.

Both ``text_to_image`` and ``image_to_text`` need OpenAI / Azure /
EntraID clients. This module provides:

- ``build_openai_client()`` — single source of truth for credential
  detection and client construction (sync or async).
- ``supports_images_api()`` — endpoint probe for ``/v1/images/generations``.
- ``call_with_retry()`` — exponential-backoff retry for transient errors,
  extracted from ``OpenAIClient`` so vision tools get the same resilience.
- ``record_usage()`` — usage-callback helper so vision-tool token
  consumption is tracked in the same cost dashboard as the main LLM.
"""

import asyncio
import os
import random
from typing import Any, Callable, Optional

from loguru import logger
from copanion.utils.azure_auth import token_scope_for_endpoint


def build_openai_client(
    endpoint: str,
    api_key: str,
    api_type: str = "APIKey",
    azure_api_version: str = "2024-12-01-preview",
    *,
    async_: bool = False,
    timeout: float = 300.0,
    max_retries: int = 0,
    allow_static_token: bool = True,
):
    """Build a sync or async OpenAI / AzureOpenAI client.

    Args:
        endpoint: Base URL for the API.
        api_key: API key (ignored for EntraID).
        api_type: ``"APIKey"`` or ``"EntraID"``.
        azure_api_version: Azure API version string.
        async_: If True, return an async client variant.
        timeout: Per-request timeout in seconds. The SDK's default of
            ~600 s is too generous for an interactive agent — a single
            chronically-throttled call hangs the event loop for 10 min
            before any retry kicks in. 300 s (5 min) is the sweet spot:
            long enough for image generation (which can legitimately
            take 1–3 min on a busy endpoint) but short enough that the
            outer ``call_with_retry`` (3 attempts × ~10 s backoff)
            stays bounded to ~16 min worst case.
        max_retries: SDK-internal retry count. Default ``0`` because
            ``call_with_retry`` is the single source of truth for
            retries — letting the SDK retry too multiplies wall time
            by ~3× without surfacing progress to the agent stream.

    Returns:
        An ``OpenAI`` / ``AzureOpenAI`` (sync) or
        ``AsyncOpenAI`` / ``AsyncAzureOpenAI`` (async) instance.
    """
    from openai import AsyncAzureOpenAI, AsyncOpenAI, AzureOpenAI, OpenAI

    if api_type == "EntraID":
        static_token = os.getenv("AZURE_OPENAI_TOKEN", "").strip() if allow_static_token else ""
        cls = AsyncAzureOpenAI if async_ else AzureOpenAI
        if static_token:
            return cls(
                azure_endpoint=endpoint,
                azure_ad_token=static_token,
                api_version=azure_api_version,
                timeout=timeout,
                max_retries=max_retries,
            )

        from azure.identity import (
            AzureCliCredential,
            ChainedTokenCredential,
            ManagedIdentityCredential,
            get_bearer_token_provider,
        )

        credential = ChainedTokenCredential(
            AzureCliCredential(),
            ManagedIdentityCredential(),
        )
        token_provider = get_bearer_token_provider(
            credential,
            token_scope_for_endpoint(endpoint),
        )
        return cls(
            azure_endpoint=endpoint,
            azure_ad_token_provider=token_provider,
            api_version=azure_api_version,
            timeout=timeout,
            max_retries=max_retries,
        )

    is_azure = (
        "azure" in endpoint.lower()
        or "cognitiveservices" in endpoint.lower()
    )
    if is_azure:
        cls = AsyncAzureOpenAI if async_ else AzureOpenAI
        return cls(
            azure_endpoint=endpoint,
            api_key=api_key,
            api_version=azure_api_version,
            timeout=timeout,
            max_retries=max_retries,
        )

    cls = AsyncOpenAI if async_ else OpenAI
    return cls(
        api_key=api_key,
        base_url=endpoint,
        timeout=timeout,
        max_retries=max_retries,
    )


def supports_images_api(
    endpoint: str,
    api_type: str = "APIKey",
) -> bool:
    """Check whether the endpoint has ``/v1/images/generations``.

    Native OpenAI and Azure OpenAI expose this endpoint.  Aggregators
    like OpenRouter, Together, Ollama, and other chat-completions-only
    providers do NOT — they route image-capable models through
    ``/v1/chat/completions`` instead.
    """
    ep = endpoint.lower()
    if "azure" in ep or "cognitiveservices" in ep:
        return True
    if "api.openai.com" in ep:
        return True
    if api_type == "EntraID":
        return True
    return False


# ── Retry helper ──────────────────────────────────────────────────────

def _is_retryable(exc: Exception) -> bool:
    """Check whether an exception is worth retrying (transient)."""
    import openai

    if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError)):
        return True
    if isinstance(exc, openai.RateLimitError):
        return True
    if isinstance(exc, openai.InternalServerError):
        return True
    try:
        import httpx
        if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)):
            return True
    except ImportError:
        pass
    if isinstance(exc, openai.APIStatusError) and exc.status_code in (429, 500, 502, 503, 529):
        return True
    return False


async def call_with_retry(
    api_coro_factory: Callable,
    *,
    max_retries: int = 3,
    label: str = "vision API",
    retry_rate_limits_forever: bool = False,
) -> Any:
    """Execute an async API call with exponential backoff retry.

    Args:
        api_coro_factory: Zero-arg callable returning an awaitable.
            Called each retry to get a fresh coroutine.
        max_retries: Maximum number of attempts.
        label: Human-readable label for log messages.
        retry_rate_limits_forever: Keep 429 cooldowns inside the tool without
            consuming the bounded retry allowance for other transient errors.

    Returns:
        The API response.
    """
    last_exc: Optional[Exception] = None
    attempt = 1
    rate_limit_attempt = 0
    while attempt <= max_retries:
        try:
            return await api_coro_factory()
        except Exception as e:
            last_exc = e
            if retry_rate_limits_forever and getattr(e, "status_code", None) == 429:
                from copanion.llm.openai_client import _provider_retry_after

                rate_limit_attempt += 1
                provider_delay = _provider_retry_after(e)
                delay = max(1.0, provider_delay) if provider_delay is not None else (
                    min(2 ** min(rate_limit_attempt, 6), 60) + random.random()
                )
                logger.warning(
                    f"{label} rate limited (429); waiting {delay:.1f}s "
                    f"before retry {rate_limit_attempt} (no rate-limit retry cap)."
                )
                await asyncio.sleep(delay)
                continue
            if not _is_retryable(e) or attempt == max_retries:
                raise
            delay = min(2 ** attempt + random.random(), 60)
            logger.warning(
                f"{label} attempt {attempt}/{max_retries} failed "
                f"({type(e).__name__}: {e!s:.200}). "
                f"Retrying in {delay:.1f}s..."
            )
            await asyncio.sleep(delay)
            attempt += 1
    raise last_exc  # type: ignore[misc]


# ── Usage tracking ────────────────────────────────────────────────────

def record_usage(
    response: Any,
    on_usage: Optional[Callable] = None,
    model: str = "",
) -> None:
    """Extract and report token usage from an API response.

    Works with three response shapes:

    1. **Chat completions** (``chat.completions.create``) — uses
       ``prompt_tokens`` / ``completion_tokens`` and optional
       ``prompt_tokens_details.cached_tokens`` /
       ``completion_tokens_details.reasoning_tokens``.
    2. **Images API** (``images.generate`` / ``images.edit`` for
       ``gpt-image-*`` family) — uses ``input_tokens`` /
       ``output_tokens`` plus
       ``input_tokens_details.{text_tokens, image_tokens, cached_tokens}``.
       Image input tokens (reference images on edit) are billed at the
       higher ``image_input`` rate; we pass them through separately so
       ``estimate_cost`` can apply the right per-token price.
    3. **Anything else** — silently no-ops if no ``usage`` attribute.

    If *on_usage* is ``None`` the call is a no-op.

    Args:
        response: The raw OpenAI SDK response object.
        on_usage: Callback
            ``(prompt_tokens, completion_tokens, **kw)``.
        model: Model name passed through to the callback.
    """
    if on_usage is None:
        return
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    try:
        # Total input/output tokens — Chat API uses prompt/completion;
        # Images API uses input/output. Try both, prefer the one set.
        prompt = (
            getattr(usage, "prompt_tokens", 0)
            or getattr(usage, "input_tokens", 0)
            or 0
        )
        completion = (
            getattr(usage, "completion_tokens", 0)
            or getattr(usage, "output_tokens", 0)
            or 0
        )

        # Cached + per-modality input breakdown.
        cached_input = 0
        image_input = 0
        # Chat API key
        details = getattr(usage, "prompt_tokens_details", None)
        # Images API key (some SDK versions; fall back as needed)
        if details is None:
            details = getattr(usage, "input_tokens_details", None)
        if details is not None:
            cached_input = getattr(details, "cached_tokens", 0) or 0
            # Images API breaks input into text_tokens + image_tokens.
            # When present, image_tokens is a strict subset of `prompt`
            # (= input_tokens) and is billed at the higher image rate.
            image_input = getattr(details, "image_tokens", 0) or 0

        reasoning = 0
        comp_details = getattr(usage, "completion_tokens_details", None)
        if comp_details is not None:
            reasoning = getattr(comp_details, "reasoning_tokens", 0) or 0

        on_usage(
            prompt,
            completion,
            cached_input_tokens=cached_input,
            cache_creation_tokens=0,
            reasoning_tokens=reasoning,
            image_input_tokens=image_input,
            model=model,
        )
    except Exception as e:
        logger.debug(f"Vision tool usage callback error: {e}")
