"""OpenAI LLM client implementation."""

import asyncio
import base64
import copy
import json
import math
import os
import random
import re
import time
from email.utils import parsedate_to_datetime
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

import httpx
from loguru import logger
from copanion.utils.azure_auth import token_scope_for_endpoint
from openai import AsyncOpenAI, OpenAI, AsyncAzureOpenAI, AzureOpenAI, Timeout

from copanion.llm.base import CachePolicy, LLMClient
from copanion.llm.model_selection import (
    DEFAULT_MAX_CONTEXT_TOKENS,
    DEFAULT_MAX_OUTPUT_TOKENS,
    current_reasoning_effort_override,
    known_token_limits,
)
from copanion.core.exceptions import ContentFilterError, ContextLengthExceededError, LLMError, VisionNotSupportedError
from copanion.utils.config import get_settings


_TEMPERATURE_UNSUPPORTED_ENDPOINTS: set[str] = set()


def clear_temperature_support_cache() -> None:
    """Forget runtime temperature capability probes (primarily for tests)."""
    _TEMPERATURE_UNSUPPORTED_ENDPOINTS.clear()


def _humanize_provider_error(exc: Exception) -> str:
    """Extract the human-readable parts of a (possibly deeply nested)
    provider error message.

    OpenAI-compatible aggregators like OpenRouter wrap upstream errors
    in JSON so the surface message looks like::

        Error code: 429 - {'error': {'message': 'Provider returned
        error', 'code': 429, 'metadata': {'raw': '<helpful text>',
        'provider_name': 'Io Net', 'is_byok': False}}, ...}

    The actionable advice ("retry shortly, or add your own key…") is
    inside ``metadata.raw`` — we surface that on a single line so log
    readers / users see the fix without having to parse JSON.
    Returns the original ``str(exc)`` unchanged when no friendlier
    extract is possible.
    """
    raw = str(exc)
    if not raw:
        return raw
    # Find the first '{' and try to parse from there. Provider-error
    # blobs are usually appended after a "Error code: N - " prefix.
    brace = raw.find("{")
    if brace < 0:
        return raw
    body = raw[brace:]
    # The OpenAI SDK uses ``repr(dict)`` style ('error': '...') which
    # JSON.loads can't parse directly. Convert single→double quotes
    # carefully (avoiding inner apostrophes inside string values).
    parts: List[str] = []
    try:
        # Try strict JSON first.
        doc = json.loads(body)
    except json.JSONDecodeError:
        try:
            # Fallback: tolerant single→double quote swap. ast.literal_eval
            # handles Python-repr dicts safely (no code execution).
            import ast
            doc = ast.literal_eval(body)
        except (SyntaxError, ValueError):
            return raw
    if not isinstance(doc, dict):
        return raw
    err = doc.get("error", doc) if isinstance(doc.get("error"), dict) else doc
    msg = err.get("message")
    if isinstance(msg, str) and msg:
        parts.append(msg)
    metadata = err.get("metadata") if isinstance(err, dict) else None
    if isinstance(metadata, dict):
        provider = metadata.get("provider_name")
        if provider:
            parts.append(f"provider={provider}")
        # Most actionable text lives in metadata.raw.
        raw_text = metadata.get("raw")
        if isinstance(raw_text, str) and raw_text and raw_text not in (msg or ""):
            parts.append(raw_text)
    code = err.get("code")
    prefix = ""
    if code:
        prefix = f"[{code}] "
    # Fall back to original if we found nothing useful.
    if not parts:
        return raw
    return prefix + " — ".join(parts)


def _is_provider_overload(exc: Exception) -> bool:
    """Recognize transient stream failures without inventing an HTTP status."""
    import openai

    if not isinstance(exc, openai.APIError):
        return False
    if getattr(exc, "status_code", None) is not None:
        return False
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict):
            code = str(error.get("code", "")).lower()
            if code in {"invalid_request_error", "content_filter", "insufficient_quota",
                        "billing_hard_limit_reached", "authentication_error"}:
                return False
            if code in {"server_error", "internal_server_error", "service_unavailable",
                        "overloaded", "server_overloaded", "500", "502", "503", "529"}:
                return True
    return bool(re.search(
        r"server is overloaded|server is not ready|server is overloaded or not ready|service temporarily unavailable",
        str(exc), re.IGNORECASE,
    ))


def _public_provider_error(exc: Exception, api_key: Optional[str] = None) -> str:
    """Format an actionable error without reflecting rejected credentials."""
    if getattr(exc, "status_code", None) in (401, 403, 407):
        return "Provider rejected the credentials or denied access"
    message = _humanize_provider_error(exc)
    if api_key:
        message = message.replace(api_key, "[redacted]")
    return message


def _log_provider_error(exc: Exception, *, label: str, api_key: Optional[str] = None) -> None:
    """Record diagnostic metadata. Provider response text can echo credentials."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {})
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else {}
    code = error.get("code") if isinstance(error, dict) else None

    def safe_value(value: str) -> str:
        return value.replace(api_key, "[redacted]") if api_key else value

    details = {
        "label": label,
        "exception_type": type(exc).__name__,
        "status_code": getattr(exc, "status_code", None),
        "response_http_status": getattr(response, "status_code", None),
        "headers": {
            key: safe_value(headers[key]) for key in (
                "x-request-id", "apim-request-id", "x-ms-request-id", "retry-after",
                "retry-after-ms", "x-ms-retry-after-ms", "content-type",
            ) if key in headers
        },
        "error_body": {"code": safe_value(code)} if isinstance(code, str) else {},
    }
    logger.warning("Provider error details: {}", json.dumps(details))


def _endpoint_origin(base_url: str) -> str:
    """Only the origin is needed to identify the provider in logs."""
    try:
        return str(httpx.URL(base_url).copy_with(userinfo=b"", path="/", query=None, fragment=None))
    except (ValueError, httpx.InvalidURL):
        return "<invalid endpoint>"


def _is_provider_rate_limit(exc: Exception) -> bool:
    """Recognize HTTP and in-stream quota throttling, including SDK APIError."""
    import openai

    if getattr(exc, "status_code", None) == 429:
        return True
    if not isinstance(exc, openai.APIError):
        return False
    # HTTP errors with another status retain their original classification.
    if getattr(exc, "status_code", None) is not None:
        return False
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict):
            code = str(error.get("code", "")).lower()
            if code in {"insufficient_quota", "billing_hard_limit_reached"}:
                return False
            if code in {"429", "rate_limit_exceeded", "ratelimitexceeded", "too_many_requests"}:
                return True
    return bool(re.search(
        r"exceeded token rate limit|token limit is exceeded|rate[ _-]?limit(?: is)? exceeded|rate_limit_exceeded",
        str(exc), re.IGNORECASE,
    ))


def _provider_retry_after(exc: Exception) -> Optional[float]:
    """Read server cooldowns without shortening them to the backoff cap."""
    headers = getattr(getattr(exc, "response", None), "headers", {})
    delays = []
    for name, scale in (("retry-after-ms", 0.001), ("x-ms-retry-after-ms", 0.001),
                        ("retry-after", 1.0)):
        value = headers.get(name)
        if value is None:
            continue
        try:
            delay = float(value) * scale
        except (ValueError, TypeError):
            if name != "retry-after":
                continue
            try:
                delay = parsedate_to_datetime(value).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                continue
        if math.isfinite(delay) and delay >= 0:
            delays.append(delay)
    if delays:
        return max(delays)
    # TRAPI may expose the cooldown only in the 429 error message.
    if _is_provider_rate_limit(exc):
        match = re.search(r"(?:try again in|retry after)\s+(\d+(?:\.\d+)?)\s*seconds?\b",
                          _humanize_provider_error(exc), re.IGNORECASE)
        if match:
            delay = float(match.group(1))
            if math.isfinite(delay):
                return delay
    return None


def _extract_usage(response: Any) -> Dict[str, int]:
    """Pull standardized usage from Chat Completions or Responses.

    OpenAI / Azure surface prompt-cache hits under
    ``usage.prompt_tokens_details.cached_tokens`` and reasoning tokens
    under ``usage.completion_tokens_details.reasoning_tokens``. Absent
    fields default to 0 so callers never have to worry about None.
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_input_tokens": 0,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 0,
        }

    prompt = getattr(usage, "prompt_tokens", None)
    if prompt is None:
        prompt = getattr(usage, "input_tokens", 0)
    completion = getattr(usage, "completion_tokens", None)
    if completion is None:
        completion = getattr(usage, "output_tokens", 0)
    prompt = prompt or 0
    completion = completion or 0
    total = getattr(usage, "total_tokens", 0) or 0

    cached = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details is None:
        details = getattr(usage, "input_tokens_details", None)
    if details is not None:
        cached = getattr(details, "cached_tokens", 0) or 0

    reasoning = 0
    comp_details = getattr(usage, "completion_tokens_details", None)
    if comp_details is None:
        comp_details = getattr(usage, "output_tokens_details", None)
    if comp_details is not None:
        reasoning = getattr(comp_details, "reasoning_tokens", 0) or 0

    return {
        # Legacy field names (kept for callers still reading them directly).
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        # Standardized names (consumed by the cache tracker and
        # any provider-neutral telemetry).
        "input_tokens": prompt,
        "output_tokens": completion,
        "cached_input_tokens": cached,
        "cache_creation_tokens": 0, # OpenAI doesn't distinguish creation vs reuse
        "reasoning_tokens": reasoning,
    }


def _responses_tool(tool: Dict[str, Any]) -> Dict[str, Any]:
    """Translate a Chat Completions function tool to Responses format."""
    if tool.get("type") != "function":
        return dict(tool)
    function = tool.get("function")
    if not isinstance(function, dict):
        return dict(tool)
    translated: Dict[str, Any] = {
        "type": "function",
        "name": str(function.get("name") or ""),
        "description": str(function.get("description") or ""),
        "parameters": function.get("parameters") or {
            "type": "object",
            "properties": {},
        },
    }
    if "strict" in function:
        translated["strict"] = bool(function["strict"])
    return translated


