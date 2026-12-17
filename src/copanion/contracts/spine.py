"""Spine · cross-cutting seam contracts (observability + security).

The *spine* is the set of cross-cutting concerns that thread through all three
layers (A · Platform, B · Harness, C · Substrate) — owned by no single layer but
consumed by all of them: components emit events, get metered, and are fenced by
a write guard. Its pillars are **observability**, **composition root**, **event
contract**, and **security** (see ``docs/architecture.md``).

This module pins the **observability** and **security** pillars as Protocols:

- **Observability** — :class:`UsageObserver`: the sink that receives one LLM
  call's token/cost usage. Conformed by ``utils.token_tracker.TokenTracker``.
- **Security** — :class:`WriteGuard`: the policy that decides whether a shell
  command's write targets are permitted. Conformed by
  ``core.write_permission.DefaultWriteGuard`` (a thin adapter over the existing
  module functions).

The remaining pillars live elsewhere by design:

- **Event contract** is pinned in :mod:`copanion.contracts.events`
  (``Event`` / ``EventObserver``).
- **Composition root** (``bootstrap.py``) is the single wiring point — a
  concrete utility, not a swappable provider seam — so it is not behind a
  Protocol.

Like every other contract here, these are **additive** — they encode the
*current* public surfaces, so the concrete implementations satisfy them with no
behavior change.
"""

from __future__ import annotations

from typing import Any, List, Protocol, Tuple, runtime_checkable


@runtime_checkable
class UsageObserver(Protocol):
    """Receives one LLM call's token/cost usage. A read-only sink.

    Matches ``TokenTracker.record``. The model gateway reports usage back via
    the ``on_usage`` callback that drives this sink; the sink aggregates and
    persists it (daily buckets, cost estimation) and never alters the call.
    Swapping the observability backend (e.g. a metrics exporter) means
    implementing this surface.

    The signature mirrors the concrete implementation exactly so adopting the
    protocol requires no edits: ``prompt_tokens`` / ``completion_tokens`` are
    positional, every refinement (cache, reasoning, image, model) is a keyword.
    """

    def record(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        *,
        cached_input_tokens: int = ...,
        cache_creation_tokens: int = ...,
        reasoning_tokens: int = ...,
        image_input_tokens: int = ...,
        model: str = ...,
    ) -> None: ...


@runtime_checkable
class WriteGuard(Protocol):
    """Decides whether a shell command's write targets are permitted.

    Matches ``core.write_permission.evaluate_command`` (wrapped by
    :class:`~copanion.core.write_permission.DefaultWriteGuard`). Returns
    ``(allowed, denied_targets)`` so the caller can build a helpful error
    message naming the resolved paths that aren't writable. Replacing the
    security model (e.g. an allowlist service, an audit-only mode) means
    implementing this surface.
    """

    def evaluate_command(
        self, policy: Any, command: str
    ) -> Tuple[bool, List[str]]: ...
