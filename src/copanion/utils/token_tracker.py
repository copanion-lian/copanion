"""Token usage tracker with JSON file persistence."""

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from loguru import logger

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo


# ── Model pricing ────────────────────────────────────────────────────

_MODEL_RATES: Optional[Dict[str, Dict[str, float]]] = None
_WARNED_MODELS: set = set()  # once-per-model missing-rate warnings


def _load_model_rates() -> Dict[str, Dict[str, Any]]:
    """Load per-million-token USD rates and capabilities from the bundled JSON.

    Table keys must be lowercase. Model names are lower-cased before
    lookup so mixed-case API responses match correctly.

    Each entry contains the cost fields used by ``estimate_cost`` plus
    the optional capability fields (``context``, ``max_output``) used
    by ``resolve_model_capabilities``. The two concerns share one file
    because the data comes from the same source per provider, but
    callers only read the fields they need.
    """
    global _MODEL_RATES
    if _MODEL_RATES is not None:
        return _MODEL_RATES
    try:
        rates_path = Path(__file__).resolve().parent.parent / "data" / "model_rates.json"
        raw = json.loads(rates_path.read_text(encoding="utf-8"))
        _MODEL_RATES = {
            k: v for k, v in raw.items() if not k.startswith("_")
        }
    except Exception as e:
        logger.warning(f"Failed to load model_rates.json: {e}")
        _MODEL_RATES = {}
    return _MODEL_RATES


def _lookup_entry(model: str) -> Optional[Dict[str, Any]]:
    """Return the rates/capabilities entry that best matches ``model``.

    Uses the same case-insensitive longest-prefix logic as
    ``estimate_cost`` so cost and capabilities always agree on which
    entry won. Exact match wins; otherwise the longest key that the
    lower-cased model id starts with.
    """
    rates = _load_model_rates()
    model_lower = model.lower()
    rate = rates.get(model_lower)
    if rate is not None:
        return rate
    for key in sorted(rates.keys(), key=len, reverse=True):
        if model_lower.startswith(key):
            return rates[key]
    return None


def resolve_model_capabilities(model: str) -> Dict[str, Optional[int]]:
    """Return the bundled capability hints for ``model``.

    Looks up ``context`` and ``max_output`` (both optional) in
    ``model_rates.json``. Missing fields come back as ``None`` — the
    caller decides whether to fall back to a global default. Empty
    string / blank model returns an empty result.

    Used by ``initialize_llm_client`` to auto-fill
    ``LLM_MAX_CONTEXT_TOKENS`` / ``LLM_MAX_OUTPUT_TOKENS`` when the
    user has them at the sentinel value ``0``.
    """
    if not model or not model.strip():
        return {"context": None, "max_output": None}
    entry = _lookup_entry(model)
    if not entry:
        return {"context": None, "max_output": None}
    ctx = entry.get("context")
    out = entry.get("max_output")
    return {
        "context": int(ctx) if isinstance(ctx, (int, float)) and ctx > 0 else None,
        "max_output": int(out) if isinstance(out, (int, float)) and out > 0 else None,
    }


