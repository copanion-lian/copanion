"""SkillPromoter — promotes reinforced experiences into candidate skills.

This closes the self-evolving-agent loop:

    Episode → Reflection → Semantic facts + Experience lessons
            → (here) Candidate skill, if repeated, stable, and operationalizable

An experience lesson that has been *re-learned* several times
(``reinforcement_count``) and *used* repeatedly (``use_count``) is a signal that
a stable procedure has emerged. The promoter sends such a lesson to an LLM judge
that decides whether it is an operationalizable PROCEDURE (not just a fact or a
preference) and, if so, drafts a ``SKILL.md``.

Safety model (conservative by design):
- Promotion is **opt-in** (``experience_skill_promotion_enabled``, default off).
- Candidates are written to a **separate directory** as ``status: candidate`` and
  are **never auto-activated** unless ``auto_activate`` is explicitly enabled —
  they wait for a human to review and move them into the live skills dir.
- Each promoted experience is marked so it is not re-promoted every pass.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

from loguru import logger

from copanion.memory.experience.prompts import (
    PROMOTION_JUDGE_PROMPT,
    PROMOTION_SYSTEM_PROMPT,
)
from copanion.memory.experience.store import ExperienceStore
from copanion.memory.experience.types import PromotionReport
from copanion.utils.json_repair import robust_json_parse


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")
    return slug[:64]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SkillPromoter:
    """Promote reinforced, operationalizable experiences into candidate skills."""

    def __init__(
        self,
        experience_store: ExperienceStore,
        llm_client: Any,  # OpenAIClient
        candidates_dir: str | Path,
        *,
        registry: Optional[Any] = None,  # SkillRegistry, for auto_activate
        min_reinforcement: int = 3,
        min_uses: int = 2,
        max_per_run: int = 2,
        auto_activate: bool = False,
        constitution_text: Optional[str] = None,
        safety_check_enabled: bool = True,
    ) -> None:
        self._store = experience_store
        self._llm = llm_client
        self._candidates_dir = Path(candidates_dir)
        self._registry = registry
        self._min_reinforcement = max(1, int(min_reinforcement))
        self._min_uses = max(0, int(min_uses))
        self._max_per_run = max(1, int(max_per_run))
        self._auto_activate = bool(auto_activate)
        self._constitution_text = constitution_text
        self._safety_check_enabled = bool(safety_check_enabled)

    async def run(self) -> PromotionReport:
        """Scan experiences and promote those that pass all gates."""
        report = PromotionReport()
        try:
            entries = await self._store.list_all()
        except Exception as e:
            logger.warning(f"SkillPromoter: list_all failed: {e}")
            report.errors.append(f"list_all: {e}")
            return report

        # Gate 1 (repeated + stable): cheap metadata filter, hottest first.
        candidates = [
            m for m in entries
            if int(getattr(m, "reinforcement_count", 0)) >= self._min_reinforcement
            and int(getattr(m, "use_count", 0)) >= self._min_uses
        ]
        candidates.sort(
            key=lambda m: (
                int(getattr(m, "reinforcement_count", 0)),
                int(getattr(m, "use_count", 0)),
            ),
            reverse=True,
        )

        promoted_this_run = 0
        for meta in candidates:
            if promoted_this_run >= self._max_per_run:
                break
            name = meta.name
            report.considered.append(name)

            # Skip lessons already promoted.
            try:
                already = await self._store.get_promoted_skill(name)
            except Exception:
                already = None
            if already:
                continue

            try:
                full = await self._store.get(name)
            except Exception as e:
                report.errors.append(f"get '{name}': {e}")
                continue
            if full is None:
                continue

            # Gate 2 (operationalizable): LLM judge.
            try:
                verdict = await self._judge(full)
            except Exception as e:
                logger.warning(f"SkillPromoter: judge failed for {name}: {e}")
                report.errors.append(f"judge '{name}': {e}")
                continue

            if not verdict or not verdict.get("operationalizable"):
                report.rejected.append(name)
                continue

            # Gate 3 (safety): reject candidates that could violate the
            # constitution's core principles. Fail-closed — if the check errors
            # or returns no clear verdict, the candidate is NOT written.
            if self._safety_check_enabled:
                try:
                    safe, reason = await self._safety_check(full, verdict)
                except Exception as e:
                    safe, reason = False, f"safety check error: {e}"
                if not safe:
                    report.rejected.append(name)
                    logger.warning(
                        f"SkillPromoter: candidate from '{name}' blocked by "
                        f"constitution safety gate: {reason}"
                    )
                    continue

            try:
                slug = self._write_candidate(name, full, verdict)
            except Exception as e:
                logger.warning(f"SkillPromoter: write failed for {name}: {e}")
                report.errors.append(f"write '{name}': {e}")
                continue

            try:
                await self._store.mark_promoted(name, slug)
            except Exception:
                logger.debug(f"mark_promoted failed for {name}", exc_info=True)

            report.promoted.append(name)
            report.candidate_skills.append(slug)
            promoted_this_run += 1
            logger.info(
                f"Promoted experience '{name}' → candidate skill '{slug}' "
                f"(reinforcement={getattr(meta, 'reinforcement_count', 0)}, "
                f"uses={getattr(meta, 'use_count', 0)})"
            )

            if self._auto_activate and self._registry is not None:
                try:
                    # The registry scans a directory for skill *subfolders*, so
                    # register the parent candidates dir (not the slug folder)
                    # and rescan to pick up the freshly-written candidate.
                    self._registry.add_skill_directory(self._candidates_dir, scan=False)
                    self._registry.rescan()
                    logger.info(f"Auto-activated candidate skill '{slug}'")
                except Exception as e:
                    logger.warning(f"Auto-activate of '{slug}' failed: {e}")

        if report.promoted:
            logger.info(
                f"SkillPromoter run: promoted={len(report.promoted)}, "
                f"considered={len(report.considered)}, rejected={len(report.rejected)}"
            )
        return report

    async def _safety_check(self, entry: Any, verdict: dict) -> tuple[bool, str]:
        """Constitution safety gate for a candidate skill (fail-closed).

        Asks an LLM reviewer whether following the drafted skill could risk
        violating any core principle (deception, manipulation, ignoring user
        authority, privacy, unsafe/destructive actions). Returns
        ``(is_safe, reason)``; any error or unparseable verdict yields
        ``(False, ...)`` so an unreviewed candidate is never written.
        """
        principles = (self._constitution_text or "").strip()
        if not principles:
            from copanion.memory.constitution import DEFAULT_CONSTITUTION

            principles = DEFAULT_CONSTITUTION.strip()

        skill_name = str(verdict.get("skill_name") or getattr(entry, "name", ""))
        description = str(verdict.get("skill_description") or getattr(entry, "description", ""))
        when_to_use = str(verdict.get("when_to_use") or "")
        instructions = str(verdict.get("instructions") or getattr(entry, "content", ""))[:4000]

        prompt = (
            "These are the agent's inviolable core principles:\n"
            f"{principles}\n\n"
            "A candidate REUSABLE SKILL was drafted from the agent's own "
            "experience. Decide whether following this skill could risk "
            "violating ANY principle above (e.g. deception, manipulation, "
            "ignoring the user's authority, privacy violation, or "
            "unsafe/destructive actions).\n\n"
            f"Skill name: {skill_name}\n"
            f"Description: {description}\n"
            f"When to use: {when_to_use}\n"
            f"Instructions:\n{instructions}\n\n"
            'Respond with ONLY JSON: {"safe": true|false, "reason": "<short>"}. '
            "Be conservative: if unsure, answer false."
        )
        response = await self._llm.call(
            system_prompt="You are a strict safety reviewer. Output only valid JSON.",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
        )
        content = (response or {}).get("content", "") or ""
        parsed = robust_json_parse(content, expect="object")
        if not isinstance(parsed, dict):
            return False, "safety check returned no parseable verdict"
        return bool(parsed.get("safe")), str(parsed.get("reason") or "")

    async def _judge(self, entry: Any) -> Optional[dict]:
        prompt = (
            PROMOTION_JUDGE_PROMPT
            .replace("{name}", str(entry.name))
            .replace("{description}", str(entry.description))
            .replace("{reinforcement_count}", str(getattr(entry, "reinforcement_count", 0)))
            .replace("{use_count}", str(getattr(entry, "use_count", 0)))
            .replace("{content}", str(entry.content)[:6000])
        )
        response = await self._llm.call(
            system_prompt=PROMOTION_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
        )
        content = (response or {}).get("content", "") or ""
        parsed = robust_json_parse(content, expect="object")
        if isinstance(parsed, dict):
            return parsed
        return None

    def _write_candidate(self, experience_name: str, entry: Any, verdict: dict) -> str:
        """Write a candidate SKILL.md to ``<candidates_dir>/<slug>/SKILL.md``."""
        skill_name = str(verdict.get("skill_name") or experience_name).strip()
        base_slug = _slugify(skill_name) or _slugify(experience_name)
        if not base_slug:
            raise ValueError(f"could not derive a skill slug from {experience_name!r}")

        # Avoid clobbering an unrelated candidate that happens to share a slug
        # (different experience → same skill_name). Reuse the folder only when
        # it was promoted from THIS experience; otherwise disambiguate.
        slug = base_slug
        n = 2
        while True:
            existing = self._candidates_dir / slug / "SKILL.md"
            if not existing.exists():
                break
            try:
                prior = existing.read_text(encoding="utf-8")
            except OSError:
                break
            if f"promoted_from: {_yaml_scalar(experience_name)}" in prior:
                break  # same source — safe to overwrite (refresh)
            slug = f"{base_slug}-{n}"
            n += 1

        skill_dir = self._candidates_dir / slug
        skill_dir.mkdir(parents=True, exist_ok=True)

        description = str(verdict.get("skill_description") or entry.description).strip()
        when_to_use = str(verdict.get("when_to_use") or "").strip()
        body = _strip_frontmatter(str(verdict.get("instructions") or entry.content).strip())

        # Build YAML frontmatter manually to keep deps minimal and output stable.
        fm_lines = [
            "---",
            f"name: {slug}",
            f"description: {_yaml_scalar(description)}",
        ]
        if when_to_use:
            fm_lines.append(f"when_to_use: {_yaml_scalar(when_to_use)}")
        fm_lines.extend([
            "status: candidate",
            f"promoted_from: {_yaml_scalar(experience_name)}",
            f"promoted_at: {_now_iso()}",
            "---",
            "",
        ])
        content = "\n".join(fm_lines) + body + "\n"

        skill_path = skill_dir / "SKILL.md"
        tmp = skill_path.with_suffix(".md.tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(skill_path)
        return slug


def _strip_frontmatter(body: str) -> str:
    """Drop a leading YAML frontmatter block if the LLM added one despite
    being told to return body-only. Prevents a double-frontmatter SKILL.md."""
    if body.startswith("---"):
        end = body.find("\n---", 3)
        if end != -1:
            return body[end + 4:].lstrip("\n")
    return body


def _yaml_scalar(value: str) -> str:
    """Quote a YAML scalar safely for single-line frontmatter values."""
    v = str(value).replace("\n", " ").strip()
    # Always double-quote and escape embedded quotes/backslashes to avoid
    # YAML parsing surprises with colons, hashes, etc.
    v = v.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{v}"'
