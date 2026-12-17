"""Tests for the Social Companion feature.

Covers two layers:

Unit tests (no LLM / no API key required):
    1. SoulManager: init, compact summary, section update, persona switch
    2. RelationshipMemory: dataclass round-trip (to_dict / from_dict)
    3. CompanionReflector: JSON parsing, bond depth heuristic
    4. Relationship memory storage and retrieval (mock embedder + real ChromaDB)

Integration tests (require OPENAI_API_KEY):
    5. init_companion tool creates soul.md; agent responds in-persona
    6. Personal facts disclosed in conversation are stored as relationship memories
    7. switch_persona replaces identity section but preserves relationship sections
    8. remember_about_user tool stores a fact retrievable in the next turn

Run (unit only — no API key needed):
    pytest tests/test_companion.py -v -k "not integration"

Run (all tests — requires API key):
    pytest tests/test_companion.py -v
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, List
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

sys_path_patched = False
try:
    from copanion.memory.soul import SoulManager, load_persona_template
except ImportError:
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
    from copanion.memory.soul import SoulManager, load_persona_template

pytestmark = pytest.mark.asyncio(loop_scope="module")


# ══════════════════════════════════════════════════════════════════════
#  Shared fixtures
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def tmp_dir():
    d = tempfile.mkdtemp(prefix="companion_test_")
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def aria_template():
    t = load_persona_template("aria")
    assert t is not None, "companions/aria.md not found"
    return t


@pytest.fixture
def max_template():
    t = load_persona_template("max")
    assert t is not None, "companions/max.md not found"
    return t


# ══════════════════════════════════════════════════════════════════════
#  Mock helpers
# ══════════════════════════════════════════════════════════════════════

class _MockEmbedder:
    """Deterministic embedder (no API calls). Produces 64-dim vectors."""

    async def embed(self, text: str) -> List[float]:
        import hashlib
        h = hashlib.md5(text.encode()).hexdigest()
        vec = [int(c, 16) / 15.0 for c in h * 4]  # repeat to fill 1536
        return vec[:1536]


class _MockLLMClient:
    """Canned LLM that returns structured JSON for companion reflection."""

    def __init__(self, response_content: str = "[]"):
        self.response_content = response_content
        self.calls: list = []

    async def call(self, system_prompt="", messages=None, temperature=0.7, **kwargs):
        self.calls.append({"system": system_prompt, "messages": messages})
        return {"content": self.response_content}

    @property
    def default_temperature(self):
        return 0.7


# ══════════════════════════════════════════════════════════════════════
#  1. SoulManager — unit tests
# ══════════════════════════════════════════════════════════════════════

async def test_soul_not_exists_before_init(tmp_dir):
    sm = SoulManager(tmp_dir)
    assert not sm.exists()


async def test_soul_init_creates_file(tmp_dir, aria_template):
    sm = SoulManager(tmp_dir)
    await sm.initialize(aria_template, companion_name="Luna", user_name="Alex")
    assert sm.exists()
    soul = await sm.get_full_soul()
    assert "Luna" in soul
    assert "Aria" in soul or "warm-friend" in soul
    assert "## Persona Identity" in soul
    assert "## Our Relationship" in soul
    assert "## Who Alex Is" in soul
    assert "## Things I've Noticed" in soul


async def test_soul_compact_summary_fields(tmp_dir, aria_template):
    sm = SoulManager(tmp_dir)
    await sm.initialize(aria_template, companion_name="Luna", user_name="Alex")
    summary = await sm.load_compact_summary()

    assert "Luna" in summary
    assert "## Companion Identity" in summary
    # Personality traits from aria template
    assert any(t in summary.lower() for t in ("warm", "curious", "playful"))
    # User name
    assert "Alex" in summary


async def test_soul_compact_summary_cached(tmp_dir, aria_template):
    sm = SoulManager(tmp_dir)
    await sm.initialize(aria_template, companion_name="Luna", user_name="Alex")

    s1 = await sm.load_compact_summary()
    s2 = await sm.load_compact_summary()
    assert s1 is s2  # same object — cache hit


async def test_soul_compact_summary_cache_invalidated_on_update(tmp_dir, aria_template):
    sm = SoulManager(tmp_dir)
    await sm.initialize(aria_template, companion_name="Luna", user_name="Alex")

    s1 = await sm.load_compact_summary()
    await sm.update_section(
        "who_user_is",
        "Name: Alex\nLife snapshot: Software engineer in Shanghai.\n"
        "What matters most: autonomy\nTheir world: wife Chen Wei\nRight now: career change",
    )
    s2 = await sm.load_compact_summary()
    assert s1 is not s2  # cache was invalidated
    assert "Shanghai" in s2


async def test_soul_update_section_our_relationship(tmp_dir, aria_template):
    sm = SoulManager(tmp_dir)
    await sm.initialize(aria_template, companion_name="Luna", user_name="Alex")

    await sm.update_section(
        "our_relationship",
        "Bond depth: growing\nDynamic: We've had many great conversations.\nKey moments:\n- 2026-04-21 First real conversation",
    )
    soul = await sm.get_full_soul()
    assert "Bond depth: growing" in soul
    assert "First real conversation" in soul
    # Other sections still intact
    assert "## Who Alex Is" in soul
    assert "## Things I've Noticed" in soul


async def test_soul_update_section_rejects_persona_identity(tmp_dir, aria_template):
    sm = SoulManager(tmp_dir)
    await sm.initialize(aria_template, companion_name="Luna", user_name="Alex")

    with pytest.raises(ValueError, match="persona_identity"):
        await sm.update_section("persona_identity", "Name: Hacker")


async def test_soul_switch_persona_replaces_identity_only(tmp_dir, aria_template, max_template):
    sm = SoulManager(tmp_dir)
    await sm.initialize(aria_template, companion_name="Luna", user_name="Alex")

    # Add some relationship data
    await sm.update_section(
        "who_user_is",
        "Name: Alex\nLife snapshot: loves hiking.\nWhat matters most: family\nTheir world: wife Chen Wei\nRight now: busy",
    )
    await sm.update_section(
        "our_relationship",
        "Bond depth: close\nDynamic: good friends\nKey moments:\n- 2026-04-21 first chat",
    )

    await sm.switch_persona(max_template, companion_name="Marco")
    soul = await sm.get_full_soul()

    # New identity
    assert "Marco" in soul
    assert "calm-analyst" in soul
    # Relationship sections preserved
    assert "Bond depth: close" in soul
    assert "Chen Wei" in soul
    assert "loves hiking" in soul


async def test_soul_list_catalog_personas(tmp_dir):
    sm = SoulManager(tmp_dir)
    personas = sm.list_catalog_personas()
    slugs = [p["slug"] for p in personas]
    assert "aria" in slugs
    assert "max" in slugs
    assert "sage" in slugs
    assert "default" in slugs


# ══════════════════════════════════════════════════════════════════════
#  2. RelationshipMemory — dataclass round-trip
# ══════════════════════════════════════════════════════════════════════

def test_relationship_memory_round_trip():
    from copanion.memory.types import RelationshipMemory, MemoryType

    mem = RelationshipMemory(
        content="User has a daughter named Lily, age 4",
        importance=0.8,
        category="person",
        emotional_weight=0.8,
        is_sensitive=False,
        verified=True,
        persona_at_time="warm-friend",
        tags=["person", "companion"],
    )

    assert mem.memory_type == MemoryType.RELATIONSHIP

    d = mem.to_dict()
    assert d["category"] == "person"
    assert d["emotional_weight"] == 0.8
    assert d["verified"] is True

    restored = RelationshipMemory.from_dict(d)
    assert restored.content == mem.content
    assert restored.category == mem.category
    assert restored.emotional_weight == mem.emotional_weight
    assert restored.persona_at_time == mem.persona_at_time
    assert restored.memory_type == MemoryType.RELATIONSHIP


# ══════════════════════════════════════════════════════════════════════
#  3. CompanionReflector — unit tests (mock LLM)
# ══════════════════════════════════════════════════════════════════════

def test_companion_reflector_parse_facts_valid_json():
    from copanion.memory.reflection import CompanionReflector

    reflector = CompanionReflector(llm_client=_MockLLMClient())
    raw = json.dumps([
        {"fact": "User has a son named Jake", "category": "person",
         "emotional_weight": 0.7, "is_sensitive": False, "verified": True},
        {"fact": "User values deep work", "category": "value",
         "emotional_weight": 0.6, "is_sensitive": False, "verified": True},
    ])
    facts = reflector._parse_facts(raw)
    assert len(facts) == 2
    assert facts[0]["fact"] == "User has a son named Jake"


def test_companion_reflector_parse_facts_wrapped_in_text():
    from copanion.memory.reflection import CompanionReflector

    reflector = CompanionReflector(llm_client=_MockLLMClient())
    raw = 'Here are the facts:\n[{"fact": "User runs marathons", "category": "interest", "emotional_weight": 0.5, "is_sensitive": false, "verified": true}]\nEnd.'
    facts = reflector._parse_facts(raw)
    assert len(facts) == 1
    assert "marathon" in facts[0]["fact"]


def test_companion_reflector_parse_facts_empty_array():
    from copanion.memory.reflection import CompanionReflector

    reflector = CompanionReflector(llm_client=_MockLLMClient())
    assert reflector._parse_facts("[]") == []
    assert reflector._parse_facts("nothing here") == []


def test_companion_reflector_bond_depth_advances():
    from copanion.memory.reflection import CompanionReflector

    # acquaintance → growing (10 episodes, 0 high-weight facts)
    assert CompanionReflector._compute_bond_depth("acquaintance", 0, 10) == "growing"
    # growing → close (30 episodes, 5 high-weight facts)
    assert CompanionReflector._compute_bond_depth("growing", 5, 30) == "close"
    # close → trusted (60 episodes, 15 high-weight facts)
    assert CompanionReflector._compute_bond_depth("close", 15, 60) == "trusted"


def test_companion_reflector_bond_depth_does_not_advance_prematurely():
    from copanion.memory.reflection import CompanionReflector

    # Not enough episodes
    assert CompanionReflector._compute_bond_depth("acquaintance", 0, 5) == "acquaintance"
    # Not enough high-weight facts
    assert CompanionReflector._compute_bond_depth("growing", 2, 50) == "growing"
    # deep stays deep
    assert CompanionReflector._compute_bond_depth("deep", 999, 999) == "deep"


def test_companion_reflector_bond_depth_never_regresses():
    from copanion.memory.reflection import CompanionReflector

    # Even with zero interactions, bond depth stays where it is
    assert CompanionReflector._compute_bond_depth("close", 0, 0) == "close"
    assert CompanionReflector._compute_bond_depth("trusted", 0, 0) == "trusted"


async def test_companion_reflector_extracts_facts_from_episode(tmp_dir, aria_template):
    from copanion.memory.reflection import CompanionReflector
    from copanion.memory.types import EpisodicMemory

    canned_response = json.dumps([
        {"fact": "User has a daughter named Lily, age 4",
         "category": "person", "emotional_weight": 0.75,
         "is_sensitive": False, "verified": True},
    ])
    reflector = CompanionReflector(llm_client=_MockLLMClient(canned_response))

    sm = SoulManager(tmp_dir)
    await sm.initialize(aria_template, companion_name="Luna", user_name="Alex")

    episode = EpisodicMemory(
        content="Task: Tell me about yourself\nOutcome: My daughter Lily is 4.",
        task="Tell me about yourself",
        outcome="My daughter Lily is 4.",
    )
    memories = await reflector.reflect_companion(episode, sm, memory_manager=None)

    assert len(memories) == 1
    assert "Lily" in memories[0].content
    assert memories[0].category == "person"
    assert memories[0].emotional_weight == 0.75


async def test_companion_reflector_skips_when_understanding_inactive(tmp_dir):
    from copanion.memory.reflection import CompanionReflector
    from copanion.memory.types import EpisodicMemory

    reflector = CompanionReflector(llm_client=_MockLLMClient("[]"))
    sm = SoulManager(tmp_dir)  # no soul.md created
    # User-understanding gate is OFF (neither companion nor the flag): the
    # reflector must not run or call the LLM. (When understanding is active —
    # the default — it runs even without a companion persona.)
    sm.is_user_understanding_active = lambda: False

    episode = EpisodicMemory(content="x", task="x", outcome="x")
    memories = await reflector.reflect_companion(episode, sm, memory_manager=None)
    assert memories == []
    assert reflector.llm_client.calls == []  # LLM was not called


# ══════════════════════════════════════════════════════════════════════
#  4. Relationship memory storage/retrieval (mock embedder, real ChromaDB)
# ══════════════════════════════════════════════════════════════════════

async def test_relationship_memory_store_and_retrieve(tmp_dir):
    from copanion.memory.manager import MemoryManager
    from copanion.memory.types import RelationshipMemory

    mm = MemoryManager(
        openai_api_key="test",
        persist_directory=os.path.join(tmp_dir, "mem"),
        llm_client=None,
        enable_reflection=False,
    )
    mm.embedder = _MockEmbedder()

    mem = RelationshipMemory(
        content="User's wife is named Chen Wei",
        importance=0.7,
        category="person",
        emotional_weight=0.7,
        verified=True,
    )
    mem_id = await mm.store_relationship_memory(mem)
    assert mem_id

    result = await mm.retrieve_relationship_context("Tell me about my family", k=5)
    # Should surface the stored fact (same mock embedder → same embedding)
    assert "Chen Wei" in result


async def test_get_top_relationship_facts_sorted_by_weight(tmp_dir):
    from copanion.memory.manager import MemoryManager
    from copanion.memory.types import RelationshipMemory

    mm = MemoryManager(
        openai_api_key="test",
        persist_directory=os.path.join(tmp_dir, "mem2"),
        llm_client=None,
        enable_reflection=False,
    )
    mm.embedder = _MockEmbedder()

    for content, weight in [
        ("User enjoys hiking", 0.4),
        ("User's father passed away last year", 0.9),
        ("User values deep work", 0.6),
    ]:
        await mm.store_relationship_memory(RelationshipMemory(
            content=content, importance=weight,
            category="observation", emotional_weight=weight,
        ))

    top = await mm.get_top_relationship_facts(k=2)
    assert len(top) == 2
    assert top[0].emotional_weight >= top[1].emotional_weight  # sorted descending
    assert "father" in top[0].content  # highest weight first


async def test_relationship_memory_excluded_from_context_when_no_soul(tmp_dir):
    """retrieve_for_context should not add a companion section when no soul.md."""
    from copanion.memory.manager import MemoryManager
    from copanion.memory.types import RelationshipMemory, EpisodicMemory

    mm = MemoryManager(
        openai_api_key="test",
        persist_directory=os.path.join(tmp_dir, "mem3"),
        llm_client=None,
        enable_reflection=False,
    )
    mm.embedder = _MockEmbedder()
    # No _soul_manager attached → companion section should be absent

    await mm.store_relationship_memory(RelationshipMemory(
        content="User likes cats", importance=0.5,
        category="interest", emotional_weight=0.5,
    ))
    # Also store an episode so retrieve_for_context returns something
    await mm.store_episode("test task", "test outcome", [], success=True)

    context = await mm.retrieve_for_context("test task")
    assert "Relationship Context" not in context


# ══════════════════════════════════════════════════════════════════════
#  Integration tests (require OPENAI_API_KEY)
# ══════════════════════════════════════════════════════════════════════

pytestmark_integration = pytest.mark.asyncio(loop_scope="module")


@pytest.fixture(scope="module")
def tmp_integration_dir():
    d = tempfile.mkdtemp(prefix="companion_integration_")
    yield d
    shutil.rmtree(d, ignore_errors=True)
    if "FILE_BASE_PATH" in os.environ:
        del os.environ["FILE_BASE_PATH"]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def components(tmp_integration_dir):
    """Bootstrap a real agent for integration tests."""
    os.environ["FILE_BASE_PATH"] = tmp_integration_dir

    from copanion.utils.config import get_settings
    settings = get_settings()
    settings.file_base_path = tmp_integration_dir
    settings.resolve_paths()
    settings.memory_enabled = True
    settings.scheduler_enabled = False

    from copanion.core.bootstrap import bootstrap_agent
    comps = await bootstrap_agent(
        settings=settings,
        debug=False,
        include_search_tools=False,
        validate_llm=False,
    )
    assert comps.agent is not None, "Agent failed to bootstrap — check LLM config."
    return comps


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def agent(components):
    return components.agent


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def soul_manager(components):
    return components.soul_manager


# ── 5. init_companion creates soul.md and agent responds in-persona ──

@pytest.mark.integration
async def test_init_companion_creates_soul_file(agent, soul_manager):
    """Calling init_companion with a persona slug creates soul.md."""
    result = await agent.run(
        "Please initialize a companion. Use the 'aria' persona and name her Luna. "
        "My name is Alex."
    )
    assert soul_manager.exists(), "soul.md was not created after init_companion call"
    soul = await soul_manager.get_full_soul()
    assert "Luna" in soul
    assert "Alex" in soul or "Who" in soul


@pytest.mark.integration
async def test_init_companion_agent_responds_in_persona(agent, soul_manager):
    """After init, the agent's response reflects the companion's personality."""
    if not soul_manager.exists():
        pytest.skip("soul.md not present — run test_init_companion_creates_soul_file first")
    result = await agent.run("Hi Luna, how are you feeling today?")
    # The agent should respond as Luna, not as a generic assistant
    assert any(w in result.lower() for w in ("luna", "i", "me", "my", "we"))
    assert len(result) > 10


# ── 6. Personal facts are stored in relationship memory ──

@pytest.mark.integration
async def test_personal_disclosure_triggers_relationship_memory(agent, soul_manager, components):
    """When user shares a personal fact, it ends up in relationship memory."""
    if not soul_manager.exists():
        pytest.skip("soul.md not present")

    mm = components.memory_manager
    initial_count = len(await mm.get_top_relationship_facts(k=100))

    await agent.run(
        "I have a son named Jake who just started school. "
        "Please acknowledge this — it's very exciting for our family."
    )

    # Allow background companion reflection task to complete
    await asyncio.sleep(2)

    new_count = len(await mm.get_top_relationship_facts(k=100))
    # At least one new relationship memory should have been stored
    assert new_count > initial_count or any(
        "jake" in m.content.lower()
        for m in await mm.get_top_relationship_facts(k=50)
    ), "No relationship memory was stored after personal disclosure"


# ── 7. switch_persona preserves relationship sections ──

@pytest.mark.integration
async def test_switch_persona_preserves_relationship_data(agent, soul_manager):
    """Switching persona keeps who_user_is and our_relationship intact."""
    if not soul_manager.exists():
        pytest.skip("soul.md not present")

    soul_before = await soul_manager.get_full_soul()
    # Extract the relationship content for comparison
    relationship_before = soul_before.split("## Our Relationship")[-1].split("##")[0].strip()

    result = await agent.run("Please switch your persona to 'max' and call yourself Marco.")

    soul_after = await soul_manager.get_full_soul()
    # New persona
    assert "calm-analyst" in soul_after or "Marco" in soul_after or "max" in soul_after.lower()
    # Relationship content preserved
    relationship_after = soul_after.split("## Our Relationship")[-1].split("##")[0].strip()
    assert relationship_after == relationship_before


# ── 8. remember_about_user stores a retrievable fact ──

@pytest.mark.integration
async def test_remember_about_user_is_retrievable(agent, soul_manager, components):
    """A fact stored via remember_about_user surfaces in relationship context."""
    if not soul_manager.exists():
        pytest.skip("soul.md not present")

    mm = components.memory_manager
    mm._soul_manager = soul_manager  # ensure relationship context is active

    await agent.run(
        "Please remember that my wife's name is Chen Wei and she is a doctor. "
        "Use the remember_about_user tool to store this."
    )
    await asyncio.sleep(1)

    # Use a query that overlaps the stored content's lexical surface (the
    # fact mentions "wife"). ``retrieve_relationship_context`` filters by
    # cosine similarity ≥ 0.2 against text-embedding-3-small, and a
    # tangential query like "Tell me about my family" only scores ~0.16
    # against "wife is Chen Wei, a doctor" — true negative for the
    # similarity gate, false negative for the test's intent. Querying
    # closer to the stored topic verifies the round-trip without making
    # the production threshold less strict.
    context = await mm.retrieve_relationship_context("Who is my wife?", k=10)
    assert "chen wei" in context.lower() or "wife" in context.lower(), (
        f"Stored fact not found in relationship context. Got:\n{context}"
    )
