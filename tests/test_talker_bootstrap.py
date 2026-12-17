"""Tests for ACE Talker self-contained tool initialization and schemas."""

import asyncio
from types import SimpleNamespace


def test_auto_seed_imports_historical_speakers_and_builds_persona(tmp_path):
    from copanion.tools.talker_store import TalkerStore
    from copanion.tools.talker_tools import create_talker_tools

    persist_dir = tmp_path / "memory"
    settings = SimpleNamespace(memory_persist_directory=str(persist_dir))

    async def run():
        tools = await create_talker_tools(settings, memory_manager=None)
        store = tools[0]._store  # all tools share the same store
        return await store.count({"status": "gave_talk"}), store

    count, store = asyncio.run(run())
    assert count == 47
    persona = store.load_persona()
    assert persona is not None
    assert persona["source"] == "talker_db"
    assert persona["n_speakers"] == 47
    assert "scoring_weights" in persona


def test_auto_seed_skips_when_historical_speaker_exists(tmp_path):
    from copanion.tools.talker_tools import create_talker_tools

    persist_dir = tmp_path / "memory"
    settings = SimpleNamespace(memory_persist_directory=str(persist_dir))

    async def run():
        # First call seeds
        tools = await create_talker_tools(settings, memory_manager=None)
        store = tools[0]._store
        count1 = await store.count({"status": "gave_talk"})
        # Second call should NOT re-seed (already has gave_talk records)
        tools2 = await create_talker_tools(settings, memory_manager=None)
        store2 = tools2[0]._store
        count2 = await store2.count({"status": "gave_talk"})
        return count1, count2

    c1, c2 = asyncio.run(run())
    assert c1 == 47
    assert c2 == 47  # same count, not doubled


def test_talker_tools_expose_supported_filters(tmp_path):
    from copanion.tools.talker_tools import create_talker_tools

    settings = SimpleNamespace(memory_persist_directory=str(tmp_path / "m"))

    async def run():
        return await create_talker_tools(settings, memory_manager=None)

    tools = asyncio.run(run())
    by_name = {tool.name: tool for tool in tools}

    assert {
        "talker_db_query",
        "talker_db_stats",
        "talker_db_upsert",
        "talker_db_update_status",
        "talker_persona_get",
    } <= set(by_name)

    query_props = by_name["talker_db_query"].input_schema["properties"]
    stats_props = by_name["talker_db_stats"].input_schema["properties"]
    assert "series" in query_props
    assert "career_stage" in stats_props
    assert "series" in stats_props