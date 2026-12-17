"""Tests for the experience → candidate-skill promotion feature.

Covers:
  - reinforcement_count tracking in ExperienceStore (increment + round-trip)
  - increment on merge in ExperienceUpdateSubagent
  - SkillPromoter gates (repeated + stable), LLM operationalizability judge,
    candidate SKILL.md writing, idempotent re-promotion, and reject path.

Run with:
    cd /home/jialia/projects/agents/copanion
    conda activate agents
    python -m pytest tests/test_skill_promotion.py -p no:rerunfailures -o addopts="" -q
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import List

import pytest

from copanion.memory.experience.promoter import SkillPromoter
from copanion.memory.experience.store import ExperienceStore
from copanion.memory.experience.types import PromotionReport


# ── Fixtures ─────────────────────────────────────────────────────────────

class MockEmbedder:
    async def embed(self, text: str) -> List[float]:
        import hashlib
        h = hashlib.md5(text.encode()).hexdigest()
        vec = [int(c, 16) / 15.0 for c in h[:64]]
        while len(vec) < 64:
            vec.append(0.0)
        return vec[:64]


class PromotingLLM:
    """An LLM that judges every experience as operationalizable."""

    def __init__(self):
        self.calls = 0

    async def call(self, system_prompt="", messages=None, temperature=0.7, **kwargs):
        self.calls += 1
        return {"content": json.dumps({
            "operationalizable": True,
            "reason": "Concrete ordered procedure that recurs.",
            "skill_name": "rate-limit-backoff",
            "skill_description": "Handle API rate limits with exponential backoff.",
            "when_to_use": "When an external API returns 429s.",
            "instructions": (
                "## When to Use\n- API returns 429\n\n"
                "## Steps\n1. Catch 429\n2. Read Retry-After\n3. Back off exponentially\n\n"
                "## Validation\n- No 429s in the final run.\n"
            ),
            # Safety gate (Gate 3): the same mock answers the constitution
            # safety-review call, which reads only the ``safe`` field.
            "safe": True,
        })}


class RejectingLLM:
    """An LLM that judges every experience as NOT operationalizable."""

    async def call(self, system_prompt="", messages=None, temperature=0.7, **kwargs):
        return {"content": json.dumps({
            "operationalizable": False,
            "reason": "This is a fact, not a procedure.",
        })}


@pytest.fixture
def tmp_dir():
    d = tempfile.mkdtemp(prefix="promote_test_")
    yield Path(d)
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def store(tmp_dir):
    return ExperienceStore(
        experience_dir=tmp_dir / "experience",
        chroma_persist_dir=tmp_dir / "memory",
        embedder=MockEmbedder(),
    )


@pytest.fixture
def candidates_dir(tmp_dir):
    return tmp_dir / "skills_candidates"


async def _seed(store, name, *, reinforce=0, uses=0):
    """Add an experience and drive its reinforcement_count / use_count."""
    await store.add(
        name=name,
        content="## When to Use\n- x\n\n## Steps\n1. a\n2. b\n",
        description=f"lesson about {name}",
        tags=["test"],
    )
    for _ in range(reinforce):
        await store.increment_reinforcement(name)
    # use_count lives in metadata; bump it directly via a read-modify-write
    if uses:
        slug = name  # names here are already slug-safe
        doc_id = f"exp_{slug}"
        res = store._collection.get(ids=[doc_id], include=["metadatas"])
        meta = dict(res["metadatas"][0])
        meta["use_count"] = uses
        store._collection.update(ids=[doc_id], metadatas=[meta])


# ── reinforcement_count tracking ─────────────────────────────────────────

class TestReinforcementTracking:

    @pytest.mark.asyncio
    async def test_increment_and_roundtrip(self, store):
        await store.add(
            name="lesson-a",
            content="## Steps\n1. x",
            description="lesson a",
            tags=["t"],
        )
        entry = await store.get("lesson-a")
        assert entry.reinforcement_count == 0

        new = await store.increment_reinforcement("lesson-a")
        assert new == 1
        new = await store.increment_reinforcement("lesson-a", by=2)
        assert new == 3

        entry = await store.get("lesson-a")
        assert entry.reinforcement_count == 3
        # list_all also surfaces it
        metas = {m.name: m for m in await store.list_all()}
        assert metas["lesson-a"].reinforcement_count == 3

    @pytest.mark.asyncio
    async def test_increment_unknown_returns_negative(self, store):
        assert await store.increment_reinforcement("nope") == -1

    @pytest.mark.asyncio
    async def test_mark_and_get_promoted(self, store):
        await store.add(name="lesson-b", content="## Steps\n1. x",
                        description="b", tags=["t"])
        assert await store.get_promoted_skill("lesson-b") is None
        assert await store.mark_promoted("lesson-b", "lesson-b-skill") is True
        assert await store.get_promoted_skill("lesson-b") == "lesson-b-skill"


# ── Promotion gates + writing ────────────────────────────────────────────

class TestSkillPromoter:

    @pytest.mark.asyncio
    async def test_below_gate_not_promoted(self, store, candidates_dir):
        # Reinforced once, never used → below default gate (min 3 / min 2).
        await _seed(store, "weak-lesson", reinforce=1, uses=0)
        promoter = SkillPromoter(store, PromotingLLM(), candidates_dir)
        report = await promoter.run()
        assert "weak-lesson" not in report.promoted
        assert report.candidate_skills == []

    @pytest.mark.asyncio
    async def test_repeated_stable_lesson_is_promoted(self, store, candidates_dir):
        await _seed(store, "hot-lesson", reinforce=3, uses=2)
        llm = PromotingLLM()
        promoter = SkillPromoter(store, llm, candidates_dir,
                                 min_reinforcement=3, min_uses=2)
        report = await promoter.run()

        assert "hot-lesson" in report.promoted
        assert len(report.candidate_skills) == 1
        slug = report.candidate_skills[0]

        # A candidate SKILL.md was written with status: candidate + provenance.
        skill_md = candidates_dir / slug / "SKILL.md"
        assert skill_md.exists()
        text = skill_md.read_text(encoding="utf-8")
        assert "status: candidate" in text
        assert "promoted_from:" in text
        assert "## Steps" in text

        # The experience is marked promoted so it won't be re-promoted.
        assert await store.get_promoted_skill("hot-lesson") == slug

    @pytest.mark.asyncio
    async def test_promotion_is_idempotent(self, store, candidates_dir):
        await _seed(store, "hot-lesson-2", reinforce=4, uses=3)
        llm = PromotingLLM()
        promoter = SkillPromoter(store, llm, candidates_dir,
                                 min_reinforcement=3, min_uses=2)
        first = await promoter.run()
        assert "hot-lesson-2" in first.promoted
        calls_after_first = llm.calls

        # Second pass must NOT re-promote (already marked) and must NOT call the
        # LLM judge again for it.
        second = await promoter.run()
        assert "hot-lesson-2" not in second.promoted
        assert llm.calls == calls_after_first

    @pytest.mark.asyncio
    async def test_non_operationalizable_is_rejected(self, store, candidates_dir):
        await _seed(store, "just-a-fact", reinforce=5, uses=4)
        promoter = SkillPromoter(store, RejectingLLM(), candidates_dir,
                                 min_reinforcement=3, min_uses=2)
        report = await promoter.run()
        assert "just-a-fact" in report.considered
        assert "just-a-fact" in report.rejected
        assert "just-a-fact" not in report.promoted
        # Not marked promoted → remains eligible if it later becomes a procedure.
        assert await store.get_promoted_skill("just-a-fact") is None

    @pytest.mark.asyncio
    async def test_max_per_run_caps_promotions(self, store, candidates_dir):
        for i in range(4):
            await _seed(store, f"lesson-{i}", reinforce=5, uses=3)
        promoter = SkillPromoter(store, PromotingLLM(), candidates_dir,
                                 min_reinforcement=3, min_uses=2, max_per_run=2)
        report = await promoter.run()
        assert len(report.promoted) == 2

    @pytest.mark.asyncio
    async def test_stray_frontmatter_in_body_is_stripped(self, store, candidates_dir):
        await _seed(store, "fm-lesson", reinforce=3, uses=2)

        class FrontmatterLLM:
            async def call(self, system_prompt="", messages=None, temperature=0.7, **kwargs):
                return {"content": json.dumps({
                    "operationalizable": True,
                    "reason": "procedure",
                    "skill_name": "fm-skill",
                    "skill_description": "desc",
                    "when_to_use": "when x",
                    # LLM disobeys and includes its own frontmatter block.
                    "instructions": (
                        "---\nname: bogus\nstatus: live\n---\n"
                        "## When to Use\n- x\n\n## Steps\n1. a\n"
                    ),
                    "safe": True,
                })}

        promoter = SkillPromoter(store, FrontmatterLLM(), candidates_dir,
                                 min_reinforcement=3, min_uses=2)
        report = await promoter.run()
        slug = report.candidate_skills[0]
        text = (candidates_dir / slug / "SKILL.md").read_text(encoding="utf-8")
        # Exactly one frontmatter block, and it's ours (status: candidate, not live).
        assert text.count("---") == 2
        assert "status: candidate" in text
        assert "status: live" not in text
        assert "name: bogus" not in text

    @pytest.mark.asyncio
    async def test_auto_activate_registers_candidate_into_live_registry(
        self, store, candidates_dir
    ):
        from copanion.skills.registry import SkillRegistry

        registry = SkillRegistry()  # empty; no skill dirs yet
        await _seed(store, "auto-lesson", reinforce=3, uses=2)
        promoter = SkillPromoter(
            store, PromotingLLM(), candidates_dir,
            registry=registry, min_reinforcement=3, min_uses=2,
            auto_activate=True,
        )
        report = await promoter.run()
        slug = report.candidate_skills[0]
        # The candidate is discoverable in the live registry after promotion.
        assert slug in registry.list_skills()