def _response_item_dict(item: Any) -> Dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    model_dump = getattr(item, "model_dump", None)
    if callable(model_dump):
        value = model_dump(exclude_none=True)
        if isinstance(value, dict):
            return value
    return {
        key: value
        for key in ("type", "id", "encrypted_content", "summary")
        if (value := getattr(item, key, None)) is not None
    }


def _responses_input(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Translate Chat Completions history into stateless Responses input."""
    translated: List[Dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role") or "")
        if role in {"system", "developer"}:
            continue

        if role == "assistant":
            details = message.get("reasoning_details") or []
            if not isinstance(details, list):
                details = [details]
            for detail in details:
                reasoning = _response_item_dict(detail)
                if reasoning.get("type") == "reasoning":
                    translated.append(reasoning)

            content = message.get("content")
            if content:
                translated.append({"role": "assistant", "content": content})

            for tool_call in message.get("tool_calls") or []:
                function = tool_call.get("function") or {}
                name = function.get("name") or tool_call.get("name") or ""
                arguments = function.get("arguments", tool_call.get("input", "{}"))
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, separators=(",", ":"))
                call_id = tool_call.get("call_id") or tool_call.get("id")
                translated.append(
                    {
                        "type": "function_call",
                        "call_id": str(call_id or ""),
                        "name": str(name),
                        "arguments": arguments,
                    }
                )
            continue

        if role == "tool":
            output = message.get("content", "")
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False)
            translated.append(
                {
                    "type": "function_call_output",
                    "call_id": str(message.get("tool_call_id") or ""),
                    "output": output,
                }
            )
            continue

        translated.append(
            {
                "role": role or "user",
                "content": message.get("content", ""),
            }
        )
    return translated


def _parse_responses_output(response: Any) -> Dict[str, Any]:
    """Normalize a Responses result to Copanion's provider-neutral shape."""
    content = str(getattr(response, "output_text", "") or "")
    tool_calls: List[Dict[str, Any]] = []
    reasoning_details: List[Dict[str, Any]] = []
    reasoning_text: List[str] = []

    for item in getattr(response, "output", None) or []:
        item_type = str(getattr(item, "type", "") or "")
        if item_type == "reasoning":
            raw = _response_item_dict(item)
            reasoning = {
                key: raw[key]
                for key in ("type", "id", "encrypted_content", "summary")
                if key in raw and raw[key] is not None
            }
            reasoning_details.append(reasoning)
            for part in raw.get("summary") or []:
                text = (
                    part.get("text")
                    if isinstance(part, dict)
                    else getattr(part, "text", None)
                )
                if text:
                    reasoning_text.append(str(text))
            continue
        if item_type == "function_call":
            tool_calls.append(
                {
                    "id": str(
                        getattr(item, "call_id", None)
                        or getattr(item, "id", "")
                    ),
                    "name": str(getattr(item, "name", "") or ""),
                    "input": str(getattr(item, "arguments", "{}") or "{}"),
                }
            )
            continue
        if item_type == "message" and not content:
            chunks: List[str] = []
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", "") in {"output_text", "text"}:
                    text = getattr(part, "text", None)
                    if text:
                        chunks.append(str(text))
            content = "\n".join(chunks)

    return {
        "id": str(getattr(response, "id", "") or ""),
        "content": content,
        "reasoning_content": "\n".join(reasoning_text),
        "reasoning_replay": "",
        "reasoning_details": reasoning_details or None,
        "finish_reason": str(getattr(response, "status", "") or ""),
        "tool_calls": tool_calls or None,
        "usage": _extract_usage(response),
    }


def _model_is_anthropic(model: str) -> bool:
    """True when ``model`` is an Anthropic / Claude model.

    Matches both OpenRouter slugs (``anthropic/claude-...``) and native /
    bare names (``claude-opus-4-7``). Used to gate Anthropic-only prompt-cache
    markers so OpenAI-family requests never carry an unknown ``cache_control``
    field (which OpenAI would reject).
    """
    m = (model or "").lower()
    return "claude" in m or m.startswith("anthropic/") or "/claude" in m


def _is_openrouter_endpoint(base_url: str) -> bool:
    """Return True for OpenRouter endpoints independent of model naming."""
    try:
        host = (urlparse(base_url or "").hostname or "").lower()
    except ValueError:
        return False
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def _endpoint_capability_key(base_url: str, model: str) -> str:
    """Return a credential-free endpoint+model key for capability probes."""
    try:
        parsed = urlparse(base_url or "")
        host = (parsed.hostname or "").lower()
        port = f":{parsed.port}" if parsed.port else ""
        path = (parsed.path or "").rstrip("/")
        endpoint = f"{parsed.scheme.lower()}://{host}{port}{path}"
    except ValueError:
        endpoint = (base_url or "").rstrip("/")
    return f"{endpoint}|{model}"


def _is_reasoning_param_error(err_str: str) -> bool:
    """True when a provider 400 looks like a rejection of the reasoning param.

    Model names cannot tell us which deployments support ``reasoning_effort``
    (Azure aliases are arbitrary), so the param is emitted optimistically and
    this detector recognises the provider's "unsupported parameter" response so
    the caller can disable it for that model and retry. Requires both the
    parameter token AND an unsupported-ish keyword to avoid false positives on
    unrelated errors that merely mention reasoning.
    """
    low = (err_str or "").lower()
    if "reasoning_effort" not in low and "reasoning" not in low:
        return False
    return any(
        kw in low
        for kw in (
            "unsupported",
            "unknown",
            "unrecognized",
            "not supported",
            "does not support",
            "extra fields",
            "unexpected",
            "not permitted",
            "invalid",
        )
    )


def _is_reasoning_effort_value_error(err_str: str, effort: str) -> bool:
    """True when reasoning is supported but the requested effort is not."""
    low = (err_str or "").lower()
    requested = (effort or "").lower()
    if not requested or requested not in low:
        return False
    return any(
        phrase in low
        for phrase in (
            "allowed values",
            "invalid value",
            "must be one of",
            "supported values",
            "unsupported value",
        )
    )


_REJECTED_PARAMETER = re.compile(
    r"\b(?:unsupported|unknown|unrecognized|unexpected) (?:request )?(?:parameter|argument)\b"
    r"|\bunsupported value\b",
    re.IGNORECASE,
)


def _is_parameter_rejection(exc: Exception) -> bool:
    """True when the provider says it rejected a parameter of the request.

    Such a request fails the same way on every attempt. Some gateways pass an
    upstream 400 on with a 5xx status, where it looks like a transient server
    error; recognising it lets the caller adjust the request at once instead
    of waiting out the retry backoff first.
    """
    return bool(_temperature_error_kind(exc)) or bool(_REJECTED_PARAMETER.search(str(exc)))


def _provider_error_param(exc: Exception) -> str:
    """Extract the rejected request parameter from common SDK error shapes."""
    param = getattr(exc, "param", None)
    if isinstance(param, str):
        return param.lower()
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict) and isinstance(error.get("param"), str):
            return error["param"].lower()
    return ""


def _temperature_error_kind(exc: Exception) -> str:
    """Return ``unsupported``, ``invalid``, or empty for a provider error."""
    low = str(exc).lower()
    param = _provider_error_param(exc)
    if param and param != "temperature":
        return ""
    if "temperature" in low and any(
        pattern in low
        for pattern in (
            "out of range",
            "must be <",
            "must be <=",
            "must be between",
            "must be greater",
            "must be less",
        )
    ):
        return "invalid"
    if re.search(
        r"(?:unsupported|unknown|unexpected) parameter.{0,30}temperature|"
        r"temperature.{0,30}(?:parameter )?(?:is )?not supported|"
        r"(?:does not|doesn't) support.{0,30}temperature",
        low,
    ):
        return "unsupported"
    if re.search(
        r"temperature.{0,80}(?:only supports? the default|"
        r"supports? only the default|only the default.{0,30}supported)",
        low,
    ):
        return "unsupported"
    if "temperature" in low and any(
        pattern in low
        for pattern in (
            "invalid parameter",
            "invalid value",
            "unsupported value",
        )
    ):
        return "invalid"
    if param == "temperature":
        # A structured param attribution is sufficient to remove the option
        # for this retry, but not to poison the process-wide capability cache.
        return "invalid"
    return ""


def _message_reasoning_text(message: Any) -> str:
    """Extract provider reasoning text across OpenAI-compatible SDK shapes."""
    candidates = [
        getattr(message, "reasoning_content", None),
        getattr(message, "reasoning", None),
    ]
    extra = getattr(message, "model_extra", None)
    if isinstance(extra, dict):
        candidates.extend((extra.get("reasoning_content"), extra.get("reasoning")))
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, list):
            parts = []
            for item in value:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    text = item.get("text") or item.get("content")
                    if isinstance(text, str):
                        parts.append(text)
                else:
                    text = getattr(item, "text", None)
                    if isinstance(text, str):
                        parts.append(text)
            joined = "\n".join(part for part in parts if part.strip())
            if joined:
                return joined
    return ""


def _message_content_text(message: Any) -> str:
    """Normalize string or multipart assistant content to plain text."""
    value = getattr(message, "content", None)
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    parts = []
    for item in value:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            text = item.get("text") or item.get("content")
            if isinstance(text, str):
                parts.append(text)
        else:
            text = getattr(item, "text", None)
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(part for part in parts if part.strip())


