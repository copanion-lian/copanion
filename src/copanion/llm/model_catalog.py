"""Model list and per-run validation for the web UI model picker.

The list comes from the configured OpenAI-compatible endpoint itself
(``models.list()`` through the main client's SDK client, so the same base URL
and credentials). ``WEBUI_MODELS`` narrows it, adds ids the endpoint does not
list, and stands in for the list when the endpoint cannot give one; with
neither, only the configured model is offered.

Azure OpenAI lists the base models of the resource, while a request names a
deployment, so its list is not used: ``WEBUI_MODELS`` names the deployments.

Some endpoints say more than an id per model. Where the listing names the
reasoning-effort levels a model takes, that model is offered exactly those;
a model the listing marks as serving no chat endpoint is left out.
"""

from __future__ import annotations

import asyncio
import fnmatch
import inspect
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from loguru import logger
from openai import AsyncAzureOpenAI

from copanion.llm.model_selection import (
    ADAPTIVE_REASONING_EFFORT,
    REASONING_EFFORTS,
    known_token_limits,
    match_reasoning_effort,
    normalize_reasoning_effort,
    provider_reasoning_efforts,
)
from copanion.llm.thinking import (
    _parse_support_override,
    model_reasoning_known_unsupported,
)
from copanion.utils.config import get_settings


# Ids that are clearly not chat models. Deliberately narrow: a model the
# heuristic misses stays selectable, a chat model it drops would be lost.
_NON_CHAT_ID = re.compile(
    r"embed|whisper|transcri|moderation|rerank|realtime|dall-e|stable-diffusion"
    r"|(?:^|[^a-z0-9])(?:tts|audio|speech|image|imagen|sora|davinci|babbage)"
    r"(?:$|[^a-z0-9])",
    re.IGNORECASE,
)


# Endpoints a conversation can run on. A model listed with endpoints but
# none of these (a decision or embedding service, say) cannot take a chat.
_CHAT_ENDPOINTS = ("/chat/completions", "/responses")


class ModelSelectionError(ValueError):
    """The requested model or reasoning effort cannot be used for a run."""


@dataclass(frozen=True)
class _Listed:
    """What the endpoint's own list says about one model beyond its id."""

    efforts: Optional[Tuple[str, ...]] = None  # None: the listing does not say
    chat: Optional[bool] = None                # False: serves no chat endpoint


def _field(item: Any, name: str) -> Any:
    """Read ``name`` from a listed model, a dict or an SDK object."""
    if isinstance(item, dict):
        return item.get(name)
    value = getattr(item, name, None)
    if value is None:
        extra = getattr(item, "model_extra", None)
        if isinstance(extra, dict):
            value = extra.get(name)
    return value


def _describe(item: Any) -> _Listed:
    """Read the optional details an endpoint attaches to a listed model.

    Known shape (Copilot-style proxies)::

        {"id": ..., "capabilities": {"supportedEfforts": ["low", "high"],
                                     "supportedEndpoints": ["/responses"]}}

    Anything else leaves the detail unknown, which keeps the model listed
    and gives it the general effort list.
    """
    capabilities = _field(item, "capabilities")
    efforts = provider_reasoning_efforts(_field(capabilities, "supportedEfforts"))
    chat: Optional[bool] = None
    endpoints = _field(capabilities, "supportedEndpoints")
    if isinstance(endpoints, (list, tuple)) and endpoints:
        names = [str(entry).lower() for entry in endpoints]
        chat = any(name.endswith(endpoint) for name in names for endpoint in _CHAT_ENDPOINTS)
    return _Listed(efforts=efforts, chat=chat)


@dataclass(frozen=True)
class RunModelChoice:
    """Validated per-run choice plus the values the run will really use."""

    model: Optional[str]
    reasoning_effort: Optional[str]
    effective_model: Optional[str]
    effective_reasoning_effort: str


def _parse_patterns(raw: Any) -> List[str]:
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


def _is_glob(pattern: str) -> bool:
    return any(char in pattern for char in "*?[")


def _unique(ids: List[str]) -> List[str]:
    return list(dict.fromkeys(ids))


