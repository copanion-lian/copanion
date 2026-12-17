"""Tests for the Experience (Procedural Memory) system.

Covers:
  - ExperienceStore: CRUD, search, sync, persistence
  - ExperienceUpdateSubagent: trivial-log filtering, extraction, deduplication
  - Experience tools: search tool, load tool
  - Update triggers: CLI task counter, server startup interval, integration

Run with:
    cd /home/jialia/projects/agents/copanion
    conda activate agents
    python -m pytest tests/test_experience.py -v -s
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from copanion.memory.experience.types import UpdateReport, SyncReport


# ══════════════════════════════════════════════════════════════════════
#  Mocks
# ══════════════════════════════════════════════════════════════════════

class MockEmbedder:
    """Returns deterministic embeddings based on content hash."""

    async def embed(self, text: str) -> List[float]:
        import hashlib
        h = hashlib.md5(text.encode()).hexdigest()
        vec = [int(c, 16) / 15.0 for c in h[:64]]
        while len(vec) < 64:
            vec.append(0.0)
        return vec[:64]


class MockLLMClient:
    """Returns canned responses for experience extraction / merge.

    Simulates the LLM contract:
    - Extraction: returns a JSON array starting with [
    - Merge: returns markdown starting with ---
    """

    def __init__(self):
        self.calls = []

    async def call(self, system_prompt="", messages=None, temperature=0.7, **kwargs):
        messages = messages or []
        self.calls.append(messages)
        user_msg = messages[-1]["content"] if messages else ""
        sys_lower = system_prompt.lower() if system_prompt else ""

        # Extraction call
        if "experience extraction engine" in user_msg.lower() or "extraction engine" in sys_lower:
            return {"content": json.dumps([{
                "name": "handle-api-rate-limits",
                "description": "How to handle API rate limits with exponential backoff",
                "tags": ["api", "rate-limit", "retry"],
                "content": (
                    "## When to Use\n"
                    "- Calling external APIs that enforce rate limits\n\n"
                    "## Steps\n"
                    "1. Catch 429 responses\n"
                    "2. Read Retry-After header\n"
                    "3. Apply exponential backoff\n"
                ),
            }])}

        # Merge call — return markdown starting with ---
        if "merging a new insight" in user_msg.lower() or "document editor" in sys_lower:
            return {"content": (
                "---\nname: handle-api-rate-limits\n"
                "description: How to handle API rate limits with exponential backoff\n"
                "tags:\n- api\n- rate-limit\n- retry\n"
                "created_at: '2026-01-01T00:00:00+00:00'\n"
                "updated_at: '2026-01-01T00:00:00+00:00'\n"
                "version: 1\n---\n\n"
                "## When to Use\n"
                "- Calling external APIs that enforce rate limits\n"
                "- Batch API calls with concurrency\n\n"
                "## Steps\n"
                "1. Catch 429 responses\n"
                "2. Read Retry-After header\n"
                "3. Apply exponential backoff with jitter\n"
            )}

        return {"content": "[]"}


def _make_log(task: str, tool_calls: int = 8, duration: float = 120.0) -> dict:
    """Create a minimal agent log dict."""
    return {
        "task": task,
        "outcome": f"Completed: {task}",
        "success": True,
        "tool_calls": tool_calls,
        "duration_seconds": duration,
        "steps": 5,
        "messages": [],
        "action_history": [],
    }


def _write_log(log_dir: Path, log_data: dict, offset: int = 0) -> Path:
    """Write a log file to disk in the standard agent-logs format."""
    ts = datetime.now(timezone.utc) + timedelta(seconds=offset)
    day_dir = log_dir / ts.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    fname = f"task_{ts.strftime('%H%M%S')}_test.json"
    path = day_dir / fname
    path.write_text(json.dumps(log_data), encoding="utf-8")
    return path


# ══════════════════════════════════════════════════════════════════════
#  Fixtures
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def tmp_dir():
    d = tempfile.mkdtemp(prefix="exp_test_")
    yield Path(d)
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def experience_dir(tmp_dir):
    return tmp_dir / "experience"


@pytest.fixture
def chroma_dir(tmp_dir):
    return tmp_dir / "memory"


@pytest.fixture
def log_dir(tmp_dir):
    return tmp_dir / "agent-logs"


@pytest.fixture
def embedder():
    return MockEmbedder()


@pytest.fixture
def llm_client():
    return MockLLMClient()


@pytest.fixture
def store(experience_dir, chroma_dir, embedder):
    from copanion.memory.experience.store import ExperienceStore
    return ExperienceStore(
        experience_dir=experience_dir,
        chroma_persist_dir=chroma_dir,
        embedder=embedder,
    )


@pytest.fixture
def updater(store, llm_client, log_dir):
    from copanion.memory.experience.updater import ExperienceUpdateSubagent
    return ExperienceUpdateSubagent(
        experience_store=store,
        llm_client=llm_client,
        log_dir=log_dir,
        max_per_extraction=3,
        min_tool_calls=3,
        min_duration=10,
        dedup_threshold=0.99,
    )


# ══════════════════════════════════════════════════════════════════════
#  Store CRUD
# ══════════════════════════════════════════════════════════════════════

class TestStoreCRUD:

    @pytest.mark.asyncio
    async def test_get_offloads_chroma_read(self, store):
        event_loop_thread = threading.get_ident()
        operation_threads = []

        class RecordingCollection:
            def get(self, **_kwargs):
                operation_threads.append(threading.get_ident())
                return {"ids": []}

        store._collection = RecordingCollection()

        assert await store.get("missing") is None
        assert operation_threads and all(
            thread != event_loop_thread for thread in operation_threads
        )

    @pytest.mark.asyncio
    async def test_add_and_get(self, store, experience_dir):
        path = await store.add(
            name="deploy-flask-app",
            content="## Steps\n1. Install flask\n2. Create app.py\n3. Run gunicorn",
            description="How to deploy a Flask application",
            tags=["python", "flask", "deployment"],
        )
        assert path and Path(path).exists()
        entry = await store.get("deploy-flask-app")
        assert entry is not None
        assert entry.name == "deploy-flask-app"
        assert entry.description == "How to deploy a Flask application"
        assert "flask" in entry.tags
        assert "Install flask" in entry.content
        assert entry.version == 1

    @pytest.mark.asyncio
    async def test_update_content(self, store):
        await store.add(name="test-update", content="## Steps\n1. Original step",
                        description="A test experience", tags=["test"])
        new_content = (
            "---\nname: test-update\ndescription: An updated test experience\n"
            "tags: [test, updated]\ncreated_at: '2026-01-01T00:00:00+00:00'\n"
            "updated_at: '2026-01-01T00:00:00+00:00'\nversion: 1\n---\n\n"
            "## Steps\n1. Updated step\n2. New step"
        )
        assert await store.update_content("test-update", new_content) is True
        updated = await store.get("test-update")
        assert updated.version == 2
        assert "Updated step" in updated.content

    @pytest.mark.asyncio
    async def test_delete(self, store):
        await store.add(name="delete-me", content="## Steps\n1. Temporary",
                        description="Will be deleted", tags=["temp"])
        assert store.count() == 1
        assert await store.delete("delete-me") is True
        assert await store.get("delete-me") is None
        assert store.count() == 0

    @pytest.mark.asyncio
    async def test_search(self, store):
        await store.add(name="python-data-analysis", content="## Steps\n1. Load pandas",
                        description="Analyze data with pandas in Python", tags=["python", "pandas"])
        await store.add(name="deploy-docker-container", content="## Steps\n1. Write Dockerfile",
                        description="Deploy applications with Docker containers", tags=["docker"])
        results = await store.search("analyze csv data with python", k=3)
        assert len(results) >= 1
        assert all(r.similarity > 0 for r in results)

    @pytest.mark.asyncio
    async def test_load_content_updates_use_count(self, store):
        await store.add(name="stats-test", content="## Steps\n1. Test",
                        description="Test use count tracking", tags=["test"])
        content = await store.load_content("stats-test")
        assert content is not None
        entry = await store.get("stats-test")
        assert entry.use_count == 1

    @pytest.mark.asyncio
    async def test_name_collision(self, store):
        path1 = await store.add(name="my-exp", content="## V1", description="First", tags=["test"])
        path2 = await store.add(name="my-exp", content="## V2", description="Second", tags=["test"])
        assert path1 != path2
        assert Path(path1).exists() and Path(path2).exists()

    @pytest.mark.asyncio
    async def test_list_all(self, store):
        await store.add(name="a-exp", content="## A", description="A", tags=["a"])
        await store.add(name="b-exp", content="## B", description="B", tags=["b"])
        items = await store.list_all()
        assert len(items) == 2
        assert {i.name for i in items} == {"a-exp", "b-exp"}

    @pytest.mark.asyncio
    async def test_batch_update_sentinel(self, store):
        assert await store.get_last_batch_update_time() is None
        now = datetime.now(timezone.utc)
        await store.set_last_batch_update_time(now)
        retrieved = await store.get_last_batch_update_time()
        assert retrieved is not None
        assert abs((retrieved - now).total_seconds()) < 2
        assert store.count() == 0  # sentinel not counted


# ══════════════════════════════════════════════════════════════════════
#  Disk sync
# ══════════════════════════════════════════════════════════════════════

class TestDiskSync:

    @pytest.mark.asyncio
    async def test_sync_new_file(self, store, experience_dir):
        user_file = experience_dir / "user-contributed-tip.md"
        user_file.write_text(
            "---\nname: user-contributed-tip\ndescription: A tip from the user\n"
            "tags: [user]\ncreated_at: '2026-04-14T00:00:00+00:00'\n"
            "updated_at: '2026-04-14T00:00:00+00:00'\nversion: 1\n---\n\n"
            "## Steps\n1. User's step\n", encoding="utf-8")
        report = await store.sync_from_disk()
        assert "user-contributed-tip" in report.added
        assert store.count() == 1

    @pytest.mark.asyncio
    async def test_sync_modified_file(self, store, experience_dir):
        await store.add(name="edit-me", content="## Steps\n1. Original",
                        description="Will be edited", tags=["test"])
        md_file = experience_dir / "edit-me.md"
        md_file.write_text(
            md_file.read_text(encoding="utf-8").replace("Original", "Modified by user"),
            encoding="utf-8")
        report = await store.sync_from_disk()
        assert "edit-me" in report.updated

    @pytest.mark.asyncio
    async def test_sync_deleted_file(self, store, experience_dir):
        await store.add(name="remove-me", content="## Steps\n1. Gone soon",
                        description="Will be removed", tags=["test"])
        (experience_dir / "remove-me.md").unlink()
        report = await store.sync_from_disk()
        assert "remove-me" in report.removed
        assert store.count() == 0

    @pytest.mark.asyncio
    async def test_sync_no_frontmatter(self, store, experience_dir):
        (experience_dir / "plain-tips.md").write_text(
            "# Plain Tips\n\nAlways use virtual environments.\n", encoding="utf-8")
        report = await store.sync_from_disk()
        assert "plain-tips" in report.added
        entry = await store.get("plain-tips")
        assert entry is not None and entry.description


# ══════════════════════════════════════════════════════════════════════
#  Updater (extraction pipeline)
# ══════════════════════════════════════════════════════════════════════

class TestUpdater:

    @pytest.mark.asyncio
    async def test_trivial_log_skip(self, updater, log_dir):
        day_dir = log_dir / datetime.now().strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True)
        (day_dir / "task_120000_trivial.json").write_text(json.dumps({
            "task": "What is 2+2?", "outcome": "4", "success": True,
            "tool_calls": 1, "duration_seconds": 2, "steps": 1,
        }))
        report = await updater.run()
        assert report.logs_skipped >= 1
        assert len(report.extracted) == 0

    @pytest.mark.asyncio
    async def test_extract_from_log(self, updater, log_dir, store):
        day_dir = log_dir / datetime.now().strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True)
        (day_dir / "task_130000_scrape-api.json").write_text(json.dumps({
            "task": "Scrape all products from the paginated REST API",
            "outcome": "Scraped 1500 products", "success": True,
            "tool_calls": 12, "duration_seconds": 180, "steps": 8,
            "action_history": [{"tool_name": "shell_exec", "tool_output": "ok"}],
        }))
        report = await updater.run()
        assert report.logs_processed >= 1
        assert len(report.extracted) >= 1
        assert store.count() >= 1

    @pytest.mark.asyncio
    async def test_single_log_extraction(self, updater, log_dir, store):
        day_dir = log_dir / datetime.now().strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True)
        log_file = day_dir / "task_140000_build-script.json"
        log_file.write_text(json.dumps({
            "task": "Write a Python build script",
            "outcome": "Created build.py", "success": True,
            "tool_calls": 8, "duration_seconds": 120, "steps": 6,
        }))
        report = await updater.extract_from_single_log(log_file)
        assert report.logs_processed == 1
        assert len(report.extracted) >= 1

    def test_summary_preserves_workflow_and_artifact_cues(self):
        from copanion.memory.experience.updater import ExperienceUpdateSubagent

        summary = ExperienceUpdateSubagent._summarize_log({
            "task": "Create a detailed comparison deck",
            "outcome": "Completed a polished slide deck with evidence notes",
            "success": True,
            "tool_calls": 18,
            "duration_seconds": 240,
            "action_history": [
                {
                    "tool_name": "activate_skill",
                    "tool_input": {"skill_name": "presentation-generation"},
                    "tool_output": "ok",
                },
                {
                    "tool_name": "plan_task",
                    "tool_input": {
                        "steps": [
                            {
                                "description": "Survey source repositories",
                                "status": "done",
                                "result": "Collected architecture notes",
                            },
                            {
                                "description": "Build final deck",
                                "status": "doing",
                            },
                        ]
                    },
                    "tool_output": "ok",
                },
                {
                    "tool_name": "write_file",
                    "tool_input": {
                        "path": "/home/user/private/workspace/deliverables/slides.html"
                    },
                    "tool_output": "wrote file",
                },
            ],
        })

        assert summary["skill_sequence"] == ["activate_skill:presentation-generation"]
        assert any("Survey source repositories" in item for item in summary["plan_milestones"])
        assert "deliverables/slides.html" in summary["artifact_cues"][0]
        assert "/home/user/private" not in summary["artifact_cues"][0]

    def test_summary_mines_shell_created_artifact_cues_from_outcome_and_outputs(self):
        from copanion.memory.experience.updater import ExperienceUpdateSubagent

        summary = ExperienceUpdateSubagent._summarize_log({
            "task": "Build a data-analysis notebook and figures",
            "outcome": (
                "Notebook: `/home/user/private/workspace/deliverables/analysis.ipynb`\n"
                "Findings: `/home/user/private/workspace/deliverables/findings.md`\n"
                "Figure: `/home/user/private/workspace/deliverables/figures/heatmap.png`"
            ),
            "success": True,
            "tool_calls": 10,
            "duration_seconds": 190,
            "action_history": [
                {
                    "tool_name": "execute_command",
                    "tool_input": {"command": "python build_notebook.py"},
                    "tool_output": (
                        "wrote /home/user/private/workspace/tmp/build_notebook.py\n"
                        "saved /home/user/private/workspace/data/yellow_tripdata.parquet"
                    ),
                },
            ],
        })

        cues = "\n".join(summary["artifact_cues"])
        assert "deliverables/analysis.ipynb" in cues
        assert "deliverables/figures/heatmap.png" in cues
        assert "data/yellow_tripdata.parquet" in cues
        assert "/home/user/private" not in cues


# ══════════════════════════════════════════════════════════════════════
#  Experience tools
# ══════════════════════════════════════════════════════════════════════

class TestExperienceTools:

    @pytest.mark.asyncio
    async def test_search_tool(self, store):
        from copanion.tools.experience_tool import ExperienceSearchTool
        await store.add(name="git-rebase-workflow", content="## Steps\n1. Fetch origin\n2. Rebase",
                        description="How to rebase feature branches on main", tags=["git", "rebase"])
        tool = ExperienceSearchTool(store)
        result = json.loads(await tool.execute(query="git rebase my branch", k=3))
        assert result["success"] is True
        assert result["count"] >= 1
        assert result["experiences"][0]["name"] == "git-rebase-workflow"

    @pytest.mark.asyncio
    async def test_load_tool(self, store):
        from copanion.tools.experience_tool import LoadExperienceTool
        await store.add(name="setup-postgres", content="## Steps\n1. Install postgres\n2. Create database",
                        description="How to set up PostgreSQL locally", tags=["postgres"])
        tool = LoadExperienceTool(store)
        result = json.loads(await tool.execute(name="setup-postgres"))
        assert result["success"] is True
        assert "Install postgres" in result["content"]

    @pytest.mark.asyncio
    async def test_load_tool_not_found(self, store):
        from copanion.tools.experience_tool import LoadExperienceTool
        tool = LoadExperienceTool(store)
        result = json.loads(await tool.execute(name="nonexistent"))
        assert result["success"] is False
        assert "not found" in result["error"].lower()


# ══════════════════════════════════════════════════════════════════════
#  CLI mode — task counter trigger
# ══════════════════════════════════════════════════════════════════════

class TestCLITaskCounter:

    @pytest.mark.asyncio
    async def test_counter_fires_at_threshold(self, store, updater, log_dir):
        from copanion.core.agent import Agent
        _write_log(log_dir, _make_log("Complex task"))
        agent = Agent.__new__(Agent)
        agent._task_count_since_experience_update = 0
        agent._experience_updater = updater

        mock_settings = MagicMock()
        mock_settings.experience_enabled = True
        mock_settings.experience_auto_extract = True
        mock_settings.experience_update_task_threshold = 5

        run_called = []
        original_run = updater.run
        async def tracked_run():
            run_called.append(True)
            return await original_run()
        updater.run = tracked_run

        with patch("copanion.core.agent.get_settings", return_value=mock_settings):
            for _ in range(4):
                await agent._maybe_trigger_experience_batch()
            assert len(run_called) == 0
            await agent._maybe_trigger_experience_batch()
            await asyncio.sleep(0.5)
        assert len(run_called) >= 1
        assert agent._task_count_since_experience_update == 0

    @pytest.mark.asyncio
    async def test_counter_resets_after_trigger(self, updater):
        from copanion.core.agent import Agent
        agent = Agent.__new__(Agent)
        agent._task_count_since_experience_update = 0
        agent._experience_updater = updater
        mock_settings = MagicMock()
        mock_settings.experience_enabled = True
        mock_settings.experience_auto_extract = True
        mock_settings.experience_update_task_threshold = 3
        updater.run = AsyncMock(return_value=UpdateReport())

        with patch("copanion.core.agent.get_settings", return_value=mock_settings):
            for _ in range(3):
                await agent._maybe_trigger_experience_batch()
            await asyncio.sleep(0.1)
            assert agent._task_count_since_experience_update == 0
            for _ in range(3):
                await agent._maybe_trigger_experience_batch()
            await asyncio.sleep(0.1)
            assert agent._task_count_since_experience_update == 0

    @pytest.mark.asyncio
    async def test_counter_disabled_when_threshold_zero(self, updater):
        from copanion.core.agent import Agent
        agent = Agent.__new__(Agent)
        agent._task_count_since_experience_update = 0
        agent._experience_updater = updater
        mock_settings = MagicMock()
        mock_settings.experience_enabled = True
        mock_settings.experience_auto_extract = True
        mock_settings.experience_update_task_threshold = 0
        updater.run = AsyncMock(return_value=UpdateReport())
        with patch("copanion.core.agent.get_settings", return_value=mock_settings):
            for _ in range(100):
                await agent._maybe_trigger_experience_batch()
        updater.run.assert_not_called()

    @pytest.mark.asyncio
    async def test_counter_disabled_when_experience_off(self, updater):
        from copanion.core.agent import Agent
        agent = Agent.__new__(Agent)
        agent._task_count_since_experience_update = 0
        agent._experience_updater = updater
        mock_settings = MagicMock()
        mock_settings.experience_enabled = False
        mock_settings.experience_auto_extract = True
        mock_settings.experience_update_task_threshold = 5
        updater.run = AsyncMock(return_value=UpdateReport())
        with patch("copanion.core.agent.get_settings", return_value=mock_settings):
            for _ in range(10):
                await agent._maybe_trigger_experience_batch()
        updater.run.assert_not_called()

    @pytest.mark.asyncio
    async def test_counter_noop_without_updater(self):
        from copanion.core.agent import Agent
        agent = Agent.__new__(Agent)
        agent._task_count_since_experience_update = 0
        mock_settings = MagicMock()
        mock_settings.experience_enabled = True
        mock_settings.experience_auto_extract = True
        mock_settings.experience_update_task_threshold = 3
        with patch("copanion.core.agent.get_settings", return_value=mock_settings):
            for _ in range(10):
                await agent._maybe_trigger_experience_batch()  # should not crash


# ══════════════════════════════════════════════════════════════════════
#  Server mode — startup interval check
# ══════════════════════════════════════════════════════════════════════

class TestServerStartupCheck:

    @pytest.mark.asyncio
    async def test_triggers_when_never_updated(self, store, updater):
        assert await store.get_last_batch_update_time() is None
        run_called = []
        original_run = updater.run
        async def tracked_run():
            run_called.append(True)
            return await original_run()
        updater.run = tracked_run
        interval = timedelta(days=1)
        last_batch = await store.get_last_batch_update_time()
        if last_batch is None or (datetime.now(timezone.utc) - last_batch) >= interval:
            await updater.run()
        assert len(run_called) >= 1

    @pytest.mark.asyncio
    async def test_triggers_when_interval_elapsed(self, store, updater):
        two_days_ago = datetime.now(timezone.utc) - timedelta(days=2)
        await store.set_last_batch_update_time(two_days_ago)
        run_called = []
        original_run = updater.run
        async def tracked_run():
            run_called.append(True)
            return await original_run()
        updater.run = tracked_run
        interval = timedelta(days=1)
        last_batch = await store.get_last_batch_update_time()
        if last_batch is None or (datetime.now(timezone.utc) - last_batch) >= interval:
            await updater.run()
        assert len(run_called) >= 1

    @pytest.mark.asyncio
    async def test_skips_when_recently_updated(self, store, updater):
        one_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
        await store.set_last_batch_update_time(one_hour_ago)
        run_called = []
        updater.run = AsyncMock(side_effect=lambda: run_called.append(True))
        interval = timedelta(days=1)
        last_batch = await store.get_last_batch_update_time()
        if (datetime.now(timezone.utc) - last_batch) >= interval:
            await updater.run()
        assert len(run_called) == 0

    @pytest.mark.asyncio
    async def test_sync_detects_user_files(self, store, experience_dir):
        (experience_dir / "user-tip.md").write_text(
            "---\nname: user-tip\ndescription: A tip\ntags: [user]\n"
            "created_at: '2026-04-14T00:00:00+00:00'\nupdated_at: '2026-04-14T00:00:00+00:00'\n"
            "version: 1\n---\n\n## Steps\n1. User step\n", encoding="utf-8")
        report = await store.sync_from_disk()
        assert "user-tip" in report.added
        assert store.count() == 1


# ══════════════════════════════════════════════════════════════════════
#  Integration: startup + counter coexistence
# ══════════════════════════════════════════════════════════════════════

class TestIntegration:

    @pytest.mark.asyncio
    async def test_startup_then_counter(self, store, updater, log_dir):
        from copanion.core.agent import Agent
        for i in range(3):
            _write_log(log_dir, _make_log(f"Task {i}"), offset=i)

        run_count = [0]
        original_run = updater.run
        async def tracked_run():
            run_count[0] += 1
            return await original_run()
        updater.run = tracked_run

        # Startup check
        interval = timedelta(days=1)
        last_batch = await store.get_last_batch_update_time()
        if last_batch is None or (datetime.now(timezone.utc) - last_batch) >= interval:
            await updater.run()
        startup_runs = run_count[0]
        assert startup_runs >= 1

        # CLI counter
        agent = Agent.__new__(Agent)
        agent._task_count_since_experience_update = 0
        agent._experience_updater = updater
        mock_settings = MagicMock()
        mock_settings.experience_enabled = True
        mock_settings.experience_auto_extract = True
        mock_settings.experience_update_task_threshold = 3
        with patch("copanion.core.agent.get_settings", return_value=mock_settings):
            for _ in range(3):
                await agent._maybe_trigger_experience_batch()
            await asyncio.sleep(0.5)
        assert run_count[0] >= startup_runs + 1

    @pytest.mark.asyncio
    async def test_full_flow_with_logs(self, store, updater, log_dir):
        for i in range(3):
            _write_log(log_dir, _make_log(f"Complex task {i}", tool_calls=10, duration=120), offset=i)
        report = await updater.run()
        assert report.logs_processed >= 1
        assert len(report.extracted) >= 1
        matches = await store.search("API scraping", k=3)
        assert len(matches) >= 1

    @pytest.mark.asyncio
    async def test_batch_timestamp_prevents_reprocessing(self, store, updater, log_dir):
        _write_log(log_dir, _make_log("First task"), offset=0)
        report1 = await updater.run()
        assert report1.logs_processed >= 1
        report2 = await updater.run()
        assert report2.logs_processed == 0
        _write_log(log_dir, _make_log("Second task"), offset=3)
        report3 = await updater.run()
        assert report3.logs_processed >= 1


# ══════════════════════════════════════════════════════════════════════
#  Output format validation
# ══════════════════════════════════════════════════════════════════════

class TestOutputFormatValidation:
    """Verify that extraction and merge outputs conform to required formats."""

    @pytest.mark.asyncio
    async def test_extraction_returns_valid_json_array(self, updater, log_dir, store):
        """Extraction must return a JSON array, each item with required keys."""
        day_dir = log_dir / datetime.now().strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True)
        (day_dir / "task_150000_complex.json").write_text(json.dumps(
            _make_log("Build a complex data pipeline", tool_calls=15, duration=200)
        ))
        report = await updater.run()
        assert report.logs_processed >= 1

        # Verify stored experience has required markdown sections
        if report.extracted:
            for name in report.extracted:
                entry = await store.get(name)
                assert entry is not None, f"Experience '{name}' not found in store"
                assert entry.content, f"Experience '{name}' has empty content"
                content_lower = entry.content.lower()
                assert "## when to use" in content_lower, \
                    f"Experience '{name}' missing '## When to Use' section"
                assert "## steps" in content_lower, \
                    f"Experience '{name}' missing '## Steps' section"
                assert entry.description, f"Experience '{name}' has empty description"
                assert len(entry.description) <= 500, \
                    f"Experience '{name}' description too long: {len(entry.description)}"
                assert entry.tags, f"Experience '{name}' has no tags"

    @pytest.mark.asyncio
    async def test_extraction_returns_empty_for_trivial(self, updater, log_dir):
        """Trivial logs must produce no experiences (not crash)."""
        day_dir = log_dir / datetime.now().strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True)
        (day_dir / "task_160000_trivial.json").write_text(json.dumps({
            "task": "Hi", "outcome": "Hello!", "success": True,
            "tool_calls": 0, "duration_seconds": 1, "steps": 1,
        }))
        report = await updater.run()
        assert len(report.extracted) == 0

    @pytest.mark.asyncio
    async def test_stored_file_has_valid_frontmatter(self, store, experience_dir):
        """Files written by store.add() must have valid YAML frontmatter."""
        import yaml
        await store.add(
            name="format-test",
            content="## When to Use\n- Testing format\n\n## Steps\n1. Validate",
            description="Test frontmatter format",
            tags=["test", "format"],
        )
        md_file = experience_dir / "format-test.md"
        assert md_file.exists()
        raw = md_file.read_text(encoding="utf-8")

        # Must start with ---
        assert raw.startswith("---"), "File must start with YAML frontmatter delimiter"

        # Parse frontmatter
        end = raw.find("\n---", 3)
        assert end > 0, "Must have closing --- for frontmatter"
        yaml_block = raw[3:end].strip()
        fm = yaml.safe_load(yaml_block)
        assert isinstance(fm, dict), "Frontmatter must be a valid YAML dict"

        # Required fields
        assert "name" in fm, "Frontmatter missing 'name'"
        assert "description" in fm, "Frontmatter missing 'description'"
        assert "tags" in fm, "Frontmatter missing 'tags'"
        assert "version" in fm, "Frontmatter missing 'version'"
        assert "created_at" in fm, "Frontmatter missing 'created_at'"
        assert "updated_at" in fm, "Frontmatter missing 'updated_at'"
        assert isinstance(fm["tags"], list), "Tags must be a list"
        assert fm["version"] == 1, "Initial version must be 1"

        # Body must have required sections
        body = raw[end + 4:].strip()
        assert "## When to Use" in body, "Body missing '## When to Use'"
        assert "## Steps" in body, "Body missing '## Steps'"

    @pytest.mark.asyncio
    async def test_merge_preserves_frontmatter(self, store, llm_client, log_dir):
        """Merge must preserve frontmatter and have valid structure."""
        from copanion.memory.experience.updater import ExperienceUpdateSubagent

        await store.add(
            name="merge-format-test",
            content="## When to Use\n- Original scenario\n\n## Steps\n1. Original step",
            description="Test merge format",
            tags=["test"],
        )
        original = await store.get("merge-format-test")
        assert original.version == 1

        # Create an updater and trigger merge via dedup
        updater = ExperienceUpdateSubagent(
            experience_store=store, llm_client=llm_client,
            log_dir=log_dir, dedup_threshold=0.0,  # force everything to match
        )

        # This should find the existing experience and merge
        await updater._merge_experience("merge-format-test", "## New pitfall\n- Don't forget X")

        merged = await store.get("merge-format-test")
        assert merged is not None
        assert merged.version == 2, "Version should bump after merge"

        # Verify the merged file has valid structure
        import yaml
        raw = merged.content
        assert raw.startswith("---"), "Merged file must start with ---"
        end = raw.find("\n---", 3)
        assert end > 0, "Merged file must have closing ---"
        fm = yaml.safe_load(raw[3:end].strip())
        assert fm["name"] == "merge-format-test"
        assert fm["version"] == 2

    @pytest.mark.asyncio
    async def test_extraction_strips_leading_prose(self, store, experience_dir):
        """If LLM adds leading text before JSON, the updater strips it."""
        from copanion.memory.experience.updater import ExperienceUpdateSubagent

        # Mock LLM that returns JSON with leading prose
        class ProseyLLM:
            async def call(self, system_prompt="", messages=None, **kwargs):
                return {"content": (
                    "Here are the extracted experiences:\n"
                    '[{"name": "stripped-test", "description": "Test stripping", '
                    '"tags": ["test"], "content": "## When to Use\\n- Test\\n\\n## Steps\\n1. Do it"}]'
                )}

        updater = ExperienceUpdateSubagent(
            experience_store=store, llm_client=ProseyLLM(),
            log_dir=experience_dir.parent / "agent-logs",
            min_tool_calls=1, min_duration=1,
        )
        candidates = await updater._extract_experiences_batch([{
            "task": "test", "outcome": "ok", "success": True,
            "tool_calls": 5, "duration_seconds": 60, "tools_used": ["shell_exec"],
        }])
        assert len(candidates) >= 1
        assert candidates[0]["name"] == "stripped-test"

    @pytest.mark.asyncio
    async def test_merge_strips_leading_prose(self, store):
        """If LLM adds leading text before ---, the updater strips it."""
        from copanion.memory.experience.updater import ExperienceUpdateSubagent

        await store.add(
            name="prose-merge-test",
            content="## When to Use\n- Test\n\n## Steps\n1. Step",
            description="Test",
            tags=["test"],
        )

        class ProseyMergeLLM:
            async def call(self, system_prompt="", messages=None, **kwargs):
                return {"content": (
                    "Sure, here is the merged document:\n"
                    "---\nname: prose-merge-test\n"
                    "description: Test\ntags:\n- test\n"
                    "created_at: '2026-01-01T00:00:00+00:00'\n"
                    "updated_at: '2026-01-01T00:00:00+00:00'\n"
                    "version: 1\n---\n\n"
                    "## When to Use\n- Test merged\n\n"
                    "## Steps\n1. Step merged\n"
                )}

        updater = ExperienceUpdateSubagent(
            experience_store=store, llm_client=ProseyMergeLLM(),
            log_dir=store.experience_dir.parent / "agent-logs",
        )
        await updater._merge_experience("prose-merge-test", "## New insight\n- Something")
        merged = await store.get("prose-merge-test")
        assert merged is not None
        assert merged.version == 2
        assert merged.content.startswith("---"), \
            f"Merged content should start with ---, got: {merged.content[:50]}"


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
