"""SoulManager — manages the companion's identity file (soul.md)."""

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from loguru import logger


# Maximum characters for the compact summary injected into every system prompt.
# ~350 tokens at 4 chars/token.
_COMPACT_MAX_CHARS = 1400

_SOUL_FILENAME = "soul.md"

# Ordered list of writable sections (persona_identity is only writable via switch_persona)
_WRITABLE_SECTIONS = ["our_relationship", "who_user_is", "things_ive_noticed"]
_ALL_SECTIONS = ["persona_identity"] + _WRITABLE_SECTIONS

# Interaction-style dial (user-editable in soul.md). The prompt's
# anti-sycophancy guidance adapts its TONE to this, while the honesty floor
# (never deceive / never fabricate agreement) holds at every level.
DIRECTNESS_LEVELS = ("blunt", "balanced", "gentle")
_DEFAULT_DIRECTNESS = "balanced"

# Marker identifying the auto-generated minimal (non-companion) soul. Full
# companion mode (persona injection, relationship memory, bond) stays INACTIVE
# while this marker is present; ``init_companion`` overwrites it with a real
# persona. Any hand-authored soul WITHOUT this marker counts as a real
# companion (preserves prior "soul.md exists == companion" behavior).
_MINIMAL_MODE_MARKER = "Companion-Mode: minimal"

_MINIMAL_SOUL = """# Copanion — Soul
_Companion-Mode: minimal_

<!--
This is the MINIMAL default soul. Full companion mode (a persistent persona,
relationship memory, and a growing bond) is INACTIVE until you run
init_companion. The agent still keeps a light, personalized understanding of you
in the sections below — editable by hand — and the Directness dial tunes its tone.
-->

## Persona Identity
Name: Copanion
Personality: helpful, clear, honest, direct
Communication style: Be concise and direct; briefly explain your reasoning.

## Interaction Style
Directness: balanced
<!-- blunt | balanced | gentle — tunes tone only; the honesty floor always holds. -->

## Who You Are
Life snapshot:
What matters most:
Right now:

## Things I've Noticed
"""


def _section_header(section: str) -> str:
    return {
        "persona_identity": "## Persona Identity",
        "our_relationship": "## Our Relationship",
        "who_user_is": "## Who",  # prefix match
        "things_ive_noticed": "## Things I've Noticed",
    }[section]