def _plain_provider_data(value: Any) -> Any:
    """Convert SDK response models to JSON-compatible provider payloads."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_plain_provider_data(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain_provider_data(item) for key, item in value.items()}
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return _plain_provider_data(model_dump(exclude_none=True))
    return value


def _message_reasoning_details(message: Any) -> Any:
    """Return opaque reasoning details that must survive tool round-trips."""
    details = getattr(message, "reasoning_details", None)
    if details is None:
        extra = getattr(message, "model_extra", None)
        if isinstance(extra, dict):
            details = extra.get("reasoning_details")
    return _plain_provider_data(details)


# The compact per-turn hint that is regenerated and appended after the
# persisted history on every turn (see ``_build_dynamic_context_hint`` in
# core/agent_prompt_mixin.py, which emits ``[[AGENT_HINT: Active Context]]``).
# It must never anchor the Anthropic incremental-history cache breakpoint.
# Bulky dynamic material now lives in persisted cached context frames, which
# are stable cache anchors like normal conversation history.
_VOLATILE_HINT_PREFIX = "[[AGENT_HINT: Active Context"


def _apply_anthropic_cache_control(
    messages: List[Dict[str, Any]],
    *,
    ttl_hint: str = "default",
) -> List[Dict[str, Any]]:
    """Insert Anthropic ``cache_control`` breakpoints (in OpenAI wire format).

    Anthropic prompt caching is **opt-in**: unlike OpenAI/Gemini (which cache a
    matching prefix automatically), Anthropic only caches the prefix up to an
    explicit ``cache_control`` breakpoint. We place up to two breakpoints:

      1. The **system prompt** — caches tools + system (the large stable prefix
         that repeats every turn).
      2. The **last STABLE message** — enables *incremental* caching of the
         append-only conversation history: each turn reads the cached prefix
         from prior turns and writes only the new delta.

    Crucially, breakpoint (2) must NOT land on the volatile trailing message.
    The framework appends a compact per-turn ``[[AGENT_HINT: Active Context]]``
    hint whose live clock/budget/pointers can change every turn. Marking that
    volatile message caches a prefix that is never re-read, so the large stable
    history in front of it would get no breakpoint and be re-sent in full on
    every turn (cache hit ratio collapses to just the system prompt). We
    therefore skip the trailing ``[[AGENT_HINT: Active Context]]`` message and
    mark the last stable conversation or cached-context-frame message instead.

    Note: only the ``Active Context`` hint is transient/regenerated each turn.
    Other ``[[AGENT_HINT: ...]]`` messages (cached context frames, ``StaleFile``
    notices prepended to tool results, ``Scheduled Delivery``, ``System``
    reflection nudges) are persisted in the conversation history and are
    therefore stable, valid cache anchors — they must NOT be skipped.

    The marker rides on a content **part** (OpenAI ``{"type":"text",...}`` shape
    with an extra ``cache_control`` key); OpenRouter and Anthropic's native API
    both accept this. Returns a NEW message list; inputs are not mutated. Only
    reached for Claude models, so OpenAI requests are never touched.
    """
    cc: Dict[str, Any] = {"type": "ephemeral"}
    if ttl_hint == "1h":
        cc["ttl"] = "1h"

    def _content_text(content: Any) -> str:
        # Best-effort extraction of the textual payload from a message's
        # content (str, or a list of OpenAI-style content parts).
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    return part["text"]
        return ""

    def _is_volatile_hint(content: Any) -> bool:
        # Only the per-turn ``Active Context`` hint is regenerated every turn
        # (live clock, budget, cached-frame pointers) and appended transiently
        # after the persisted history; it must not anchor the incremental-history
        # cache breakpoint. Other [[AGENT_HINT: ...]] messages (cached context
        # frames, StaleFile, Scheduled Delivery, System nudges) persist in
        # history and are stable anchors, so match the specific volatile label
        # rather than the generic prefix.
        return _content_text(content).lstrip().startswith(_VOLATILE_HINT_PREFIX)

    def _mark(content: Any) -> Any:
        # Attach cache_control to the last text-bearing content part, returning
        # a content-part list. Empty content is returned unchanged (nothing to
        # cache — e.g. an assistant turn that is pure tool_calls).
        if isinstance(content, str):
            if not content.strip():
                return content
            return [{"type": "text", "text": content, "cache_control": cc}]
        if isinstance(content, list) and content:
            new = [dict(p) if isinstance(p, dict) else p for p in content]
            for i in range(len(new) - 1, -1, -1):
                if isinstance(new[i], dict):
                    new[i] = {**new[i], "cache_control": cc}
                    return new
            return new
        return content

    out: List[Dict[str, Any]] = [dict(m) for m in messages]

    # 1) System prompt breakpoint (tools + system are the big stable prefix).
    if out and out[0].get("role") == "system":
        marked = _mark(out[0].get("content"))
        if marked is not out[0].get("content"):
            out[0] = {**out[0], "content": marked}

    # 2) Last STABLE message breakpoint (incremental history caching).
    #    Skip empty assistant/tool turns AND the volatile trailing
    #    [[AGENT_HINT: Active Context]] message so the marker lands on real,
    #    repeatable content.
    for i in range(len(out) - 1, 0, -1):
        content = out[i].get("content")
        if isinstance(content, str) and not content.strip():
            continue
        if isinstance(content, list) and not content:
            continue
        if _is_volatile_hint(content):
            continue
        marked = _mark(content)
        if marked is not content:
            out[i] = {**out[i], "content": marked}
        break

    return out


class OpenAIClient(LLMClient):
    """OpenAI LLM client with context management."""

    # Approximate tokens per character. The heuristic len(text)//N
    # must be *conservative* (over-estimate tokens) so that context
    # trimming fires early enough. Real tokenizers average ~3.3-3.7
    # chars/token for mixed English/Chinese/code content; we use 3 to
    # give a safety margin against API-side "context_length_exceeded".
    CHARS_PER_TOKEN = 3

    # Prefixes that mark synthetic ``user`` messages injected by the
    # framework (plan status, timeouts, reflection nudges, abort, etc.)
    # so callers can ``str.startswith(...)`` to filter them out when
    # extracting the *real* user task. agent.py adds new injected
    # messages with the ``[[AGENT_HINT:`` prefix; keep this in sync.
    _INJECTED_MSG_PREFIXES: tuple[str, ...] = ("[[AGENT_HINT:",)

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = "gpt-4-turbo",
        base_url: Optional[str] = None,
        timeout: int = 120,
        api_type: Optional[str] = None,
        azure_api_version: str = "2024-12-01-preview",
        max_context_tokens: int = 128000,
        max_output_tokens: int = 4096,
        default_temperature: Optional[float] = None,
        on_usage: Optional[Callable[[int, int], None]] = None,
        max_retries: int = 3,
    ):
        """Initialize OpenAI client.

        Args:
            api_key: OpenAI API key (defaults to OPENAI_API_KEY env var)
            model: Model name
            base_url: Base URL for API (used for both OpenAI and Azure endpoints)
            timeout: Request timeout in seconds
            api_type: Authentication type - "EntraID" or "APIKey"
            azure_api_version: Azure API version (only used for Azure endpoints)
            max_context_tokens: Maximum input context window tokens
            max_output_tokens: Maximum response/output tokens
            default_temperature: Default temperature. If omitted, loads
                AGENT_TEMPERATURE from settings.
            on_usage: Optional callback (prompt_tokens, completion_tokens)
                invoked after each successful API call.
            max_retries: Retries for transient errors (rate limit, 5xx,
                connection / timeout). Exponential backoff up to 60s.
        """
        settings = get_settings()
        self.api_key = api_key or os.getenv("OPENAI_API_KEY")
        self.model = model
        self.base_url = base_url or os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
        self.use_responses_api = bool(
            getattr(settings, "openai_use_responses_api", False)
        )
        self.timeout = timeout
        # Socket-operation limits, not a total request deadline. For streaming
        # reads this bounds waiting for the first/next network chunk. The outer
        # retry deadline also covers consuming the complete stream.
        self._httpx_timeout = Timeout(float(self.timeout))
        self.max_retries = max_retries
        self.api_type = api_type or os.getenv("API_TYPE", "APIKey")
        self.azure_api_version = azure_api_version
        self.max_context_tokens = max_context_tokens
        self.max_output_tokens = max_output_tokens
        self.default_temperature = settings.agent_temperature if default_temperature is None else default_temperature
        self._reasoning_capability_key = self._capability_key_for(self.model)
        self._supports_custom_temperature = (
            self._reasoning_capability_key
            not in _TEMPERATURE_UNSUPPORTED_ENDPOINTS
        )
        self._on_usage = on_usage # Callback: (prompt_tokens, completion_tokens) -> None
        self._on_auxiliary_usage: Optional[Callable[[Dict[str, int]], None]] = None
        self._entra_credential: Any = None
        self._last_auth_preflight_at = 0.0

        # Initialize clients based on API type
        if self.api_type == "EntraID":
            self._init_entra_id_client()
        elif self.api_type == "APIKey":
            self._init_api_key_client()
        else:
            raise LLMError(f"Invalid API_TYPE: {self.api_type}. Must be 'EntraID' or 'APIKey'")

        logger.debug(f"OpenAI client initialized with model: {self.model}, api_type: {self.api_type}")

    def _capability_key_for(self, model: str) -> str:
        """Credential-free endpoint + model key for runtime capability probes."""
        endpoint_key = _endpoint_capability_key(self.base_url, model)
        return (
            f"{endpoint_key}|api_type={self.api_type}"
            f"|api_version={self.azure_api_version}"
        )

    def for_model(
        self,
        model: str,
        *,
        max_context_tokens: Optional[int] = None,
        max_output_tokens: Optional[int] = None,
    ) -> "OpenAIClient":
        """Return a view of this client that targets another model.

        The view shares the endpoint, credentials, SDK clients and usage
        callbacks. Only what depends on the model differs: the model id, the
        token limits and the capability keys behind the reasoning-effort and
        temperature probes.
        """
        view = copy.copy(self)
        view.model = model
        settings = get_settings()
        known_context, known_output = known_token_limits(
            model,
            int(getattr(settings, "llm_max_context_tokens", 0) or 0),
            int(getattr(settings, "llm_max_output_tokens", 0) or 0),
        )
        view.max_context_tokens = (
            max_context_tokens or known_context or DEFAULT_MAX_CONTEXT_TOKENS
        )
        view.max_output_tokens = (
            max_output_tokens or known_output or DEFAULT_MAX_OUTPUT_TOKENS
        )
        view._reasoning_capability_key = view._capability_key_for(model)
        view._supports_custom_temperature = (
            view._reasoning_capability_key
            not in _TEMPERATURE_UNSUPPORTED_ENDPOINTS
        )
        logger.debug(
            f"OpenAI client view for model: {model} "
            f"(context={view.max_context_tokens}, output={view.max_output_tokens})"
        )
        return view

    def _record_usage(self, response: Any) -> None:
        """Record token usage from an API response via the on_usage callback."""
        if self._on_usage and hasattr(response, 'usage') and response.usage:
            try:
                usage = _extract_usage(response)
                self._on_usage(
                    usage["input_tokens"],
                    usage["output_tokens"],
                    cached_input_tokens=usage["cached_input_tokens"],
                    cache_creation_tokens=usage["cache_creation_tokens"],
                    reasoning_tokens=usage["reasoning_tokens"],
                    model=self.model,
                )
            except Exception as e:
                logger.debug(f"on_usage callback error: {e}")

    async def hosted_web_search(self, query: str, max_results: int = 5) -> str:
        """Search the live web through the provider-hosted Responses tool."""
        max_results = max(1, min(int(max_results or 5), 10))
        responses = getattr(self.async_client, "responses", None)
        create_response = getattr(responses, "create", None)
        if not callable(create_response):
            raise LLMError(
                "Hosted web search requires an OpenAI-compatible client with "
                "Responses API support; update the openai package or choose "
                "WEB_SEARCH_BACKEND=serper|duckduckgo"
            )
        request_kwargs: Dict[str, Any] = {
            "model": self.model,
            "input": query,
            "instructions": (
                "Use live web search for this query. Return a compact list of up to "
                f"{max_results} high-signal results. Include the title, URL, and a "
                "factual snippet for each result. Do not answer from memory."
            ),
            "tools": [{"type": "web_search", "external_web_access": True}],
            "tool_choice": "required",
            "max_tool_calls": min(max_results, 5),
            "store": False,
        }
        try:
            from copanion.llm.thinking import ThinkingPolicy

            thinking_policy = ThinkingPolicy.from_config(
                get_settings(),
                effort=current_reasoning_effort_override(),
            )
        except Exception:
            thinking_policy = None
        if (
            thinking_policy is not None
            and thinking_policy.mode == "enabled"
            and thinking_policy.applies_to_model(
                self.model,
                capability_key=getattr(
                    self, "_reasoning_capability_key", self.model
                ),
            )
        ):
            request_kwargs["reasoning"] = {
                "effort": thinking_policy.openai_reasoning_effort
            }

        reasoning_downgraded = False
        while True:
            try:
                response = await self._call_with_retry(
                    lambda: create_response(**request_kwargs),
                    label="OpenAI responses.web_search",
                )
                break
            except Exception as exc:
                if (
                    "reasoning" not in request_kwargs
                    or not _is_reasoning_param_error(str(exc))
                    or getattr(thinking_policy, "support_override", None) is True
                ):
                    raise
                effort = str(request_kwargs["reasoning"].get("effort") or "")
                if (
                    not reasoning_downgraded
                    and effort == "xhigh"
                    and _is_reasoning_effort_value_error(str(exc), effort)
                ):
                    reasoning_downgraded = True
                    request_kwargs["reasoning"] = {
                        **request_kwargs["reasoning"],
                        "effort": "high",
                    }
                    logger.warning(
                        f"Model '{self.model}' rejected hosted-search xhigh reasoning; "
                        "retrying with high"
                    )
                    continue
                request_kwargs.pop("reasoning", None)
                logger.warning(
                    f"Model '{self.model}' rejected hosted-search reasoning; "
                    "retrying without it"
                )
        usage = _extract_usage(response)
        self._record_usage(response)
        auxiliary_usage = getattr(self, "_on_auxiliary_usage", None)
        if callable(auxiliary_usage):
            try:
                auxiliary_usage(usage)
            except Exception:
                logger.debug("auxiliary usage callback failed", exc_info=True)

        text = str(getattr(response, "output_text", "") or "").strip()
        sources: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        for item in getattr(response, "output", None) or []:
            for part in getattr(item, "content", None) or []:
                for annotation in getattr(part, "annotations", None) or []:
                    if getattr(annotation, "type", "") != "url_citation":
                        continue
                    url = str(getattr(annotation, "url", "") or "").strip()
                    if not url or url in seen_urls:
                        continue
                    seen_urls.add(url)
                    title = str(getattr(annotation, "title", "") or "Source").strip()
                    sources.append((title, url))
            action = getattr(item, "action", None)
            for source in getattr(action, "sources", None) or []:
                url = str(getattr(source, "url", "") or "").strip()
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    sources.append(("Source", url))

        if sources:
            source_lines = [f"- {title}: {url}" for title, url in sources]
            text = f"{text}\n\nSources:\n" + "\n".join(source_lines)
        if not text:
            raise LLMError("Hosted web search returned no text or sources")
        return text

    async def _call_responses_api(
        self,
        messages: List[Dict[str, Any]],
        *,
        tools: Optional[List[Dict[str, Any]]],
        temperature: Optional[float],
        response_format: Optional[Dict[str, Any]],
        thinking_policy: Optional[Any],
    ) -> Dict[str, Any]:
        """Call the stateless Responses API while preserving tool history."""
        responses = getattr(self.async_client, "responses", None)
        create_response = getattr(responses, "create", None)
        if not callable(create_response):
            raise LLMError(
                "OPENAI_USE_RESPONSES_API requires an OpenAI SDK with "
                "Responses API support"
            )

        instructions = "\n\n".join(
            str(message.get("content") or "")
            for message in messages
            if message.get("role") in {"system", "developer"}
            and message.get("content")
        )
        kwargs: Dict[str, Any] = {
            "model": self.model,
            "input": _responses_input(messages),
            "store": False,
        }
        if instructions:
            kwargs["instructions"] = instructions
        if tools:
            kwargs["tools"] = [_responses_tool(tool) for tool in tools]
            kwargs["tool_choice"] = "auto"

        if thinking_policy is not None:
            try:
                if thinking_policy.applies_to_model(
                    self.model,
                    capability_key=self._reasoning_capability_key,
                ):
                    kwargs["reasoning"] = {
                        "effort": thinking_policy.openai_reasoning_effort
                    }
                    kwargs["include"] = ["reasoning.encrypted_content"]
            except Exception:
                logger.bind(subsystem="thinking", event="params_error").exception(
                    "Failed to prepare Responses reasoning parameters"
                )

        # Reasoning deployments commonly reject custom temperature. Preserve
        # the configured value for non-reasoning calls and avoid a known-invalid
        # request when provider reasoning is active.
        if (
            "reasoning" not in kwargs
            and temperature is not None
            and self._supports_custom_temperature
            and self._reasoning_capability_key
            not in _TEMPERATURE_UNSUPPORTED_ENDPOINTS
        ):
            kwargs["temperature"] = temperature
        if response_format:
            kwargs["text"] = {"format": response_format}

        adjusted: set[str] = set()
        while True:
            try:
                response = await self._call_with_retry(
                    lambda: self._receive_responses_stream(create_response, kwargs),
                    label="OpenAI responses.create",
                )
                break
            except Exception as exc:
                error = str(exc)
                temperature_error = _temperature_error_kind(exc)
                if (
                    "temperature" not in adjusted
                    and "temperature" in kwargs
                    and temperature_error
                ):
                    adjusted.add("temperature")
                    kwargs.pop("temperature", None)
                    if temperature_error == "unsupported":
                        # Same as the chat path: remember it, or every later
                        # call pays for the rejection again.
                        self._supports_custom_temperature = False
                        _TEMPERATURE_UNSUPPORTED_ENDPOINTS.add(
                            self._reasoning_capability_key
                        )
                        logger.warning(
                            f"Model '{self.model}' rejected custom temperature; "
                            "omitting it for subsequent calls"
                        )
                    else:
                        logger.warning(
                            f"Model '{self.model}' rejected this temperature value; "
                            "retrying the current call without it"
                        )
                    continue
                if (
                    "text" not in adjusted
                    and "text" in kwargs
                    and ("response_format" in error or "text.format" in error)
                ):
                    adjusted.add("text")
                    kwargs.pop("text", None)
                    continue
                if "reasoning" in kwargs and _is_reasoning_param_error(error):
                    if getattr(thinking_policy, "support_override", None) is True:
                        raise
                    effort = str(kwargs["reasoning"].get("effort") or "")
                    if (
                        "reasoning_downgraded" not in adjusted
                        and effort == "xhigh"
                        and _is_reasoning_effort_value_error(error, effort)
                    ):
                        adjusted.add("reasoning_downgraded")
                        kwargs["reasoning"] = {"effort": "high"}
                        continue
                    if "reasoning_removed" in adjusted:
                        raise
                    adjusted.add("reasoning_removed")
                    kwargs.pop("reasoning", None)
                    kwargs.pop("include", None)
                    continue
                raise

        self._record_usage(response)
        return _parse_responses_output(response)

    def set_auxiliary_usage_callback(
        self,
        callback: Optional[Callable[[Dict[str, int]], None]],
    ) -> None:
        """Bind per-task accounting for model calls made inside tools."""
        self._on_auxiliary_usage = callback

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        """Check whether an exception is a transient error worth retrying.

        Retryable errors:
        - Timeouts (APITimeoutError, httpx.TimeoutException)
        - Rate limits (429)
        - Server errors (500, 502, 503, 529)
        - Connection errors
        """
        import openai

        if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError)):
            return True
        if _is_provider_rate_limit(exc):
            return True
        if _is_provider_overload(exc):
            return True
        if isinstance(exc, openai.APIStatusError) and _is_parameter_rejection(exc):
            # A gateway may report the upstream's 400 as a 500. Retrying the
            # same request cannot help; the caller drops the parameter.
            return False
        if isinstance(exc, openai.InternalServerError):
            return True
        if isinstance(exc, LLMError) and str(exc).startswith(
            "Entra ID credential preflight timed out"
        ):
            return True
        # Stream consumption can raise raw HTTPX errors after SDK request retries
        # have finished. Retry peer disconnects, but not LocalProtocolError.
        try:
            import httpx
            if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError,
                                httpx.RemoteProtocolError)):
                return True
        except ImportError:
            pass
        # APIStatusError with retryable status codes
        if isinstance(exc, openai.APIStatusError) and exc.status_code in (429, 500, 502, 503, 529):
            return True
        return False

    async def _receive_chat_stream(self, kwargs: Dict[str, Any]):
        """Buffer one complete stream; partial tool calls never reach the agent."""
        stream = await self.async_client.chat.completions.create(
            **kwargs, stream=True, stream_options={"include_usage": True}
        )
        choices: Dict[int, Dict[str, Any]] = {}
        payload: Dict[str, Any] = {"id": "", "object": "chat.completion", "created": 0,
                                   "model": self.model, "usage": None}
        try:
            async for chunk in stream:
                for key in ("id", "created", "model"):
                    value = getattr(chunk, key, None)
                    if value is not None:
                        payload[key] = value
                if chunk.usage is not None:
                    payload["usage"] = chunk.usage
                for part in chunk.choices:
                    choice = choices.setdefault(part.index, {
                        "index": part.index, "finish_reason": None,
                        "message": {"role": "assistant", "content": "", "tool_calls": []},
                    })
                    message = choice["message"]
                    delta = part.delta.model_dump(exclude_none=True)
                    for key in ("content", "refusal", "reasoning_content", "reasoning"):
                        if isinstance(delta.get(key), str):
                            message[key] = message.get(key, "") + delta[key]
                        elif isinstance(delta.get(key), list):
                            if not isinstance(message.get(key), list):
                                message[key] = []
                            message[key].extend(delta[key])
                    for detail in delta.get("reasoning_details", []):
                        details = message.setdefault("reasoning_details", [])
                        previous = next((d for d in details if "index" in detail
                                         and d.get("index") == detail["index"]), None)
                        if previous is None:
                            details.append(dict(detail))
                        else:
                            for key, value in detail.items():
                                if key in {"text", "summary", "data", "signature"} and isinstance(value, str):
                                    previous[key] = previous.get(key, "") + value
                                else:
                                    previous[key] = value
                    for tool in delta.get("tool_calls", []):
                        calls = message["tool_calls"]
                        index = tool["index"]
                        while len(calls) <= index:
                            calls.append({"id": "", "type": "function",
                                          "function": {"name": "", "arguments": ""}})
                        call = calls[index]
                        if tool.get("id"):
                            call["id"] = tool["id"]
                        for key, value in tool.get("function", {}).items():
                            if value is not None:
                                call["function"][key] += value
                    if part.finish_reason is not None:
                        choice["finish_reason"] = part.finish_reason
            if not choices or any(c["finish_reason"] is None for c in choices.values()):
                raise httpx.ReadError("Model stream ended without a finish reason")
            for choice in choices.values():
                message = choice["message"]
                if message["tool_calls"] and choice["finish_reason"] not in {"stop", "tool_calls"}:
                    raise LLMError("Model stream truncated tool calls; refusing partial execution")
                message["tool_calls"] = [
                    SimpleNamespace(id=c["id"], type=c["type"],
                                    function=SimpleNamespace(**c["function"]))
                    for c in message["tool_calls"]
                ]
                choice["message"] = SimpleNamespace(**message)
            payload["choices"] = [SimpleNamespace(**choices[i]) for i in sorted(choices)]
            return SimpleNamespace(**payload)
        finally:
            await stream.close()

    async def _receive_responses_stream(self, create_response, kwargs):
        started = time.monotonic()
        stream = None
        final = None
        events = 0
        last_event_at = None
        logger.info("Responses stream started: model={} endpoint={}", self.model, _endpoint_origin(getattr(self, "base_url", "")))
        try:
            stream = await create_response(**kwargs, stream=True)
            logger.info("Responses stream headers received: elapsed={:.2f}s", time.monotonic() - started)
            async for event in stream:
                events += 1
                last_event_at = time.monotonic()
                if events == 1:
                    logger.info("Responses stream first event: type={} elapsed={:.2f}s", event.type, last_event_at - started)
                if event.type in {"response.completed", "response.incomplete"}:
                    final = event.response
                elif event.type in {"response.failed", "error"}:
                    from openai import APIError
                    body = event.model_dump(mode="json")
                    if event.type == "response.failed":
                        body["error"] = body.get("response", {}).get("error")
                    error = body.get("error") or body
                    message = error.get("message") or f"Responses stream failed: {event}"
                    raise APIError(message, request=stream.response.request, body=body)
            if final is None:
                raise httpx.ReadError("Responses stream ended without a final response")
            return final
        except Exception as exc:
            # The SDK raises APIError for SSE errors, with the event body but
            # without the HTTP response. Preserve the actual stream status and
            # diagnostic headers before closing it.
            from openai import APIError
            if isinstance(exc, APIError) and stream is not None and getattr(exc, "response", None) is None:
                exc.response = stream.response
            raise
        finally:
            elapsed = time.monotonic() - started
            logger.info(
                "Responses stream ended: elapsed={:.2f}s events={} status={} last_event_elapsed={}s",
                elapsed, events, getattr(final, "status", "unfinished"),
                round(last_event_at - started, 2) if last_event_at is not None else None,
            )
            if stream is not None:
                await stream.close()

    async def _call_with_retry(self, api_coro_factory, *, label: str = "API"):
        """Execute an async API call with exponential backoff retry.

        Args:
            api_coro_factory: A zero-arg callable that returns an awaitable
                              (must be called each retry to get a fresh coroutine).
            label: Human-readable label for log messages.

        Returns:
            The API response.

        Raises:
            The last exception if all retries are exhausted.
        """
        # One wall-clock deadline covers every Copanion-owned attempt. This
        # prevents retries from multiplying a nominal 600-second provider cap
        # past the no-progress watchdog. Fast transient failures can still use
        # the remaining budget for a fresh connection.
        hard_deadline = self._hard_deadline_seconds()
        hard_deadline_attempts = self._hard_deadline_attempt_limit()
        deadline_at = time.monotonic() + hard_deadline

        last_exc: Optional[Exception] = None
        attempt = 1
        rate_limits = 0
        while attempt <= self.max_retries:
            try:
                await self._ensure_auth_ready_async()
                remaining = deadline_at - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                return await asyncio.wait_for(
                    api_coro_factory(),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                elapsed = hard_deadline - max(
                    0.0, deadline_at - time.monotonic()
                )
                logger.warning(
                    f"{label} attempt {attempt}/{self.max_retries}: provider "
                    f"deadline ({hard_deadline:.0f}s total, {elapsed:.1f}s "
                    "elapsed) reached — likely a stalled response."
                )
                last_exc = httpx.ReadTimeout(
                    f"Provider deadline ({hard_deadline:.0f}s total) exceeded"
                )
                if (
                    time.monotonic() >= deadline_at
                    or attempt >= hard_deadline_attempts
                    or attempt == self.max_retries
                ):
                    raise last_exc
                delay = min(2 ** attempt + random.random(), 60)
                logger.warning(f"Retrying in {delay:.1f}s...")
                await asyncio.sleep(
                    min(delay, max(0.0, deadline_at - time.monotonic()))
                )
                attempt += 1
                continue
            except Exception as e:
                last_exc = e
                _log_provider_error(e, label=label, api_key=getattr(self, "api_key", None))
                is_rate_limit = _is_provider_rate_limit(e)
                if is_rate_limit:
                    rate_limits += 1
                if (
                    not self._is_retryable(e)
                    or (not is_rate_limit and attempt == self.max_retries)
                    or time.monotonic() >= deadline_at
                ):
                    raise
                # Honor the provider's cooldown, with positive jitter to avoid
                # synchronized retries from concurrent jobs at the reset boundary.
                backoff_attempt = rate_limits if is_rate_limit else attempt
                delay = min(2 ** min(backoff_attempt, 6) + random.random(), 60)
                provider_delay = _provider_retry_after(e)
                if provider_delay is not None:
                    delay = max(delay, provider_delay + 1 + random.random())
                    remaining = deadline_at - time.monotonic()
                    if delay >= remaining:
                        logger.warning(
                            f"{label}: server cooldown ({delay:.1f}s) exceeds "
                            f"remaining provider budget ({remaining:.1f}s); "
                            "not retrying early."
                        )
                        raise
                retry_label = (
                    f"rate-limit wait {rate_limits}" if is_rate_limit
                    else f"attempt {attempt}/{self.max_retries}"
                )
                logger.warning(
                    f"{label} {retry_label} failed "
                    f"({type(e).__name__}: {_public_provider_error(e, getattr(self, 'api_key', None))}). "
                    f"Retrying in {delay:.1f}s..."
                )
                await asyncio.sleep(
                    min(delay, max(0.0, deadline_at - time.monotonic()))
                )
                # A temporary quota rejection does not consume the normal
                # transient-error attempts. The shared wall deadline still
                # bounds all requests and cooldowns.
                if not is_rate_limit:
                    attempt += 1
        # Should not reach here, but just in case
        raise last_exc # type: ignore[misc]

    async def _call_with_compatibility(
        self,
        kwargs: Dict[str, Any],
        *,
        label: str,
        allow_reasoning_fallback: bool = True,
    ) -> Any:
        """Retry after removing one provider-rejected optional parameter."""
        adjusted: set[str] = set()
        while True:
            try:
                return await self._call_with_retry(
                    lambda: self._receive_chat_stream(kwargs),
                    label=label,
                )
            except Exception as exc:
                err_str = str(exc)
                temperature_error = _temperature_error_kind(exc)
                if (
                    "temperature" not in adjusted
                    and "temperature" in kwargs
                    and temperature_error
                ):
                    adjusted.add("temperature")
                    if temperature_error == "unsupported":
                        self._supports_custom_temperature = False
                        _TEMPERATURE_UNSUPPORTED_ENDPOINTS.add(
                            self._reasoning_capability_key
                        )
                    kwargs.pop("temperature", None)
                    if temperature_error == "unsupported":
                        logger.warning(
                            f"Model '{self.model}' rejected custom temperature; "
                            "omitting it for subsequent calls"
                        )
                    else:
                        logger.warning(
                            f"Model '{self.model}' rejected this temperature value; "
                            "retrying the current call without it"
                        )
                    continue
                if (
                    "response_format" not in adjusted
                    and "response_format" in kwargs
                    and "response_format" in err_str
                ):
                    adjusted.add("response_format")
                    kwargs.pop("response_format", None)
                    logger.warning(
                        "Model rejected response_format; retrying without it"
                    )
                    continue
                has_reasoning = "reasoning_effort" in kwargs or (
                    isinstance(kwargs.get("extra_body"), dict)
                    and "reasoning" in kwargs["extra_body"]
                )
                if has_reasoning and _is_reasoning_param_error(err_str):
                    if not allow_reasoning_fallback:
                        raise
                    native_effort = str(kwargs.get("reasoning_effort") or "")
                    extra_reasoning = (
                        kwargs.get("extra_body", {}).get("reasoning", {})
                        if isinstance(kwargs.get("extra_body"), dict)
                        else {}
                    )
                    routed_effort = str(
                        extra_reasoning.get("effort")
                        if isinstance(extra_reasoning, dict)
                        else ""
                    )
                    requested_effort = native_effort or routed_effort
                    if (
                        "reasoning_downgraded" not in adjusted
                        and
                        requested_effort == "xhigh"
                        and _is_reasoning_effort_value_error(
                            err_str, requested_effort
                        )
                    ):
                        adjusted.add("reasoning_downgraded")
                        if native_effort:
                            kwargs["reasoning_effort"] = "high"
                        elif isinstance(extra_reasoning, dict):
                            extra_reasoning["effort"] = "high"
                        logger.warning(
                            f"Model '{self.model}' rejected xhigh reasoning; "
                            "retrying with high"
                        )
                        continue
                    if "reasoning_removed" in adjusted:
                        raise
                    adjusted.add("reasoning_removed")
                    from copanion.llm.thinking import (
                        mark_model_reasoning_unsupported,
                        mark_reasoning_effort_rejected,
                    )

                    # Refusing one level says nothing about the others.
                    level_only = _is_reasoning_effort_value_error(
                        err_str, requested_effort
                    )
                    if level_only:
                        mark_reasoning_effort_rejected(
                            self._reasoning_capability_key, requested_effort
                        )
                    else:
                        mark_model_reasoning_unsupported(self._reasoning_capability_key)
                    kwargs.pop("reasoning_effort", None)
                    if isinstance(kwargs.get("extra_body"), dict):
                        kwargs["extra_body"].pop("reasoning", None)
                        if not kwargs["extra_body"]:
                            kwargs.pop("extra_body", None)
                    logger.warning(
                        f"Model '{self.model}' rejected "
                        + (
                            f"reasoning effort '{requested_effort}'; "
                            "retrying without it"
                            if level_only
                            else "reasoning configuration; "
                            "disabling it for this endpoint and retrying"
                        )
                    )
                    continue
                raise

    def _hard_deadline_seconds(self) -> float:
        configured = 0
        try:
            configured = int(getattr(get_settings(), "llm_hard_deadline_seconds", 0) or 0)
        except Exception:
            configured = 0
        historical = float(self.timeout) * 3.0
        if configured <= 0:
            return historical
        return max(1.0, float(configured))

    def _hard_deadline_attempt_limit(self) -> int:
        try:
            configured = int(
                getattr(get_settings(), "llm_hard_deadline_max_attempts", 2) or 2
            )
        except Exception:
            configured = 2
        return max(1, min(int(self.max_retries), configured))

    async def _ensure_auth_ready_async(self) -> None:
        if self.api_type != "EntraID":
            return
        try:
            timeout_s = float(
                getattr(get_settings(), "llm_auth_preflight_timeout_seconds", 15) or 15
            )
        except Exception:
            timeout_s = 15.0
        try:
            await asyncio.wait_for(
                asyncio.to_thread(self._ensure_auth_ready_sync),
                timeout=max(1.0, timeout_s),
            )
        except asyncio.TimeoutError as exc:
            raise LLMError(
                f"Entra ID credential preflight timed out after {timeout_s:.0f}s"
            ) from exc

    def _ensure_auth_ready_sync(self, *, force: bool = False) -> None:
        if self.api_type != "EntraID" or self._entra_credential is None:
            return
        now = time.monotonic()
        try:
            interval_s = float(
                getattr(get_settings(), "llm_auth_preflight_interval_seconds", 60) or 0
            )
        except Exception:
            interval_s = 60.0
        if not force and interval_s > 0 and (now - self._last_auth_preflight_at) < interval_s:
            return
        try:
            self._entra_credential.get_token(
                token_scope_for_endpoint(self.base_url)
            )
            self._last_auth_preflight_at = now
        except Exception as exc:
            raise LLMError(
                "Entra ID credential preflight failed: "
                f"{_humanize_provider_error(exc)}"
            ) from exc

    def _init_entra_id_client(self) -> None:
        """Initialize client with Entra ID (Azure AD) authentication."""
        # A sandboxed or CI host resolves the credential itself and injects only
        # the resulting short-lived token, so no credential store is reachable.
        if self.base_url.rstrip("/").endswith("/openai/v1"):
            from azure.identity import (
                AzureCliCredential, ChainedTokenCredential,
                ManagedIdentityCredential, get_bearer_token_provider,
            )
            static_token = os.getenv("AZURE_OPENAI_TOKEN", "").strip()
            if static_token:
                sync_key = static_token
                async_key = static_token
            else:
                credential = ChainedTokenCredential(
                    AzureCliCredential(process_timeout=10), ManagedIdentityCredential(),
                )
                self._entra_credential = credential
                sync_key = get_bearer_token_provider(
                    credential, token_scope_for_endpoint(self.base_url),
                )
                async def async_key():
                    # Refresh can invoke Azure CLI; keep it off the event loop.
                    return await asyncio.to_thread(sync_key)
            self.client = OpenAI(
                base_url=self.base_url, api_key=sync_key,
                timeout=self._httpx_timeout, max_retries=0,
            )
            self.async_client = AsyncOpenAI(
                base_url=self.base_url, api_key=async_key,
                timeout=self._httpx_timeout, max_retries=0,
            )
            logger.debug(f"Initialized OpenAI v1 client with Entra authentication (endpoint: {_endpoint_origin(self.base_url)})")
            return
        static_token = os.getenv("AZURE_OPENAI_TOKEN", "").strip()
        if static_token:
            self.client = AzureOpenAI(
                azure_endpoint=self.base_url,
                azure_ad_token=static_token,
                api_version=self.azure_api_version,
                timeout=self._httpx_timeout,
                max_retries=0,
            )
            self.async_client = AsyncAzureOpenAI(
                azure_endpoint=self.base_url,
                azure_ad_token=static_token,
                api_version=self.azure_api_version,
                timeout=self._httpx_timeout,
                max_retries=0,
            )
            logger.debug(
                "Initialized Azure OpenAI client with an injected Entra token "
                f"(endpoint: {_endpoint_origin(self.base_url)})"
            )
            return

        try:
            from azure.identity import (
                AzureCliCredential,
                ChainedTokenCredential,
                ManagedIdentityCredential,
                get_bearer_token_provider,
            )
        except ImportError:
            raise LLMError(
                "azure-identity package is required for Entra ID authentication. "
                "Install with: pip install azure-identity"
            )

        try:
            cli_credential = AzureCliCredential(process_timeout=10)
        except TypeError:
            cli_credential = AzureCliCredential()
        credential = ChainedTokenCredential(
            cli_credential,
            ManagedIdentityCredential(),
        )
        self._entra_credential = credential
        token_provider = get_bearer_token_provider(
            credential,
            token_scope_for_endpoint(self.base_url)
        )

        self.client = AzureOpenAI(
            azure_endpoint=self.base_url,
            azure_ad_token_provider=token_provider,
            api_version=self.azure_api_version,
            timeout=self._httpx_timeout,
            max_retries=0,
        )
        self.async_client = AsyncAzureOpenAI(
            azure_endpoint=self.base_url,
            azure_ad_token_provider=token_provider,
            api_version=self.azure_api_version,
            timeout=self._httpx_timeout,
            max_retries=0,
        )
        logger.debug(f"Initialized Azure OpenAI client with Entra ID authentication (endpoint: {_endpoint_origin(self.base_url)})")

    def _init_api_key_client(self) -> None:
        """Initialize client with API Key authentication."""
        if not self.api_key:
            raise LLMError(
                "OPENAI_API_KEY is required for APIKey authentication. "
                "Set it in your .env (e.g. `OPENAI_API_KEY=sk-...` for OpenAI, "
                "`sk-or-v1-...` for OpenRouter, `sk-ant-...` for Anthropic)."
            )
        # Catch the common .env placeholder so the user gets a clear
        # message instead of an obscure 401 from the provider.
        _placeholder_markers = (
            "your_", "your-", "<your", "REPLACE_ME", "PUT_YOUR", "xxx",
            "api_key_here", "key_here", "todo",
        )
        if any(m in self.api_key.lower() for m in _placeholder_markers):
            raise LLMError(
                f"OPENAI_API_KEY looks like an unfilled placeholder "
                f"({self.api_key[:24]}…). Replace it in your .env with "
                f"a real key from your provider (OpenAI, OpenRouter, "
                f"Anthropic, Together, Azure, etc.)."
            )

        # Check if using Azure endpoint
        if "azure" in self.base_url.lower() or "cognitiveservices" in self.base_url.lower():
            # Azure OpenAI with API Key
            self.client = AzureOpenAI(
                azure_endpoint=self.base_url,
                api_key=self.api_key,
                api_version=self.azure_api_version,
                timeout=self._httpx_timeout,
                max_retries=0,
            )
            self.async_client = AsyncAzureOpenAI(
                azure_endpoint=self.base_url,
                api_key=self.api_key,
                api_version=self.azure_api_version,
                timeout=self._httpx_timeout,
                max_retries=0,
            )
            logger.debug(f"Initialized Azure OpenAI client with API Key authentication (endpoint: {_endpoint_origin(self.base_url)})")
        else:
            # Standard OpenAI with API Key
            self.client = OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=self._httpx_timeout,
                max_retries=0,
            )
            self.async_client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=self._httpx_timeout,
                max_retries=0,
            )
            logger.debug(f"Initialized OpenAI client with API Key authentication (base_url: {_endpoint_origin(self.base_url)})")

    def validate_config(self) -> bool:
        """Validate the configured model using its actual inference API."""
        from copanion.llm.thinking import ThinkingPolicy

        thinking_policy = ThinkingPolicy.from_config(get_settings())
        capability_key = getattr(self, "_reasoning_capability_key", self.model)
        kwargs = {"model": self.model}
        if self.use_responses_api:
            kwargs.update(input="Reply with OK.", max_output_tokens=1024, store=False)
            if thinking_policy.mode == "enabled" and thinking_policy.applies_to_model(
                self.model, capability_key=capability_key
            ):
                kwargs["reasoning"] = {"effort": thinking_policy.openai_reasoning_effort}
            request = self.client.responses.create
        else:
            kwargs.update(
                messages=[{"role": "user", "content": "Reply with OK."}],
                max_completion_tokens=1024,
            )
            kwargs.update(thinking_policy.to_openai_params(
                self.model,
                openrouter=_is_openrouter_endpoint(getattr(self, "base_url", "")),
                capability_key=capability_key,
            ))
            request = self.client.chat.completions.create
        for attempt in range(self.max_retries + 1):
            try:
                self._ensure_auth_ready_sync(force=True)
                response = request(**kwargs)
                if self.use_responses_api and getattr(response, "status", None) in {"failed", "cancelled"}:
                    raise LLMError(f"Responses validation failed: {getattr(response, 'error', None)}")
                logger.debug("OpenAI configuration validated through model inference")
                return True
            except Exception as exc:
                if getattr(exc, "status_code", None) == 429 and attempt < self.max_retries:
                    delay = _provider_retry_after(exc)
                    if delay is None:
                        delay = min(60.0, 2.0 ** attempt)
                    logger.warning(f"OpenAI startup validation rate limited; retrying in {delay:.1f}s")
                    time.sleep(max(0.0, delay))
                    continue
                logger.error("OpenAI inference configuration validation failed: {}",
                             _public_provider_error(exc, getattr(self, "api_key", None)))
                return False
        return False

    # CJK Unicode ranges for token estimation
    _CJK_RE = None # lazy-compiled regex

    @classmethod
    def _cjk_regex(cls):
        if cls._CJK_RE is None:
            import re
            cls._CJK_RE = re.compile(
                r'[\u4e00-\u9fff\u3400-\u4dbf\u3000-\u303f'
                r'\uff00-\uffef\u3040-\u309f\u30a0-\u30ff'
                r'\uac00-\ud7af]'
            )
        return cls._CJK_RE

    def estimate_tokens(self, text: str) -> int:
        """Estimate token count from text using character-based approximation.

        CJK characters average ~1 char per token; Latin text averages ~4
        chars per token. We count CJK characters separately to avoid the
        massive underestimation that a flat 3-chars-per-token rule causes
        on Chinese/Japanese/Korean content.

        Args:
            text: Text to estimate tokens for

        Returns:
            Estimated token count
        """
        if not text:
            return 0
        cjk_count = len(self._cjk_regex().findall(text))
        non_cjk_count = len(text) - cjk_count
        # CJK: ~1 char/token; non-CJK: ~3.5 chars/token (conservative)
        return cjk_count + non_cjk_count // 3


    async def call(
        self,
        system_prompt: str,
        messages: List[Dict[str, str]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None, # Deprecated: uses model's default
        response_format: Optional[Dict[str, Any]] = None,
        cache_policy: Optional[CachePolicy] = None,
        thinking_policy: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Call OpenAI API with context management.

        Args:
            system_prompt: System prompt
            messages: List of messages
            tools: List of available tools
            temperature: Temperature parameter (None = use default_temperature; default_temperature=None means don't send)
            max_tokens: Deprecated - model uses its default output limit
            response_format: Optional dict like ``{"type": "json_object"}``.
                When passed, callers must include the word ``json`` in their
                system prompt or the API will reject the request. Falls back
                to no response_format if the model rejects it.
            cache_policy: Prompt-cache policy. OpenAI / Azure cache on
                prefix match automatically — this parameter is plumbed here
                only so the Agent doesn't need provider-specific code paths.
            thinking_policy: Reasoning / extended-thinking config.
                Triggers ``reasoning_effort`` on o-series models.

        Returns:
            Response dictionary
        """
        try:
            # Context sizing is managed upstream by the agent loop's
            # two-tier compaction (``copanion.core.compaction``). This
            # client is now a thin request builder: strip internal keys,
            # guard against orphaned tool messages as a defensive check,
            # then send.
            all_messages = [{"role": "system", "content": system_prompt}]
            for m in messages:
                clean = {k: v for k, v in m.items() if not k.startswith("_")}
                all_messages.append(clean)

            # Defensive: the tool_calls/tool_result pairing must be symmetric or
            # the provider 400s. Two complementary orphan shapes can appear when
            # a history snapshot is taken mid-flight (e.g. while a tool is still
            # executing) or from a malformed caller-supplied history:
            #
            #   1. An assistant message that declares tool_calls whose results
            #      have not been appended yet ("must be followed by tool messages
            #      responding to each tool_call_id").
            #   2. A tool message whose declaring assistant tool_calls is absent.
            #
            # Pass A demotes any assistant turn with unanswered tool_calls to a
            # plain assistant text turn (preserving its reasoning content), then
            # Pass B drops tool messages left without a declaring assistant.
            _answered_ids: set = {
                m.get("tool_call_id")
                for m in all_messages
                if m.get("role") == "tool"
            }
            _pruned: list = []
            for msg in all_messages:
                if msg.get("role") == "assistant" and msg.get("tool_calls"):
                    ids = [tc.get("id") for tc in msg["tool_calls"]]
                    unanswered = [i for i in ids if i not in _answered_ids]
                    if unanswered:
                        logger.warning(
                            f"Dropping assistant tool_calls turn with "
                            f"{len(unanswered)}/{len(ids)} unanswered call(s)"
                        )
                        content = msg.get("content")
                        if content:
                            _pruned.append({"role": "assistant", "content": content})
                        continue
                _pruned.append(msg)
            all_messages = _pruned

            _seen_tool_call_ids: set = set()
            _clean: list = []
            for msg in all_messages:
                if msg.get("role") == "assistant" and msg.get("tool_calls"):
                    for tc in msg["tool_calls"]:
                        _seen_tool_call_ids.add(tc.get("id"))
                    _clean.append(msg)
                elif msg.get("role") == "tool":
                    if msg.get("tool_call_id") in _seen_tool_call_ids:
                        _clean.append(msg)
                    else:
                        logger.warning(
                            f"Dropping orphaned tool message (id={msg.get('tool_call_id')})"
                        )
                else:
                    _clean.append(msg)
            all_messages = _clean

            if self.use_responses_api:
                return await self._call_responses_api(
                    all_messages,
                    tools=tools,
                    temperature=temperature,
                    response_format=response_format,
                    thinking_policy=thinking_policy,
                )

            # Anthropic prompt caching is opt-in: place ``cache_control``
            # breakpoints on the stable prefix so multi-turn Claude calls reuse
            # the cached system + history instead of re-billing them every turn.
            # No-op for non-Claude models (OpenAI/Gemini auto-cache by prefix).
            if (
                cache_policy is not None
                and cache_policy.enabled
                and _model_is_anthropic(self.model)
            ):
                try:
                    all_messages = _apply_anthropic_cache_control(
                        all_messages, ttl_hint=cache_policy.ttl_hint
                    )
                except Exception:
                    logger.bind(subsystem="cache", event="cache_control_error").exception(
                        "failed to apply Anthropic cache_control markers"
                    )

            effective_temperature = temperature if temperature is not None else self.default_temperature

            # Prepare request kwargs (no max_tokens - use model's default)
            kwargs: Dict[str, Any] = {
                "model": self.model,
                "messages": all_messages,
            }
            if (
                effective_temperature is not None
                and self._supports_custom_temperature
                and self._reasoning_capability_key
                not in _TEMPERATURE_UNSUPPORTED_ENDPOINTS
            ):
                kwargs["temperature"] = effective_temperature

            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"

            if response_format:
                kwargs["response_format"] = response_format

            # Reasoning-mode hint. ThinkingPolicy.to_openai_params decides the
            # shape (native ``reasoning_effort`` vs OpenRouter ``extra_body``)
            # and whether to emit at all: it is sent OPTIMISTICALLY (no name
            # guessing) and suppressed for any model previously found not to
            # accept it (see the param-rejection retry below), or via the
            # ``agent_reasoning_effort_supported`` override.
            if thinking_policy is not None:
                try:
                    extra = thinking_policy.to_openai_params(
                        self.model,
                        openrouter=_is_openrouter_endpoint(self.base_url),
                        capability_key=self._reasoning_capability_key,
                    )
                    if extra:
                        # ``extra_body`` (OpenRouter unified ``reasoning``) must
                        # be merged, not overwritten, so it composes with any
                        # other body extras a future caller may add.
                        extra_body = extra.pop("extra_body", None)
                        if extra_body:
                            merged = dict(kwargs.get("extra_body") or {})
                            merged.update(extra_body)
                            kwargs["extra_body"] = merged
                        if extra:
                            kwargs.update(extra)
                except Exception:
                    logger.bind(subsystem="thinking", event="params_error").exception(
                        "thinking_policy.to_openai_params failed"
                    )

            # Call API with retry for transient errors.
            # If the server rejects with context_length_exceeded, raise a
            # specific exception so the agent layer can truncate via Context
            # and retry.
            try:
                response = await self._call_with_compatibility(
                    kwargs,
                    label="OpenAI chat.completions",
                    allow_reasoning_fallback=(
                        getattr(thinking_policy, "support_override", None) is not True
                    ),
                )
            except Exception as ctx_err:
                err_str = str(ctx_err)
                if "context_length_exceeded" in err_str:
                    raise ContextLengthExceededError(
                        "Context length exceeded — caller should truncate and retry"
                    ) from ctx_err
                # Text-only model rejected native image content. Surface a
                # specific error so the agent layer can degrade by converting
                # the images to text (via image2text) and retrying.
                _low = err_str.lower()
                if "support image input" in _low or (
                    "image" in _low
                    and ("no endpoints found" in _low or "does not support" in _low)
                ):
                    raise VisionNotSupportedError(
                        "Model does not support native image input — caller should "
                        "convert images to text and retry"
                    ) from ctx_err
                # Azure / OpenAI content-policy filter. The accumulated
                # context often triggers this when technical content
                # density is high; compacting old tool results usually
                # clears the flag on retry.
                if "invalid_prompt" in err_str or "content_filter" in err_str:
                    raise ContentFilterError(
                        "Content filter rejected the prompt — caller should "
                        "compact context and retry"
                    ) from ctx_err
                raise
            self._record_usage(response)

            # Parse response
            content = ""
            reasoning_content = ""
            reasoning_details = None
            finish_reason = None
            tool_calls = []

            for choice in response.choices:
                finish_reason = getattr(choice, "finish_reason", finish_reason)
                message_content = _message_content_text(choice.message)
                if message_content:
                    content = message_content
                if not reasoning_content:
                    reasoning_content = _message_reasoning_text(choice.message)
                if reasoning_details is None:
                    reasoning_details = _message_reasoning_details(choice.message)

                if choice.message.tool_calls:
                    for tool_call in choice.message.tool_calls:
                        tool_calls.append({
                            "id": tool_call.id,
                            "name": tool_call.function.name,
                            "input": tool_call.function.arguments,
                        })

            usage_dict = _extract_usage(response)
            # log a warning when reasoning dominates the output budget
            # so configs can be tuned before bills spike.
            reasoning = usage_dict.get("reasoning_tokens", 0) or 0
            if reasoning and reasoning > (self.max_output_tokens or 0) * 0.5:
                logger.bind(subsystem="thinking", event="reasoning_heavy").warning(
                    f"reasoning_tokens={reasoning} exceeds 50% of "
                    f"max_output_tokens={self.max_output_tokens}; consider lowering effort"
                )

            return {
                "id": str(getattr(response, "id", "") or ""),
                "content": content,
                "reasoning_content": reasoning_content,
                "reasoning_replay": (
                    reasoning_content
                    if _is_openrouter_endpoint(self.base_url)
                    else ""
                ),
                "reasoning_details": reasoning_details,
                "finish_reason": finish_reason,
                "tool_calls": tool_calls if tool_calls else None,
                "usage": usage_dict,
            }

        except ContextLengthExceededError:
            raise # Let the agent layer handle this specifically
        except ContentFilterError:
            # Let the agent layer handle the filter via its own
            # compact-and-retry path. Without this branch the catch-all
            # below would re-wrap the exception as plain ``LLMError``
            # and the agent's ``except ContentFilterError`` handler
            # would never fire.
            raise
        except VisionNotSupportedError:
            # Let the agent layer degrade gracefully (convert images to
            # text via image2text and retry). Same rationale as the
            # ContentFilterError passthrough above.
            raise
        except Exception as e:
            friendly = _public_provider_error(e, getattr(self, "api_key", None))
            # Transport timeouts can have an empty str(exc). Keep the type so
            # downstream runners can distinguish recoverable provider failures.
            detail = f"{type(e).__name__}: {friendly}" if friendly else type(e).__name__
            logger.error("OpenAI API call failed: {}", detail)
            raise LLMError(f"OpenAI API call failed: {detail}") from None

    async def call_with_vision(
        self,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        image_path: Optional[str] = None,
        image_url: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None, # Deprecated: uses model's default
    ) -> Dict[str, Any]:
        """Call OpenAI API with vision and context management.

        Args:
            system_prompt: System prompt
            messages: List of messages
            image_path: Path to local image
            image_url: URL of image
            tools: List of available tools
            temperature: Temperature parameter (None = use default_temperature; default_temperature=None means don't send)
            max_tokens: Deprecated - model uses its default output limit

        Returns:
            Response dictionary
        """
        try:
            # Context sizing is managed upstream by the agent loop's
            # two-tier compaction (``copanion.core.compaction``). This
            # path attaches the image to the first user message and
            # forwards straight to the API.
            prepared_messages = list(messages)

            # Attach image (base64 data URL or remote URL) to the first
            # user message if one was supplied.
            if image_path or image_url:
                image_content = []
                if image_path and os.path.exists(image_path):
                    with open(image_path, "rb") as f:
                        image_data = base64.standard_b64encode(f.read()).decode("utf-8")
                    ext = os.path.splitext(image_path)[1].lower()
                    media_type = "image/png" if ext == ".png" else "image/jpeg"
                    image_content.append({
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{media_type};base64,{image_data}",
                        },
                    })
                elif image_url:
                    image_content.append({
                        "type": "image_url",
                        "image_url": {"url": image_url},
                    })

                if prepared_messages and prepared_messages[0].get("role") == "user":
                    first = dict(prepared_messages[0])
                    if isinstance(first.get("content"), str):
                        image_content.append({"type": "text", "text": first["content"]})
                        first["content"] = image_content
                    else:
                        first["content"] = list(first["content"]) + image_content
                    prepared_messages[0] = first

            # Strip internal keys (e.g. ``_source_msg``) and assemble the
            # final payload with the system prompt up front.
            all_messages = [{"role": "system", "content": system_prompt}]
            all_messages.extend(
                {k: v for k, v in m.items() if not k.startswith("_")}
                for m in prepared_messages
            )

            # Safety net: drop orphaned tool messages (same as in call())
            _seen_tc_ids: set = set()
            _cleaned: list = []
            for msg in all_messages:
                if msg.get("role") == "assistant" and msg.get("tool_calls"):
                    for tc in msg["tool_calls"]:
                        _seen_tc_ids.add(tc.get("id"))
                    _cleaned.append(msg)
                elif msg.get("role") == "tool":
                    if msg.get("tool_call_id") in _seen_tc_ids:
                        _cleaned.append(msg)
                    else:
                        logger.warning(
                            f"Dropping orphaned tool message (id={msg.get('tool_call_id')})"
                        )
                else:
                    _cleaned.append(msg)
            all_messages = _cleaned

            effective_temperature = temperature if temperature is not None else self.default_temperature

            # Prepare request kwargs (no max_tokens - use model's default)
            kwargs: Dict[str, Any] = {
                "model": self.model,
                "messages": all_messages,
            }
            if (
                effective_temperature is not None
                and self._supports_custom_temperature
                and self._reasoning_capability_key
                not in _TEMPERATURE_UNSUPPORTED_ENDPOINTS
            ):
                kwargs["temperature"] = effective_temperature

            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"

            # Call API with retry for transient errors
            try:
                response = await self._call_with_compatibility(
                    kwargs,
                    label="OpenAI vision chat.completions",
                )
            except Exception as ctx_err:
                err_str = str(ctx_err)
                if "context_length_exceeded" in err_str:
                    raise ContextLengthExceededError(
                        "Context length exceeded — caller should truncate and retry"
                    ) from ctx_err
                low = err_str.lower()
                if "support image input" in low or (
                    "image" in low
                    and ("no endpoints found" in low or "does not support" in low)
                ):
                    raise VisionNotSupportedError(
                        "Model does not support native image input"
                    ) from ctx_err
                raise
            self._record_usage(response)

            # Parse response
            content = ""
            reasoning_content = ""
            reasoning_details = None
            finish_reason = None
            tool_calls = []

            for choice in response.choices:
                finish_reason = getattr(choice, "finish_reason", finish_reason)
                message_content = _message_content_text(choice.message)
                if message_content:
                    content = message_content
                if not reasoning_content:
                    reasoning_content = _message_reasoning_text(choice.message)
                if reasoning_details is None:
                    reasoning_details = _message_reasoning_details(choice.message)

                if choice.message.tool_calls:
                    for tool_call in choice.message.tool_calls:
                        tool_calls.append({
                            "id": tool_call.id,
                            "name": tool_call.function.name,
                            "input": tool_call.function.arguments,
                        })

            return {
                "id": str(getattr(response, "id", "") or ""),
                "content": content,
                "reasoning_content": reasoning_content,
                "reasoning_replay": (
                    reasoning_content
                    if _is_openrouter_endpoint(self.base_url)
                    else ""
                ),
                "reasoning_details": reasoning_details,
                "finish_reason": finish_reason,
                "tool_calls": tool_calls if tool_calls else None,
                "usage": _extract_usage(response),
            }

        except ContextLengthExceededError:
            raise # Let the agent layer handle this specifically
        except VisionNotSupportedError:
            raise
        except Exception as e:
            detail = _public_provider_error(e, getattr(self, "api_key", None))
            logger.error("OpenAI vision API call failed: {}", detail)
            raise LLMError(f"OpenAI vision API call failed: {detail}") from None
