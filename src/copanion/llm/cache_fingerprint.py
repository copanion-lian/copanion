"""Fingerprinting for the prompt-cache prefix.

Modern LLM APIs (OpenAI/Azure, Anthropic) cache prompts by prefix match.
A single non-deterministic character at the start of the system prompt
invalidates the entire cached prefix — a silent, expensive regression.

The fingerprint is a stable hash of:
    system_prompt + tool_schemas (sorted) + messages[:-1]

The last user message is excluded so the cacheable prefix stays identical
across turns. ``CacheFingerprintTracker`` watches consecutive fingerprints
and emits a ``CacheBreakEvent`` whenever the prefix *mutates* (as opposed
to cleanly extending). That event is a signal to audit the system prompt
for leaked non-determinism.

Design contract (kept by the Agent, verified here):
    * The cacheable prefix MUST stay byte-stable across turns AND across
      consecutive tasks within a session.
    * Per-task and semi-stable content (memory retrieval results, uploaded
      file listings, the skills registry, user preferences, plan status,
      active skill instructions) MUST live in cached dynamic context frames,
      while truly volatile content (UserContext, live budget, frame pointers)
      lives in the trailing user message produced by
      ``Agent._build_dynamic_context_hint``. Neither belongs in the system
      prompt.
    * Anything that mutates the system prompt mid-session is a bug; the
      tracker's WARNING log line names which segment leaked.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger


# ── Fingerprint computation ────────────────────────────────────────────


def _hash_bytes(*parts: bytes) -> str:
    """Return a stable 16-hex-char digest of the concatenated bytes."""
    h = hashlib.sha256()
    for p in parts:
        h.update(p)
    return h.hexdigest()[:16]


def compute_cacheable_fingerprint(
    system_prompt: str,
    tool_schemas: Optional[List[Dict[str, Any]]],
    messages_prefix: List[Dict[str, Any]],
) -> str:
    """Return a stable 16-hex-char hash of the cacheable prefix.

    Tool schemas are serialised with ``sort_keys=True`` so equivalent
    schemas in different key orders produce the same digest. Messages
    are hashed in iteration order (that IS the semantic order).
    """
    fp, _segments = compute_cacheable_fingerprint_with_segments(
        system_prompt, tool_schemas, messages_prefix
    )
    return fp


def compute_cacheable_fingerprint_with_segments(
    system_prompt: str,
    tool_schemas: Optional[List[Dict[str, Any]]],
    messages_prefix: List[Dict[str, Any]],
) -> Tuple[str, Dict[str, Any]]:
    """Return ``(overall_fingerprint, segments)`` where ``segments`` is
    a dict of per-block fingerprints suitable for diffing across turns.

    Segments emitted:
      * ``sys`` — hash of the system prompt.
      * ``tools`` — hash of the (sorted) tool schemas.
      * ``msg_count`` — number of cacheable messages.
      * ``msgs`` — per-message hashes (positional). Useful for
        identifying *which* historical message mutated when a break
        is detected.

    The overall hash is identical to ``compute_cacheable_fingerprint``
    so callers can pick whichever shape they need without changing the
    canonical fingerprint.
    """
    sys_bytes = system_prompt.encode("utf-8", errors="replace")
    sys_fp = _hash_bytes(b"SYS\x00", sys_bytes)
    if tool_schemas:
        tools_bytes = json.dumps(
            tool_schemas, sort_keys=True, ensure_ascii=False
        ).encode("utf-8")
    else:
        tools_bytes = b""
    tools_fp = _hash_bytes(b"TOOLS\x00", tools_bytes)
    msg_fps: List[str] = []
    msg_blocks: List[bytes] = []
    for msg in messages_prefix:
        msg_bytes = json.dumps(
            msg, sort_keys=True, ensure_ascii=False, default=str
        ).encode("utf-8")
        msg_fps.append(_hash_bytes(b"MSG\x00", msg_bytes))
        msg_blocks.append(msg_bytes)
        msg_blocks.append(b"\x01")

    h = hashlib.sha256()
    h.update(b"SYS\x00")
    h.update(sys_bytes)
    h.update(b"\x00TOOLS\x00")
    h.update(tools_bytes)
    h.update(b"\x00MSGS\x00")
    for block in msg_blocks:
        h.update(block)
    overall = h.hexdigest()[:16]
    segments: Dict[str, Any] = {
        "sys": sys_fp,
        "tools": tools_fp,
        "msg_count": len(msg_fps),
        "msgs": msg_fps,
    }
    return overall, segments


def _segment_diff(
    prev: Dict[str, Any], curr: Dict[str, Any]
) -> str:
    """Render a short human-readable diff between two segment dicts.

    Output format examples:
      * ``"sys changed"`` — the system prompt mutated (most common
        culprit: a per-turn dynamic block leaked into the system text).
      * ``"tools changed"`` — the tool schema list mutated.
      * ``"msgs: 3 changed at [4,7,12]"`` — three historical messages
        had their content mutated at those positions (often history
        compaction or in-place message rewriting).
      * ``"msgs: count 8→9 (extended)"`` — the prefix grew by one
        message; this is a *clean extension* and NOT a true break, but
        we still emit the diff so operators can see what happened.
    """
    parts: List[str] = []
    if prev.get("sys") != curr.get("sys"):
        parts.append("sys changed")
    if prev.get("tools") != curr.get("tools"):
        parts.append("tools changed")
    prev_msgs = list(prev.get("msgs") or [])
    curr_msgs = list(curr.get("msgs") or [])
    if len(prev_msgs) != len(curr_msgs):
        parts.append(
            f"msgs: count {len(prev_msgs)}→{len(curr_msgs)} "
            f"({'extended' if len(curr_msgs) > len(prev_msgs) else 'shrunk'})"
        )
    n_common = min(len(prev_msgs), len(curr_msgs))
    changed_positions = [
        i for i in range(n_common) if prev_msgs[i] != curr_msgs[i]
    ]
    if changed_positions:
        sample = changed_positions[:8]
        suffix = "" if len(changed_positions) <= 8 else f"+{len(changed_positions) - 8} more"
        parts.append(
            f"msgs: {len(changed_positions)} changed at {sample}{suffix}"
        )
    return "; ".join(parts) if parts else "no segment diff (hash collision?)"


# ── Break detection ────────────────────────────────────────────────────


@dataclass
class CacheBreakEvent:
    """Fired when the fingerprint mutates unexpectedly."""

    turn: int
    old_fingerprint: str
    new_fingerprint: str
    reason: str = "prefix mutated"
    cached_tokens_before: int = 0
    cached_tokens_after: int = 0


@dataclass
class CacheFingerprintTracker:
    """Observes the cacheable-prefix fingerprint across turns.

    Minimal state: we only need the previous fingerprint and the
    previous turn's cached-token count. Each ``observe()`` call returns
    either ``None`` (no break) or a ``CacheBreakEvent`` describing the
    regression.

    We don't attempt to distinguish "cache warm-up" (expected on the
    first few turns) from "cache break" — a drop in cached_tokens while
    fingerprint stays identical is usually provider-side warm-up. Only
    fingerprint change flags a break.

    The tracker also remembers ``last_input_tokens`` so other subsystems
    (e.g. the compaction runner) can correlate their internal counters
    with the API-side ``input_tokens`` figure when emitting summary logs.
    """

    turn: int = 0
    _last_fp: Optional[str] = field(default=None, init=False, repr=False)
    _last_cached: int = field(default=0, init=False, repr=False)
    _last_input_tokens: int = field(default=0, init=False, repr=False)
    _last_segments: Optional[Dict[str, Any]] = field(
        default=None, init=False, repr=False
    )

    @property
    def last_input_tokens(self) -> int:
        """Most recently observed API-side ``input_tokens``.

        Returns 0 before the first ``observe()`` call. Used by the
        compaction summary log to print the API token count alongside
        the autocompact internal estimate.
        """
        return self._last_input_tokens

    def observe(
        self,
        fingerprint: str,
        *,
        cached_input_tokens: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        internal_token_estimate: Optional[int] = None,
        max_context_tokens: Optional[int] = None,
        segments: Optional[Dict[str, Any]] = None,
    ) -> Optional[CacheBreakEvent]:
        """Record one turn; return a break event if detected.

        Logs a standardized line at INFO level on every call so cache
        health is always visible in the loguru stream.

        Args:
            fingerprint: Stable hash of the cacheable prefix this turn.
            cached_input_tokens: API-reported cached prefix tokens.
            input_tokens: API-reported total prompt tokens (system +
                tool schemas + messages).
            output_tokens: API-reported completion tokens.
            internal_token_estimate: Optional autocompact-runner estimate
                of conversation-history tokens. When provided alongside
                ``max_context_tokens`` an ``est_ctx=N/M (P%)`` field is
                appended to the log line so an operator can see the
                actual compaction-trigger counter — which is decoupled
                from ``input_tokens`` (the API includes the system
                prompt and tool schemas; the autocompact estimate does
                not). Without both, the field is omitted to keep
                existing log parsers working.
            max_context_tokens: Configured ``LLM_MAX_CONTEXT_TOKENS``,
                used to compute the ``%`` field above.
            segments: Optional per-segment fingerprint dict from
                ``compute_cacheable_fingerprint_with_segments``. When
                provided, the warning line emitted on a cache break
                also includes a structured diff identifying which
                prefix block actually mutated (``sys``, ``tools``,
                specific message positions). This is the signal
                operators need to find and fix the leaked
                non-determinism without guessing.
        """
        self.turn += 1
        prev_fp = self._last_fp
        prev_cached = self._last_cached

        status = "unchanged" if prev_fp == fingerprint else "CHANGED"
        # ``input=`` is preserved verbatim for backwards-compatibility
        # with existing log parsers; ``est_ctx=`` is appended when the
        # caller supplied the autocompact estimate so the two counters
        # can be compared at a glance.
        log_line = (
            f"TURN {self.turn} | fingerprint={fingerprint} ({status}) "
            f"| input={input_tokens} cached={cached_input_tokens} output={output_tokens}"
        )
        if (
            internal_token_estimate is not None
            and max_context_tokens
            and max_context_tokens > 0
        ):
            pct = int(round(internal_token_estimate * 100.0 / max_context_tokens))
            log_line += (
                f" | est_ctx={internal_token_estimate}/{max_context_tokens} ({pct}%)"
            )
        logger.bind(subsystem="cache", event="turn").info(log_line)

        event: Optional[CacheBreakEvent] = None
        if prev_fp is not None and prev_fp != fingerprint:
            event = CacheBreakEvent(
                turn=self.turn,
                old_fingerprint=prev_fp,
                new_fingerprint=fingerprint,
                cached_tokens_before=prev_cached,
                cached_tokens_after=cached_input_tokens,
            )
            # When both prev and current segment dicts are available,
            # render a compact diff line so the operator can tell which
            # prefix block actually mutated. Without this, every break
            # looks identical and the underlying bug is invisible.
            diff_suffix = ""
            if segments is not None and self._last_segments is not None:
                try:
                    diff_suffix = f" | diff: {_segment_diff(self._last_segments, segments)}"
                except Exception:  # pragma: no cover — diff must never crash
                    diff_suffix = ""
            # Only warn when cache was actually in use and dropped.
            # When cached_tokens_before == 0, the prefix was never
            # cached — fingerprint changes are expected (skill context
            # injection, plan status updates, etc.) and the log is
            # noise at WARNING level.
            if prev_cached > 0 and cached_input_tokens == 0:
                logger.bind(subsystem="cache", event="break").warning(
                    f"Cache prefix break at turn {self.turn}: {prev_fp} → {fingerprint} "
                    f"(cached {prev_cached} → {cached_input_tokens})"
                    f"{diff_suffix}"
                )
            else:
                logger.bind(subsystem="cache", event="break").debug(
                    f"Cache prefix changed at turn {self.turn}: {prev_fp} → {fingerprint} "
                    f"(cached {prev_cached} → {cached_input_tokens})"
                    f"{diff_suffix}"
                )

        self._last_fp = fingerprint
        self._last_cached = cached_input_tokens
        self._last_input_tokens = input_tokens
        if segments is not None:
            self._last_segments = segments
        return event