class SoulManager:
    """Manages soul.md — the companion's live identity and relationship state.

    soul.md lives at ``{file_base_path}/soul.md``.  Its presence activates
    companion mode; deleting it disables it.

    The file has four sections:
      - Persona Identity  (replaced wholesale on persona switch)
      - Our Relationship  (grows over time)
      - Who [User] Is     (grows as user shares info)
      - Things I've Noticed (agent's observations)

    The compact summary (~350 tokens) is pre-loaded into every system prompt
    so the agent always knows its name, personality, and who the user is,
    without loading all of soul.md.
    """

    def __init__(self, file_base_path: str):
        self._base_path = file_base_path
        self._soul_path = Path(file_base_path) / _SOUL_FILENAME
        # Cache the compact summary between turns (invalidated on any write)
        self._compact_cache: Optional[str] = None

    # ── Existence check ──────────────────────────────────────────────

    def exists(self) -> bool:
        return self._soul_path.exists()

    def get_path(self) -> str:
        return str(self._soul_path)

    # ── Initialization ───────────────────────────────────────────────

    async def initialize(
        self,
        persona_template: str,
        companion_name: str,
        user_name: str,
    ) -> None:
        """Create soul.md from a persona template.

        Args:
            persona_template: Raw content of the chosen persona template file.
            companion_name: Name to give the companion.
            user_name: User's name (from preferences or provided during init).
        """
        identity_block = _extract_identity_block(persona_template, companion_name)
        today = datetime.now().strftime("%Y-%m-%d")
        archetype = _extract_field(persona_template, "Archetype") or "general-assistant"
        # Preserve the user's interaction-style dial across the minimal→full switch.
        preserved_directness = self.get_directness() if self.exists() else _DEFAULT_DIRECTNESS

        soul = f"""# {companion_name} — Soul
_Companion since: {today} | Persona: {archetype} | Bond: acquaintance_

## Persona Identity
{identity_block}

## Interaction Style
Directness: {preserved_directness}

## Our Relationship
Bond depth: acquaintance
Dynamic: We've just met. Looking forward to getting to know each other.
Key moments:

## Who {user_name} Is
Name: {user_name}
Life snapshot:
What matters most:
Their world:
Right now:

## Things I've Noticed
"""
        self._soul_path.parent.mkdir(parents=True, exist_ok=True)
        self._soul_path.write_text(soul, encoding="utf-8")
        self._compact_cache = None
        logger.info(f"soul.md created at {self._soul_path} (persona={archetype}, name={companion_name})")

    # ── Read operations ──────────────────────────────────────────────

    async def get_full_soul(self) -> str:
        """Return the full soul.md content."""
        if not self.exists():
            return ""
        return self._soul_path.read_text(encoding="utf-8")

    async def load_compact_summary(self) -> str:
        """Return a compact summary for system prompt injection (≤ 350 tokens).

        Format:
            ## Companion Identity
            You are [Name]. [Personality sentence]. [Style sentence].
            Your values: [...]. [Backstory sentence if present].

            Your bond with [User]: [depth]. [Dynamic].

            About [User]: [Life snapshot]. Key facts: [what matters most]. [Right now].
        """
        if self._compact_cache is not None:
            return self._compact_cache

        if not self.exists():
            return ""

        raw = self._soul_path.read_text(encoding="utf-8")
        lines = raw.splitlines()

        name = _parse_header_name(lines)
        archetype = _extract_inline_field(raw, "Archetype") or "general-assistant"

        # Persona identity fields
        persona_name = _extract_inline_field(raw, "Name") or name
        personality = _extract_inline_field(raw, "Personality") or ""
        style = _extract_inline_field(raw, "How I speak") or _extract_inline_field(raw, "Communication style") or ""
        values = _extract_inline_field(raw, "Values") or ""
        backstory = _extract_inline_field(raw, "Backstory") or ""

        # Relationship fields
        bond = _extract_inline_field(raw, "Bond depth") or "acquaintance"
        dynamic = _extract_inline_field(raw, "Dynamic") or ""

        # User section
        user_name = _extract_who_section_name(raw)
        life_snapshot = _extract_inline_field(raw, "Life snapshot") or ""
        what_matters = _extract_inline_field(raw, "What matters most") or ""
        right_now = _extract_inline_field(raw, "Right now") or ""

        # Build compact text
        parts = [f"## Companion Identity\n"]
        parts.append(f"You are {persona_name}.")
        if personality:
            parts.append(f" Your personality: {personality}.")
        if style:
            parts.append(f" {style}")
        if values:
            parts.append(f"\nYour values: {values}.")
        if backstory:
            parts.append(f" {backstory}")

        parts.append(f"\n\nYour bond with {user_name or 'the user'}: {bond}.")
        if dynamic:
            parts.append(f" {dynamic}")

        if user_name or life_snapshot or what_matters or right_now:
            parts.append(f"\n\nAbout {user_name or 'the user'}:")
            if life_snapshot:
                parts.append(f" {life_snapshot}")
            if what_matters:
                parts.append(f" They care most about: {what_matters}.")
            if right_now:
                parts.append(f" Right now: {right_now}")

        summary = "".join(parts).strip()

        # Hard truncate if over budget
        if len(summary) > _COMPACT_MAX_CHARS:
            summary = summary[:_COMPACT_MAX_CHARS].rsplit(" ", 1)[0] + " …"

        self._compact_cache = summary
        return summary

    def ensure_initialized(self) -> Optional[str]:
        """Create a minimal default soul.md if none exists (best-effort).

        Mirrors the constitution's bootstrap behavior so the interaction-style
        dial is always available. The minimal default does NOT enable companion
        mode — see :meth:`is_companion_initialized`. Returns the path written, or
        ``None`` if a soul already exists or the write failed.
        """
        if self.exists():
            return None
        try:
            self._soul_path.parent.mkdir(parents=True, exist_ok=True)
            self._soul_path.write_text(_MINIMAL_SOUL, encoding="utf-8")
            self._compact_cache = None
            logger.info(f"Minimal soul.md created at {self._soul_path}")
            return str(self._soul_path)
        except Exception as e:  # pragma: no cover - disk best-effort
            logger.warning(f"Failed to write minimal soul.md (non-fatal): {e}")
            return None

    def is_companion_initialized(self) -> bool:
        """Whether soul.md represents a real, user-initialized companion.

        The auto-generated minimal default returns ``False``, so the heavy
        companion behaviors — persona injection, relationship-memory retrieval,
        and companion reflection — stay off for plain task use. ``init_companion``
        overwrites the minimal default with a real persona, flipping this to
        ``True``. A hand-authored soul without the minimal marker also counts as
        initialized, preserving prior behavior.
        """
        if not self.exists():
            return False
        try:
            raw = self._soul_path.read_text(encoding="utf-8")
        except Exception:
            return False
        return _MINIMAL_MODE_MARKER not in raw

    def get_directness(self) -> str:
        """Return the interaction-style dial: ``blunt`` | ``balanced`` | ``gentle``.

        Read from the ``Directness`` field of soul.md (works for both the
        minimal default and a full companion soul). Defaults to ``balanced``
        when absent or unrecognized.
        """
        if not self.exists():
            return _DEFAULT_DIRECTNESS
        try:
            raw = self._soul_path.read_text(encoding="utf-8")
        except Exception:
            return _DEFAULT_DIRECTNESS
        value = (_extract_inline_field(raw, "Directness") or "").strip().lower()
        return value if value in DIRECTNESS_LEVELS else _DEFAULT_DIRECTNESS

    def is_user_understanding_active(self) -> bool:
        """Whether the agent should build/inject a personalized understanding of the user.

        True in companion mode, and — independently of any persona — in plain
        assistant mode when ``user_understanding_enabled`` is set (default). This
        is the gate for the *learning about the user* half (relationship memory
        + the editable ``Who You Are`` / ``Things I've Noticed`` sections),
        separate from the *persona* half which stays companion-only.
        """
        if self.is_companion_initialized():
            return True
        try:
            from copanion.utils.config import get_settings

            return bool(getattr(get_settings(), "user_understanding_enabled", True))
        except Exception:
            return True

    def load_user_understanding_summary(self) -> str:
        """Return a persona-free summary of what the agent knows about the user.

        Reads the editable ``Who You Are`` / ``Things I've Noticed`` sections of
        soul.md (no persona block), for injection in plain assistant mode.
        Returns ``""`` when nothing is known yet.
        """
        if not self.exists():
            return ""
        try:
            raw = self._soul_path.read_text(encoding="utf-8")
        except Exception:
            return ""
        life = _extract_inline_field(raw, "Life snapshot")
        matters = _extract_inline_field(raw, "What matters most")
        right_now = _extract_inline_field(raw, "Right now")
        noticed = _extract_section_body(raw, r"## Things I've Noticed\n")
        bits: List[str] = []
        if life:
            bits.append(life if life.endswith(".") else life + ".")
        if matters:
            bits.append(f"They care most about: {matters}.")
        if right_now:
            bits.append(f"Right now: {right_now}")
        if not bits and not noticed:
            return ""
        m = re.search(r"## Who (.+?) Is", raw)
        who = m.group(1).strip() if m else "you"
        if who.lower() in ("you", "the user"):
            who = "you"
        parts = [f"## What I Know About {who}"]
        if bits:
            parts.append(" ".join(bits))
        if noticed:
            parts.append(f"Things I've noticed: {noticed}")
        summary = "\n".join(parts).strip()
        if len(summary) > _COMPACT_MAX_CHARS:
            summary = summary[:_COMPACT_MAX_CHARS].rsplit(" ", 1)[0] + " …"
        return summary

    def get_companion_name(self) -> str:
        """Return the agent's own name from soul.md (header, else persona Name field)."""
        if not self.exists():
            return ""
        try:
            raw = self._soul_path.read_text(encoding="utf-8")
        except Exception:
            return ""
        name = _parse_header_name(raw.splitlines())
        if name and name != "Companion":
            return name
        return _extract_inline_field(raw, "Name") or ""

    async def set_companion_name(self, name: str) -> str:
        """Set the agent's own name — the single home for it (soul.md).

        Updates the persona ``Name`` field and the ``# <name> — Soul`` header,
        leaving everything else (including the user's own Name in the Who
        section) untouched. Works in any mode; creates a minimal soul first if
        none exists. This is the correct path for "your name is X" — the agent's
        name must NOT be stored as a user preference.
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("name cannot be empty")
        if not self.exists():
            self.ensure_initialized()
        raw = self._soul_path.read_text(encoding="utf-8")
        # Replace ONLY the first ``Name:`` line (persona identity), not the
        # user's Name in the ``## Who ... Is`` section which appears later.
        new_raw = re.sub(
            r"^Name:[ \t]*.*$", f"Name: {name}", raw, count=1, flags=re.MULTILINE
        )
        # Update the header line ``# <old> — Soul``.
        new_raw = re.sub(
            r"^#\s+.+?\s+[—–-]\s+Soul\b",
            f"# {name} — Soul",
            new_raw,
            count=1,
            flags=re.MULTILINE,
        )
        self._soul_path.write_text(new_raw, encoding="utf-8")
        self._compact_cache = None
        logger.info(f"Companion name set to {name}")
        return name

    def list_catalog_personas(self) -> List[Dict]:
        """Return available persona templates from the companions/ directory."""
        companions_dir = _find_companions_dir()
        if not companions_dir:
            return []

        result = []
        for p in sorted(companions_dir.glob("*.md")):
            raw = p.read_text(encoding="utf-8")
            name = _extract_inline_field(raw, "Name") or p.stem.capitalize()
            archetype = _extract_inline_field(raw, "Archetype") or p.stem
            personality = _extract_inline_field(raw, "Personality") or ""
            result.append({
                "slug": p.stem,
                "name": name,
                "archetype": archetype,
                "personality": personality,
                "path": str(p),
            })
        return result

    # ── Write operations ─────────────────────────────────────────────

    async def update_section(self, section: str, content: str, reason: str = "") -> None:
        """Rewrite a named section of soul.md.

        Only sections in _WRITABLE_SECTIONS may be updated this way.
        To change the persona identity, use switch_persona().
        """
        if section not in _WRITABLE_SECTIONS:
            raise ValueError(
                f"Section '{section}' is not writable via update_section. "
                f"Use switch_persona() to change the persona identity."
            )
        await self._replace_section(section, content)
        if reason:
            logger.info(f"soul.md [{section}] updated: {reason}")

    async def switch_persona(
        self,
        persona_template: str,
        companion_name: Optional[str] = None,
    ) -> None:
        """Replace only the Persona Identity section.

        All relationship sections (Our Relationship, Who X Is, Things I've Noticed)
        are preserved unchanged.
        """
        if not self.exists():
            raise RuntimeError("soul.md does not exist. Call initialize() first.")

        raw = self._soul_path.read_text(encoding="utf-8")
        current_name = _parse_header_name(raw.splitlines())
        new_name = companion_name or current_name

        identity_block = _extract_identity_block(persona_template, new_name)
        new_archetype = _extract_inline_field(persona_template, "Archetype") or "general-assistant"

        # Update header line (first line)
        today = datetime.now().strftime("%Y-%m-%d")
        bond = _extract_inline_field(raw, "Bond depth") or "acquaintance"
        new_header = f"# {new_name} — Soul\n_Companion since: {_extract_since(raw)} | Persona: {new_archetype} | Bond: {bond}_"

        # Replace persona identity section
        new_raw = _replace_section_in_text(raw, "persona_identity", identity_block)
        # Replace header
        old_header_match = re.match(r"^#.+\n_.+_", new_raw)
        if old_header_match:
            new_raw = new_header + new_raw[old_header_match.end():]

        self._soul_path.write_text(new_raw, encoding="utf-8")
        self._compact_cache = None
        logger.info(f"soul.md persona switched to {new_archetype}, name={new_name}")

    # ── Internal helpers ─────────────────────────────────────────────

    async def _replace_section(self, section: str, content: str) -> None:
        if not self.exists():
            return
        raw = self._soul_path.read_text(encoding="utf-8")
        new_raw = _replace_section_in_text(raw, section, content)
        self._soul_path.write_text(new_raw, encoding="utf-8")
        self._compact_cache = None


# ── Module-level helpers ─────────────────────────────────────────────────

def _find_companions_dir() -> Optional[Path]:
    """Locate the companions/ directory relative to the package."""
    # Walk up from this file's location to find the repo root
    here = Path(__file__).resolve()
    for parent in [here.parent, here.parent.parent, here.parent.parent.parent,
                   here.parent.parent.parent.parent]:
        candidate = parent / "companions"
        if candidate.is_dir():
            return candidate
    return None


def load_persona_template(slug: str) -> Optional[str]:
    """Load a persona template by slug (filename without .md)."""
    companions_dir = _find_companions_dir()
    if not companions_dir:
        return None
    path = companions_dir / f"{slug}.md"
    if path.exists():
        return path.read_text(encoding="utf-8")
    return None


def _extract_identity_block(template: str, companion_name: str) -> str:
    """Extract the ## Identity block from a template and inject companion_name."""
    lines = template.splitlines()
    in_identity = False
    block_lines = []
    for line in lines:
        if line.strip().startswith("## Identity"):
            in_identity = True
            continue
        if in_identity:
            if line.strip().startswith("##"):
                break
            block_lines.append(line)

    block = "\n".join(block_lines).strip()
    # Replace the Name field with the chosen name
    block = re.sub(r"^Name:.*$", f"Name: {companion_name}", block, flags=re.MULTILINE)
    return block


def _extract_field(text: str, field: str) -> str:
    """Extract a single-line field value from template text."""
    m = re.search(rf"^{re.escape(field)}:[ \t]*(.+)$", text, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _extract_inline_field(text: str, field: str) -> str:
    """Extract an inline field like 'Key: value' from soul.md content."""
    m = re.search(rf"^{re.escape(field)}:[ \t]*(.+)$", text, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _extract_section_body(raw: str, heading_regex: str) -> str:
    """Return the text body of a ``## Heading`` section, comments stripped."""
    m = re.search(heading_regex, raw)
    if not m:
        return ""
    start = m.end()
    nxt = re.search(r"\n## ", raw[start:])
    end = start + nxt.start() if nxt else len(raw)
    body = raw[start:end]
    body = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    return body.strip()


def _parse_header_name(lines: List[str]) -> str:
    """Extract companion name from '# Name — Soul' header."""
    for line in lines:
        m = re.match(r"^#\s+(.+?)\s+[—–-]", line)
        if m:
            return m.group(1).strip()
    return "Companion"


def _extract_who_section_name(text: str) -> str:
    """Extract user name from '## Who [Name] Is' header."""
    m = re.search(r"^## Who (.+?) Is", text, re.MULTILINE)
    if m:
        return m.group(1).strip()
    # Fall back to the Name field inside that section
    return _extract_inline_field(text, "Name")


def _extract_since(text: str) -> str:
    """Extract 'Companion since' date from the soul.md header line."""
    m = re.search(r"Companion since:\s*([\d-]+)", text)
    return m.group(1) if m else datetime.now().strftime("%Y-%m-%d")


def _replace_section_in_text(raw: str, section: str, new_content: str) -> str:
    """Replace the content of a named section in soul.md text.

    Sections are delimited by ## headings.  The function replaces everything
    between the section heading and the next ## heading (or end of file).
    """
    # Build a regex that matches the section heading
    if section == "who_user_is":
        # "## Who [Name] Is" — use prefix match
        heading_pattern = r"(## Who [^\n]+\n)"
    else:
        heading_map = {
            "persona_identity": r"(## Persona Identity\n)",
            "our_relationship": r"(## Our Relationship\n)",
            "things_ive_noticed": r"(## Things I've Noticed\n)",
        }
        heading_pattern = heading_map.get(section)
        if not heading_pattern:
            return raw

    # Find section start
    m = re.search(heading_pattern, raw)
    if not m:
        return raw

    section_start = m.end()
    # Find next ## heading after section start
    next_heading = re.search(r"\n## ", raw[section_start:])
    if next_heading:
        section_end = section_start + next_heading.start() + 1  # keep the \n
    else:
        section_end = len(raw)

    new_content_stripped = new_content.strip()
    return raw[:section_start] + new_content_stripped + "\n\n" + raw[section_end:]