def _select(
    listed: List[str],
    patterns: List[str],
    details: Optional[Dict[str, _Listed]] = None,
) -> List[str]:
    """Pick the chat models to offer from what the endpoint listed."""
    listed = _unique(listed)
    details = details or {}

    def not_chat(model_id: str) -> bool:
        described = details.get(model_id)
        if described is not None and described.chat is not None:
            return not described.chat  # the endpoint's own word beats the name
        return bool(_NON_CHAT_ID.search(model_id))

    if not patterns:
        return sorted(
            (model_id for model_id in listed if not not_chat(model_id)),
            key=str.lower,
        )
    ranked: List[Tuple[int, str]] = []
    for model_id in listed:
        lowered = model_id.lower()
        for index, pattern in enumerate(patterns):
            if _is_glob(pattern):
                # A glob is a broad net, so the non-chat filter still applies;
                # an id spelled out in full is taken at its word.
                if not_chat(model_id):
                    continue
                matched = fnmatch.fnmatchcase(lowered, pattern.lower())
            else:
                matched = lowered == pattern.lower()
            if matched:
                ranked.append((index, model_id))
                break
    # Ids spelled out in full are offered even where the endpoint leaves them
    # out of its list, as many do for aliases and deployments.
    known = {model_id.lower() for model_id in listed}
    ranked.extend(
        (index, pattern)
        for index, pattern in enumerate(patterns)
        if not _is_glob(pattern) and pattern.lower() not in known
    )
    return _unique([model_id for _, model_id in sorted(ranked, key=lambda r: (r[0], r[1].lower()))])


def _listing_error(exc: BaseException, timeout: float) -> str:
    """Describe a failed listing without reflecting provider text.

    Provider messages can echo keys or credentialed URLs, so only the
    exception class and HTTP status are used.
    """
    name = type(exc).__name__
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "Timeout" in name:
        return f"Timed out listing models after {timeout:g}s"
    status = getattr(exc, "status_code", None)
    if status in (401, 403, 407):
        return "Endpoint rejected the credentials or denied access to its model list"
    if status in (404, 405, 501):
        return f"Endpoint does not offer a model list (HTTP {status})"
    if isinstance(status, int):
        return f"Endpoint returned HTTP {status} for its model list"
    if "Connection" in name:
        return "Could not reach the endpoint to list models"
    if isinstance(exc, _ListingUnavailable):
        return str(exc) or "The model client cannot list models"
    return f"Could not list models ({name})"


def _clip(value: str, limit: int = 120) -> str:
    return value if len(value) <= limit else value[:limit] + "…"


class _ListingUnavailable(RuntimeError):
    """No list to ask for. A message, if any, is ours and safe to show."""


_AZURE_HOSTS = (".openai.azure.com", ".cognitiveservices.azure.com", ".services.ai.azure.com")


def _is_azure(sdk_client: Any) -> bool:
    if isinstance(sdk_client, AsyncAzureOpenAI):
        return True
    host = urlsplit(str(getattr(sdk_client, "base_url", "") or "")).hostname or ""
    return host.endswith(_AZURE_HOSTS)