def estimate_cost(
    model: str,
    input_tokens: int = 0,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_tokens: int = 0,
    image_input_tokens: int = 0,
) -> float:
    """Estimate cost in USD for a given token breakdown.

    Uses the ``model_rates.json`` lookup. Falls back to the longest
    prefix match (e.g. ``gpt-4.1-2025-04-14`` matches ``gpt-4.1``).
    Returns 0.0 if no rate is found (and logs a once-per-model warning).

    **Caller convention for output_tokens**: pass the full
    ``completion_tokens`` value from the API response. On OpenAI's
    o-series and Anthropic extended thinking, reasoning/thinking tokens
    are already *included* in ``completion_tokens`` and are billed at
    the output rate — do NOT subtract them before calling this function.

    **Caller convention for image_input_tokens**: this is the
    ``input_tokens_details.image_tokens`` value from the Images API
    (e.g. ``gpt-image-2`` edits with reference images). It is a *strict
    subset* of ``input_tokens`` and is billed at the higher
    ``image_input`` rate. The function deducts it from the text input
    bucket so it is not double-counted at the cheaper text rate.

    Rate fields per model in ``model_rates.json``:
        - ``input``: USD per 1M non-cached text input tokens.
        - ``cached_input``: USD per 1M cached text input tokens.
        - ``output``: USD per 1M output tokens (incl. reasoning).
        - ``cache_creation`` (optional): USD per 1M cache-creation
          tokens. Defaults to ``input`` rate when absent. Anthropic
          charges ~1.25× the input rate for cache writes; OpenAI
          reports 0 cache-creation tokens so this has no effect there.
        - ``image_input`` (optional): USD per 1M image-input tokens
          (gpt-image-* edit endpoint). Defaults to ``input`` when
          absent so non-image models stay backward compatible.
        - ``image_cached_input`` (optional): USD per 1M cached
          image-input tokens. Defaults to ``cached_input``.
    """
    model_lower = model.lower()
    rate = _lookup_entry(model_lower)
    if rate is None:
        if model_lower not in _WARNED_MODELS:
            _WARNED_MODELS.add(model_lower)
            logger.warning(
                f"estimate_cost: no rate found for model '{model}' — "
                f"cost will be reported as $0. Add an entry to "
                f"model_rates.json to enable cost tracking."
            )
        return 0.0

    # Image input tokens are a subset of the total input tokens. Both
    # cached and non-cached portions live inside `input_tokens`; the
    # API does not currently surface a per-modality cached split, so we
    # treat all image-input tokens as non-cached for billing purposes.
    # Subtract image tokens from the text input bucket before
    # splitting the remainder into cached vs non-cached text.
    text_input = max(0, input_tokens - image_input_tokens)
    non_cached_text = max(0, text_input - cached_input_tokens)
    per_million = 1_000_000
    cost = (
        non_cached_text * rate.get("input", 0)
        + cached_input_tokens * rate.get("cached_input", rate.get("input", 0))
        + image_input_tokens * rate.get("image_input", rate.get("input", 0))
        + output_tokens * rate.get("output", 0)
        + cache_creation_tokens * rate.get("cache_creation", rate.get("input", 0))
    ) / per_million
    return cost


_DEFAULT_BUCKET = {
    "input_tokens": 0,
    "output_tokens": 0,
    "cached_input_tokens": 0,
    "cache_creation_tokens": 0,
    "reasoning_tokens": 0,
    "image_input_tokens": 0,
    "request_count": 0,
    "estimated_cost": 0.0,
}


