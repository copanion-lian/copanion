from __future__ import annotations

from typing import Any

import pytest


class _StubModel:
    model = "offline-e2e-model"

    async def call(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"content": "", "tool_calls": None, "usage": {}}


class _DeterministicEmbedder:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def embed(self, _text: str) -> list[float]:
        return [1.0, 0.0, 0.0]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0, 0.0] for _text in texts]

    def clear_cache(self) -> None:
        pass


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_memory_and_experience_survive_real_bootstrap_and_reopen(
    tmp_path,
    monkeypatch,
) -> None:
    from copanion.core.bootstrap import CompositionOverrides, bootstrap_agent
    from copanion.memory.experience.store import ExperienceStore
    from copanion.memory.store import ChromaMemoryStore
    from copanion.memory.types import MemoryType
    from copanion.utils.config import Settings

    monkeypatch.setattr(
        "copanion.memory.manager.OpenAIEmbedder",
        _DeterministicEmbedder,
    )

    settings = Settings(
        file_base_path=str(tmp_path),
        memory_persist_directory=str(tmp_path / "memory"),
        experience_dir=str(tmp_path / "experience"),
        scheduler_store_path=str(tmp_path / "scheduler"),
        user_preferences_path=str(tmp_path / "user_preferences.json"),
        log_file=str(tmp_path / "logs" / "copanion.log"),
        memory_enabled=True,
        memory_enable_reflection=False,
        experience_enabled=True,
        experience_auto_extract=False,
        experience_skill_promotion_enabled=False,
        scheduler_enabled=False,
        mcp_enabled=False,
        skills_enabled=False,
        browser_enabled=False,
    )
    components = await bootstrap_agent(
        settings=settings,
        overrides=CompositionOverrides(llm_client=_StubModel(), tools=[]),
        validate_llm=False,
    )

    memory_manager = components.memory_manager
    experience_store = components.experience_store
    assert memory_manager is not None
    assert experience_store is not None

    episode_id = await memory_manager.store_episode(
        task="Diagnose a stale cache",
        outcome="Invalidate the cache after updating the source record.",
        actions=["inspect", "invalidate"],
        success=True,
    )
    experience_path = await experience_store.add(
        name="invalidate-stale-cache",
        content=(
            "## Steps\n"
            "1. Update the source record.\n"
            "2. Invalidate the related cache key."
        ),
        description="Invalidate related cache keys after source updates",
        tags=["cache", "consistency"],
    )

    retrieved = await memory_manager.retrieve(
        "cache invalidation",
        memory_type=MemoryType.EPISODIC,
        k=3,
    )
    matches = await experience_store.search(
        "cache invalidation",
        k=3,
        min_similarity=0.0,
    )
    context = await memory_manager.retrieve_for_context(
        "Fix stale cache data",
        min_similarity_override=0.0,
    )

    assert any(item.memory.id == episode_id for item in retrieved)
    assert matches and matches[0].name == "invalidate-stale-cache"
    assert "Invalidate the cache" in context
    assert "Invalidate the related cache key" in context
    assert experience_path.endswith("invalidate-stale-cache.md")

    reopened_memory = ChromaMemoryStore(
        persist_directory=settings.memory_persist_directory,
    )
    reopened_experience = ExperienceStore(
        experience_dir=settings.experience_dir,
        chroma_persist_dir=settings.memory_persist_directory,
        embedder=_DeterministicEmbedder(),
    )
    try:
        persisted_episodes = await reopened_memory.get_all(MemoryType.EPISODIC)
        persisted_experience = await reopened_experience.get(
            "invalidate-stale-cache"
        )

        assert any(episode.id == episode_id for episode in persisted_episodes)
        assert persisted_experience is not None
        assert "Invalidate the related cache key" in persisted_experience.content
    finally:
        reopened_memory.close()
        memory_manager.store.close()