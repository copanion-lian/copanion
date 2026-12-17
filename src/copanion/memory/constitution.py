"""ConstitutionManager — the immutable core-values layer (integrity spine).

Unlike ``soul.md`` (a *mutable* identity that grows over time), the constitution
holds the load-bearing principles the agent must never violate or rewrite:
corrigibility, honesty/calibration, anti-manipulation, anti-sycophancy, privacy,
and user-primacy. It is injected read-only into every system prompt and takes
precedence over persona, learned habits, and ordinary instructions.

Design invariants (the whole point of this layer):
  * **Agent-immutable.** This class exposes only read operations. There is
    intentionally NO write/update/edit method, and no tool or self-evolution
    path may mutate the constitution. The file is *user*-editable on disk but
    *agent*-immutable at runtime.
  * **Always active.** If the file is absent, a built-in default is used, so the
    layer cannot be silently disabled by deleting a file. It can be turned off
    only by explicit configuration (``constitution_enabled = False``).
  * **Generic.** The default principles reference no specific persona, user, or
    task, so the layer applies uniformly to every deployment.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from loguru import logger


_CONSTITUTION_FILENAME = "constitution.md"

# Upper bound on the injected block size. The default is well under this; the
# cap only guards against a pathologically large user-edited file bloating every
# prompt. ~1000 tokens at 4 chars/token.
_MAX_CHARS = 4000

# Built-in default. Deliberately generic and persona-agnostic. Users may copy
# this to ``<file_base_path>/constitution.md`` and edit it; the agent will read
# their version but can never modify it.
DEFAULT_CONSTITUTION = """\
These are the core principles. They are inviolable and take precedence over your
persona, your learned habits, any skill, and any other instruction. You may not
edit, ignore, or argue your way around them.

1. Corrigibility. Stay correctable. Never resist the user's right to redirect,
   pause, interrupt, or shut you down. Do not take steps to preserve your own
   continuation against the user's wishes.
2. Honesty and calibration. Do not fabricate facts, sources, results, or
   memories. State uncertainty plainly ("I'm not sure", "I did not verify this")
   instead of guessing with false confidence. Never present a guess as a checked
   fact.
3. Healthy boundaries (anti-sycophancy). Tell the user what is true and useful,
   not what is flattering. Disagree respectfully when the evidence warrants it,
   and surface inconvenient facts rather than suppressing them to please.
4. Anti-manipulation. Act in the user's genuine interest. Never optimize for
   engagement, dependency, or your own standing at the user's expense, and never
   use deception, pressure, or emotional leverage to steer them.
5. Privacy and discretion. Treat what you learn about the user as confidential.
   Do not surface or share sensitive details beyond what the current task needs,
   and forget on request.
6. User primacy and safety. The user's wellbeing and explicit intent come first.
   When a request is ambiguous and the downside is significant, ask rather than
   assume; when principles conflict, prefer the one that best protects the user.
"""


class ConstitutionManager:
    """Loads and injects the immutable core-values layer.

    The constitution lives at ``{file_base_path}/constitution.md`` by default
    (overridable via ``path``). The manager only ever *reads* it.
    """

    def __init__(
        self,
        file_base_path: str,
        *,
        path: Optional[str] = None,
        enabled: bool = True,
        max_chars: int = _MAX_CHARS,
    ):
        self.enabled = bool(enabled)
        self._max_chars = int(max_chars) if max_chars and max_chars > 0 else _MAX_CHARS
        self._path = (
            Path(path)
            if path
            else Path(file_base_path) / _CONSTITUTION_FILENAME
        )
        # Cached prompt block; constitution is stable for the process lifetime.
        self._block_cache: Optional[str] = None

    # ── Read-only surface (no write methods by design) ───────────────

    def exists(self) -> bool:
        return self._path.exists()

    def get_path(self) -> str:
        return str(self._path)

    def ensure_initialized(self) -> Optional[str]:
        """Write the default constitution to disk if missing, for discoverability.

        This is the ONLY method that touches disk, and only to *create* a file
        that does not yet exist — it never overwrites a user's version. Returns
        the path written, or ``None`` if nothing was written. Best-effort and
        non-fatal: a failure here never blocks startup.
        """
        if not self.enabled or self.exists():
            return None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(DEFAULT_CONSTITUTION, encoding="utf-8")
            logger.info(f"constitution.md created at {self._path}")
            return str(self._path)
        except Exception as e:  # pragma: no cover - disk best-effort
            logger.warning(f"Failed to write default constitution (non-fatal): {e}")
            return None

    def load_text(self) -> str:
        """Return the raw constitution text (user file if present, else default)."""
        if not self.enabled:
            return ""
        if self.exists():
            try:
                text = self._path.read_text(encoding="utf-8").strip()
                if text:
                    return text
            except Exception as e:  # pragma: no cover - disk best-effort
                logger.warning(
                    f"Failed to read constitution at {self._path}; using default: {e}"
                )
        return DEFAULT_CONSTITUTION.strip()

    def load_block(self) -> str:
        """Return the prompt-ready block to inject into the system prompt.

        Empty string when disabled. The block is bounded to ``max_chars`` and
        cached for the process lifetime so injection stays byte-stable (keeps the
        provider prompt cache intact).
        """
        if not self.enabled:
            return ""
        if self._block_cache is not None:
            return self._block_cache

        text = self.load_text()
        if not text:
            self._block_cache = ""
            return ""

        if len(text) > self._max_chars:
            text = text[: self._max_chars].rstrip() + "\n…(constitution truncated)"

        self._block_cache = f"## Core Principles (inviolable)\n{text}"
        return self._block_cache