class TokenTracker:
    """Tracks daily LLM API token consumption with JSON file persistence.

    Aggregates all token types by date (in the configured timezone)
    and persists to a JSON file so stats survive restarts.
    """

    def __init__(self, store_path: str, timezone_str: str = ""):
        """
        Args:
            store_path: Path to the JSON file for persistence.
            timezone_str: IANA timezone string (e.g. "Asia/Shanghai").
                          Empty string means auto-detect from OS.
        """
        self._path = Path(store_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

        # Resolve timezone
        if timezone_str:
            try:
                self._tz = ZoneInfo(timezone_str)
            except Exception:
                logger.warning(f"Invalid timezone '{timezone_str}', falling back to local")
                self._tz = self._detect_local_tz()
        else:
            self._tz = self._detect_local_tz()

        self._data: Dict[str, Dict[str, Any]] = {}
        self._load()

    # ── Public API ───────────────────────────────────────────────────

    def record(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        *,
        cached_input_tokens: int = 0,
        cache_creation_tokens: int = 0,
        reasoning_tokens: int = 0,
        image_input_tokens: int = 0,
        model: str = "",
    ) -> None:
        """Record token usage for a single LLM API call.

        Args:
            prompt_tokens: Total input tokens (including cached and any
                image-input tokens).
            completion_tokens: Total output tokens.
            cached_input_tokens: Tokens served from cache (subset of
                input).
            cache_creation_tokens: Tokens written to cache this call.
            reasoning_tokens: Tokens used for chain-of-thought reasoning.
            image_input_tokens: Image-input tokens (subset of input).
                Set by the Images API edit endpoint when reference
                images are passed; billed at the higher ``image_input``
                rate.
            model: Model name for cost estimation.
        """
        date_str = datetime.now(self._tz).strftime("%Y-%m-%d")
        cost = estimate_cost(
            model=model,
            input_tokens=prompt_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=completion_tokens,
            cache_creation_tokens=cache_creation_tokens,
            image_input_tokens=image_input_tokens,
        ) if model else 0.0

        with self._lock:
            bucket = self._data.setdefault(date_str, dict(_DEFAULT_BUCKET))
            # Back-compat: ensure old persisted buckets have new keys
            for key, default in _DEFAULT_BUCKET.items():
                bucket.setdefault(key, default)
            bucket["input_tokens"] += prompt_tokens
            bucket["output_tokens"] += completion_tokens
            bucket["cached_input_tokens"] += cached_input_tokens
            bucket["cache_creation_tokens"] += cache_creation_tokens
            bucket["reasoning_tokens"] += reasoning_tokens
            bucket["image_input_tokens"] += image_input_tokens
            bucket["request_count"] += 1
            bucket["estimated_cost"] += cost
            self._save()

    def get_daily_stats(self, days: int = 30) -> List[Dict[str, Any]]:
        """Return daily stats for the most recent *days* days, sorted by date."""
        with self._lock:
            sorted_dates = sorted(self._data.keys(), reverse=True)[:days]
        result = []
        for d in sorted(sorted_dates):
            entry = self._data[d]
            result.append({
                "date": d,
                "input_tokens": entry.get("input_tokens", 0),
                "output_tokens": entry.get("output_tokens", 0),
                "cached_input_tokens": entry.get("cached_input_tokens", 0),
                "cache_creation_tokens": entry.get("cache_creation_tokens", 0),
                "reasoning_tokens": entry.get("reasoning_tokens", 0),
                "image_input_tokens": entry.get("image_input_tokens", 0),
                "request_count": entry.get("request_count", 0),
                "estimated_cost": round(entry.get("estimated_cost", 0.0), 4),
            })
        return result

    def get_total_stats(self) -> Dict[str, Any]:
        """Return all-time totals."""
        totals: Dict[str, Any] = dict(_DEFAULT_BUCKET)
        with self._lock:
            for entry in self._data.values():
                for key in _DEFAULT_BUCKET:
                    totals[key] = totals.get(key, 0) + entry.get(key, 0)
        totals["estimated_cost"] = round(totals.get("estimated_cost", 0.0), 4)
        return totals

    # ── Persistence ──────────────────────────────────────────────────

    def _load(self) -> None:
        if self._path.exists():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = raw
                    logger.debug(f"Loaded token usage data ({len(self._data)} days)")
            except Exception as e:
                logger.warning(f"Failed to load token usage file: {e}")

    def _save(self) -> None:
        try:
            from copanion.utils.atomic import atomic_write_text

            atomic_write_text(
                self._path,
                json.dumps(self._data, indent=2, ensure_ascii=False),
            )
        except Exception as e:
            logger.warning(f"Failed to save token usage file: {e}")

    # ── Helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _detect_local_tz() -> Any:
        """Best-effort local timezone detection."""
        try:
            import time as _time
            if _time.timezone == 0 and not _time.daylight:
                return timezone.utc
            # Try to read /etc/timezone or TZ env var
            import os
            tz_name = os.environ.get("TZ", "")
            if tz_name:
                return ZoneInfo(tz_name)
            tz_file = Path("/etc/timezone")
            if tz_file.exists():
                tz_name = tz_file.read_text().strip()
                if tz_name:
                    return ZoneInfo(tz_name)
            # Fallback: use the system's UTC offset to pick a fixed offset
            return timezone.utc
        except Exception:
            return timezone.utc
