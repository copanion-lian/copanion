"""Synchronous LLM helper for scripts and subprocesses.

Provides a simple ``sync_chat()`` function that reuses the framework's
:class:`OpenAIClient` provider/auth logic (OpenAI, Azure API-Key,
Azure Entra ID — and any future providers added there).

This is the counterpart of the async ``OpenAIClient.call()`` used by the
agent loop.  Use it from validation scripts, CLI tools, or any context
that runs **synchronously** outside the main async event loop.

Usage::

    from copanion.llm.sync_helper import sync_chat

    answer = sync_chat("Is this a survey paper? Reply SURVEY or RESEARCH.")
    if answer is None:
        ...  # LLM unavailable — fall back to heuristics
"""

from __future__ import annotations

import os
from typing import Optional

from loguru import logger

# Lazy singleton — initialised on first call.
_client = None
_model: str = ""
_init_done = False


def _ensure_client():
    """Create a lightweight :class:`OpenAIClient` singleton (sync side only)."""
    global _client, _model, _init_done
    if _init_done:
        return _client, _model

    try:
        from copanion.llm.openai_client import OpenAIClient

        oc = OpenAIClient(
            api_key=os.environ.get("OPENAI_API_KEY", ""),
            model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
            base_url=os.environ.get("OPENAI_BASE_URL", ""),
            api_type=os.environ.get("API_TYPE", "APIKey"),
            azure_api_version=os.environ.get(
                "AZURE_API_VERSION", "2024-12-01-preview"
            ),
            timeout=30,
            max_retries=1,
            # Lightweight defaults — not managing a full conversation.
            max_context_tokens=4096,
            max_output_tokens=64,
        )
        _client = oc.client  # sync OpenAI / AzureOpenAI instance
        _model = oc.model
        _init_done = True
        logger.debug("sync_helper: OpenAIClient initialised (model={})", _model)
    except Exception as exc:
        logger.debug("sync_helper: client init failed (will retry next call): {}", exc)
        _client = None
        _model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")

    return _client, _model


def sync_chat(
    prompt: str,
    *,
    max_tokens: int = 10,
    temperature: float = 0,
    system: Optional[str] = None,
) -> Optional[str]:
    """Send a single prompt to the LLM and return the text response.

    Returns ``None`` when the LLM is unavailable or the call fails so
    that callers can fall back to heuristics.

    This function shares the same provider/auth configuration as the
    main agent (via :class:`OpenAIClient`).  Adding a new provider
    (e.g. GLM, Claude) in ``openai_client.py`` automatically makes it
    available here.

    Args:
        prompt: User message content.
        max_tokens: Maximum response tokens (keep small for classification).
        temperature: Sampling temperature (0 for deterministic).
        system: Optional system message prepended to the conversation.
    """
    client, model = _ensure_client()
    if client is None:
        return None

    messages: list[dict] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    try:
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        return resp.choices[0].message.content.strip()
    except Exception as exc:
        logger.debug("sync_helper: chat call failed: {}", exc)
        return None