class ModelCatalog:
    """Cached model list for one LLM client."""

    def __init__(
        self,
        llm_client: Any,
        *,
        ttl_seconds: float = 300.0,
        error_ttl_seconds: float = 30.0,
        timeout_seconds: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.llm_client = llm_client
        self._ttl = ttl_seconds
        # A failed listing is retried sooner than a good one is refreshed.
        self._error_ttl = error_ttl_seconds
        self._timeout = timeout_seconds
        self._clock = clock
        self._listing: Optional[Tuple[List[str], str, Optional[str]]] = None
        self._expires_at = 0.0
        # What the endpoint last listed successfully. A transient listing
        # failure must not turn a model the user was just offered into an
        # "unknown model" error.
        self._last_listed: List[str] = []
        # Per-model details from the last successful listing; kept through a
        # failed refresh for the same reason.
        self._details: Dict[str, _Listed] = {}
        self._lock = asyncio.Lock()

    # ── Defaults ─────────────────────────────────────────────────────────

    @property
    def _client(self) -> Any:
        """The configured client itself, not a per-run model view of it."""
        return getattr(self.llm_client, "delegate", self.llm_client)

    @property
    def default_model(self) -> str:
        model = getattr(self._client, "model", None)
        return model if isinstance(model, str) else ""

    def default_reasoning_effort(self) -> str:
        configured = getattr(get_settings(), "agent_reasoning_effort", None)
        return normalize_reasoning_effort(configured) or "disabled"

    def reasoning_efforts(self) -> List[str]:
        """Selectable efforts for a model whose own levels are not known.

        Lowest first; ``disabled`` sends no effort, so the model uses its own
        default.
        """
        efforts = list(REASONING_EFFORTS)
        if self.default_reasoning_effort() == ADAPTIVE_REASONING_EFFORT:
            efforts.append(ADAPTIVE_REASONING_EFFORT)
        return efforts

    def _listed_efforts(self, model_id: str) -> Optional[List[str]]:
        """The list for a model the endpoint described, else ``None``."""
        described = self._details.get(model_id)
        if described is None or described.efforts is None:
            return None
        efforts = ["disabled", *described.efforts]
        if self.default_reasoning_effort() == ADAPTIVE_REASONING_EFFORT:
            efforts.append(ADAPTIVE_REASONING_EFFORT)
        return efforts

    def reasoning_efforts_for(self, model_id: str) -> List[str]:
        """Efforts a run on ``model_id`` can ask for, lowest first."""
        listed = self._listed_efforts(model_id)
        return listed if listed is not None else self.reasoning_efforts()

    # ── Listing ──────────────────────────────────────────────────────────

    async def _list_endpoint_models(self) -> Dict[str, _Listed]:
        """Ids the endpoint lists, in its order, with what it says of each."""
        sdk_client = getattr(self._client, "async_client", None)
        list_models = getattr(getattr(sdk_client, "models", None), "list", None)
        if not callable(list_models):
            raise _ListingUnavailable()
        if _is_azure(sdk_client):
            raise _ListingUnavailable(
                "Azure does not list deployments. Name them in WEBUI_MODELS to offer them here"
            )

        async def collect() -> Dict[str, _Listed]:
            result = list_models(timeout=self._timeout)
            if not hasattr(result, "__aiter__") and inspect.isawaitable(result):
                result = await result
            if hasattr(result, "__aiter__"):
                # The SDK returns an async-iterable page of models.
                items = [item async for item in result]
            else:
                items = list(getattr(result, "data", result) or [])
            listed: Dict[str, _Listed] = {}
            for item in items:
                model_id = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
                if isinstance(model_id, str) and model_id.strip():
                    listed.setdefault(model_id.strip(), _describe(item))
            return listed

        return await asyncio.wait_for(collect(), timeout=self._timeout)

    async def _refresh(self) -> Tuple[List[str], str, Optional[str]]:
        patterns = _parse_patterns(getattr(get_settings(), "webui_models", ""))
        try:
            listed = await self._list_endpoint_models()
        except Exception as exc:
            error = _listing_error(exc, self._timeout)
            logger.warning(f"Model list unavailable: {error}")
            configured = _unique([p for p in patterns if not _is_glob(p)])
            if configured:
                # On Azure the setting is the list, not a stand-in for one.
                is_azure = _is_azure(getattr(self._client, "async_client", None))
                return configured, "configured", None if is_azure else error
            return [], "fallback", error
        selected = _select(list(listed), patterns, listed)
        self._last_listed = selected
        self._details = listed
        return selected, "endpoint", None

    async def _current_listing(self, refresh: bool) -> Tuple[List[str], str, Optional[str]]:
        async with self._lock:
            if refresh or self._listing is None or self._clock() >= self._expires_at:
                self._listing = await self._refresh()
                ttl = self._ttl if self._listing[2] is None else self._error_ttl
                self._expires_at = self._clock() + ttl
            return self._listing

    # ── Public API ───────────────────────────────────────────────────────

    def _reasoning_support(self, model_id: str, override: Optional[bool]) -> str:
        if override is not None:
            return "supported" if override else "unsupported"
        key_for = getattr(self._client, "_capability_key_for", None)
        key = key_for(model_id) if callable(key_for) else model_id
        if isinstance(key, str) and model_reasoning_known_unsupported(key):
            return "unsupported"
        described = self._details.get(model_id)
        if described is not None and described.efforts is not None:
            return "supported" if described.efforts else "unsupported"
        # Names cannot tell (see ``llm.thinking``): the parameter is sent
        # optimistically and dropped if the provider rejects it.
        return "unknown"

    def _token_limits(self, model_id: str, settings: Any) -> Tuple[Optional[int], Optional[int]]:
        requested_context = int(getattr(settings, "llm_max_context_tokens", 0) or 0)
        requested_output = int(getattr(settings, "llm_max_output_tokens", 0) or 0)
        if model_id == self.default_model:
            # The limits the configured client really runs with. They come from
            # LLM_MAX_* or the bundled hint; with neither, the client falls
            # back to a generic size that says nothing about the model, so
            # that one is not reported as the model's limit.
            hinted_context, hinted_output = known_token_limits(model_id)

            def _known(attribute: str, has_source: Any) -> Optional[int]:
                value = getattr(self._client, attribute, None)
                return value if has_source and isinstance(value, int) and value > 0 else None

            return (
                _known("max_context_tokens", requested_context or hinted_context),
                _known("max_output_tokens", requested_output or hinted_output),
            )
        return known_token_limits(model_id, requested_context, requested_output)

    async def get(self, refresh: bool = False) -> Dict[str, Any]:
        """Return the ``GET /api/models`` payload."""
        ids, source, error = await self._current_listing(refresh)
        settings = get_settings()
        override = _parse_support_override(
            getattr(settings, "agent_reasoning_effort_supported", "auto")
        )
        default = self.default_model
        models = []
        for model_id in _unique(([default] if default else []) + list(ids)):
            context_window, max_output_tokens = self._token_limits(model_id, settings)
            models.append({
                "id": model_id,
                "context_window": context_window,
                "max_output_tokens": max_output_tokens,
                "reasoning": self._reasoning_support(model_id, override),
                # This model's own levels where the endpoint lists them;
                # ``None`` means the general ``reasoning_efforts`` apply.
                "reasoning_efforts": self._listed_efforts(model_id),
            })
        return {
            "models": models,
            "default_model": default,
            "reasoning_efforts": self.reasoning_efforts(),
            "default_reasoning_effort": self.default_reasoning_effort(),
            "source": source,
            "error": error,
        }

    async def resolve(self, model: Any = None, reasoning_effort: Any = None) -> RunModelChoice:
        """Validate a run's ``model`` / ``reasoning_effort`` request fields.

        ``None`` or an empty string keeps the server default. Raises
        ``ModelSelectionError`` with a message fit to show the user.
        """
        default_model = self.default_model
        chosen_model: Optional[str] = None
        if model is not None:
            if not isinstance(model, str):
                raise ModelSelectionError("Invalid model: expected a string")
            chosen_model = model.strip() or None
        # A model from the last list needs no new one: the caller reads a
        # WebSocket and must not wait for an endpoint that is slow to answer.
        if (
            chosen_model
            and chosen_model != default_model
            and chosen_model not in self._last_listed
        ):
            ids, _, _ = await self._current_listing(False)
            if chosen_model not in ids:
                raise ModelSelectionError(
                    f"Unknown model '{_clip(chosen_model)}'. "
                    "Choose one of the models listed by /api/models."
                )

        chosen_effort: Optional[str] = None
        if reasoning_effort is not None:
            if not isinstance(reasoning_effort, str):
                raise ModelSelectionError("Invalid reasoning_effort: expected a string")
            if reasoning_effort.strip():
                # Checked against the levels of the model the run will use.
                target = chosen_model or default_model
                if self._listing is None:
                    await self._current_listing(False)
                own = self._listed_efforts(target)
                efforts = own if own is not None else self.reasoning_efforts()
                chosen_effort = match_reasoning_effort(reasoning_effort, efforts)
                if chosen_effort is None:
                    where = f" for {_clip(target)}" if own is not None and target else ""
                    raise ModelSelectionError(
                        f"Invalid reasoning_effort '{_clip(reasoning_effort.strip())}'{where}. "
                        f"Expected one of: {', '.join(efforts)}."
                    )

        return RunModelChoice(
            model=chosen_model,
            reasoning_effort=chosen_effort,
            effective_model=chosen_model or default_model or None,
            effective_reasoning_effort=chosen_effort or self.default_reasoning_effort(),
        )
