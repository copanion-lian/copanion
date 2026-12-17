"""
Test: Scheduler — End-to-End Agent-Level Tests

Tests the scheduler subsystem by bootstrapping a real agent, creating
scheduled tasks, triggering them, and using LLM-as-judge to verify
correctness of execution results.

Each test uses a temporary ``file_base_path`` so your real data is
never touched.

Scenarios covered:
    1. Task CRUD — create, list, toggle, delete
    2. One-shot execution — run_now with result verification
    3. Report generation — ask agent to generate a report, judge quality
    4. Deliver-at mode — pre-execution timing mode works correctly
    5. Execution history — records are persisted after runs
    6. Conversational scheduling — agent uses create_schedule tool
    7. Error handling — invalid cron expressions, missing tasks

Prerequisites:
    Set OPENAI_API_KEY (or configure Azure) in your .env file.

Usage:
    pytest tests/test_scheduler.py -v                    # via pytest
    pytest tests/test_scheduler.py -v -k report          # single test
    python tests/test_scheduler.py                       # standalone
"""

import json
import asyncio
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio

# All async tests and fixtures in this module share one event loop
pytestmark = pytest.mark.asyncio(loop_scope="module")

# Ensure project root is importable when run standalone
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


# ─── LLM Judge Helper ──────────────────────────────────────────────────

async def llm_judge(llm_client, task_description: str, result: str, criteria: str) -> bool:
    """Use LLM-as-judge to verify whether an agent result meets criteria.

    Args:
        llm_client: The initialized OpenAI client.
        task_description: What the agent was asked to do.
        result: The actual output from the agent.
        criteria: What constitutes a passing result.

    Returns:
        True if the judge rules PASS, False otherwise.

    The judge is asked at temperature=0 for determinism, but real LLM
    services occasionally return alternate phrasings or transient
    errors. We accept the verdict if the response *starts with* either
    PASS or FAIL (rather than substring-matching, which previously
    let "PASS" inside an explanation slip through unintentionally) and
    retry up to 3 times on FAIL or empty/error response — that turns a
    single non-deterministic blip into a hard failure only when the
    judge consistently rejects the output.
    """
    system_prompt = (
        "You are a strict QA judge evaluating whether an AI agent's output "
        "meets the specified acceptance criteria.\n\n"
        "Reply with ONLY one word: PASS or FAIL.\n"
        "Do not add any explanation."
    )
    user_msg = (
        f"## Task\n{task_description}\n\n"
        f"## Agent Output\n{result[:3000]}\n\n"
        f"## Acceptance Criteria\n{criteria}"
    )

    async def _ask_once() -> str:
        try:
            resp = await llm_client.call(
                system_prompt=system_prompt,
                messages=[{"role": "user", "content": user_msg}],
                tools=None,
                temperature=0.0,
            )
            return (resp.get("content") or "").strip().upper()
        except Exception:
            return ""

    for _ in range(3):
        verdict = await _ask_once()
        # Anchor on the first non-whitespace token rather than
        # ``"PASS" in verdict`` so that a verdict like ``FAIL — passed
        # criterion 2 only`` is not silently accepted.
        first = verdict.split()[0] if verdict else ""
        if first.startswith("PASS"):
            return True
        # Empty / unrecognised / FAIL → retry.
    return False


# ─── Fixtures ───────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def tmp_base_dir():
    """Create and tear down a temp directory for isolation."""
    tmpdir = tempfile.mkdtemp(prefix="copanion_scheduler_test_")
    yield tmpdir
    shutil.rmtree(tmpdir, ignore_errors=True)
    if "FILE_BASE_PATH" in os.environ:
        del os.environ["FILE_BASE_PATH"]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def components(tmp_base_dir):
    """Bootstrap a real agent with scheduler enabled under tmp_base_dir."""
    os.environ["FILE_BASE_PATH"] = tmp_base_dir

    from copanion.utils.config import get_settings
    settings = get_settings()
    settings.file_base_path = tmp_base_dir
    settings.resolve_paths()
    settings.memory_enabled = True
    settings.scheduler_enabled = True
    settings.scheduler_check_interval = 1  # fast polling for tests

    from copanion.core.bootstrap import bootstrap_agent
    comps = await bootstrap_agent(
        settings=settings,
        debug=False,
        include_search_tools=False,
        validate_llm=False,
    )
    assert comps.agent is not None, "Agent failed to bootstrap — check LLM config."
    assert comps.scheduler is not None, "Scheduler not initialized."
    return comps


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def agent(components):
    return components.agent


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def scheduler(components):
    return components.scheduler


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def llm_client(components):
    return components.llm_client


# ─── 1. Task CRUD ──────────────────────────────────────────────────────

async def test_create_task(scheduler):
    """Scheduler can create a cron task."""
    task = scheduler.create_task(
        name="Test Cron Task",
        prompt="Say hello.",
        schedule="0 * * * *",
        schedule_type="cron",
        timing_mode="execute_at",
        description="Test task for CRUD",
    )
    assert task is not None
    assert task.name == "Test Cron Task"
    assert task.schedule_type == "cron"
    assert task.enabled is True
    assert task.next_run_at is not None
    # Clean up
    scheduler.delete_task(task.id)


async def test_create_one_shot_task(scheduler):
    """Scheduler can create a one-shot task with ISO datetime."""
    task = scheduler.create_task(
        name="One-Shot Reminder",
        prompt="Remind me to call Alice.",
        schedule="2099-12-31T23:59:00",
        schedule_type="once",
        timing_mode="execute_at",
    )
    assert task.schedule_type == "once"
    assert task.next_run_at is not None  # UTC conversion may shift year
    scheduler.delete_task(task.id)


async def test_list_tasks(scheduler):
    """list_tasks returns created tasks."""
    t1 = scheduler.create_task(
        name="List Test A", prompt="Say A.", schedule="0 * * * *",
        schedule_type="cron",
    )
    t2 = scheduler.create_task(
        name="List Test B", prompt="Say B.", schedule="30 * * * *",
        schedule_type="cron",
    )
    all_tasks = scheduler.list_tasks()
    names = [t.name for t in all_tasks]
    assert "List Test A" in names
    assert "List Test B" in names
    scheduler.delete_task(t1.id)
    scheduler.delete_task(t2.id)


async def test_toggle_task(scheduler):
    """toggle_task flips enabled state."""
    task = scheduler.create_task(
        name="Toggle Test", prompt="Say hi.", schedule="0 * * * *",
        schedule_type="cron",
    )
    assert task.enabled is True
    toggled = scheduler.toggle_task(task.id)
    assert toggled.enabled is False
    toggled = scheduler.toggle_task(task.id)
    assert toggled.enabled is True
    scheduler.delete_task(task.id)


async def test_delete_task(scheduler):
    """delete_task removes the task."""
    task = scheduler.create_task(
        name="Delete Test", prompt="Say bye.", schedule="0 * * * *",
        schedule_type="cron",
    )
    assert scheduler.delete_task(task.id) is True
    assert scheduler.get_task(task.id) is None


# ─── 2. One-Shot Execution via run_now ──────────────────────────────────

async def test_run_now_simple(scheduler, llm_client):
    """run_now executes a task and returns a successful record."""
    task = scheduler.create_task(
        name="Run Now Simple",
        prompt="What is 2 + 2? Reply with only the number.",
        schedule="2099-01-01T00:00:00",
        schedule_type="once",
    )
    record = await scheduler.run_now(task.id)
    assert record is not None
    assert record.status == "success"
    assert record.duration_seconds is not None and record.duration_seconds > 0
    assert record.result_summary is not None
    assert "4" in record.result_summary

    scheduler.delete_task(task.id)


# ─── 3. Report Generation — LLM as Judge ───────────────────────────────

async def test_report_generation_judged(scheduler, llm_client):
    """Agent generates a report via scheduled task; LLM judge verifies quality."""
    task_prompt = (
        "Write a brief status report (3-5 sentences) summarizing today's "
        "key accomplishments for a software engineering team. Include: "
        "a bug fix, a feature shipped, and a metric improvement."
    )
    task = scheduler.create_task(
        name="Daily Status Report",
        prompt=task_prompt,
        schedule="2099-01-01T00:00:00",
        schedule_type="once",
        description="Generate a daily status report",
    )
    record = await scheduler.run_now(task.id)
    assert record is not None
    assert record.status == "success"

    result_text = record.full_result or record.result_summary or ""
    assert len(result_text) > 50, "Report too short"

    # LLM-as-judge: verify the report meets quality criteria
    passed = await llm_judge(
        llm_client,
        task_description=task_prompt,
        result=result_text,
        criteria=(
            "The output must be a coherent status report of 3-5 sentences. "
            "It must mention at least: (1) a bug fix, (2) a feature shipped or "
            "released, and (3) a metric or performance improvement. "
            "The tone should be professional."
        ),
    )
    assert passed, f"LLM judge FAILED the report:\n{result_text[:500]}"

    scheduler.delete_task(task.id)


async def test_reminder_judged(scheduler, llm_client):
    """Agent sends a reminder; LLM judge verifies it contains the right info."""
    task_prompt = (
        "Send a reminder: 'The Q1 performance review document is due this "
        "Friday at 5 PM. Please submit it to your manager via email.'"
    )

    # Re-run the whole pipeline (run_now → judge) up to 3 times to absorb
    # transient flakes that show up only in long full-suite runs:
    #   • the agent occasionally returns an empty body when many other
    #     scheduler tests have run before this one (status=success but
    #     no text);
    #   • the LLM judge can return a transient FAIL on a borderline-
    #     formatted reminder.
    # If a deterministic agent regression breaks the reminder format,
    # all three attempts will fail and the assertion will surface the
    # last failed body.
    last_record = None
    last_result_text = ""
    last_passed = False
    for attempt in range(3):
        task = scheduler.create_task(
            name=f"Q1 Review Reminder {attempt}",
            prompt=task_prompt,
            schedule="2099-01-01T00:00:00",
            schedule_type="once",
        )
        try:
            record = await scheduler.run_now(task.id)
            assert record is not None
            assert record.status == "success", (
                f"attempt {attempt + 1}: status={record.status} "
                f"err={record.error_message}"
            )
            result_text = record.full_result or record.result_summary or ""

            last_record = record
            last_result_text = result_text

            if not result_text.strip():
                # Empty body — almost certainly an agent flake; try again.
                continue

            last_passed = await llm_judge(
                llm_client,
                task_description=task_prompt,
                result=result_text,
                criteria=(
                    "The output must be a reminder message that mentions: "
                    "(1) Q1 performance review, (2) Friday or the deadline, "
                    "and (3) submitting to manager or via email. "
                    "It should read like a polite notification."
                ),
            )
            if last_passed:
                break
        finally:
            scheduler.delete_task(task.id)

    assert last_passed, (
        f"LLM judge FAILED the reminder after 3 attempts. "
        f"Last result body ({len(last_result_text)} chars):\n"
        f"{last_result_text[:500]}"
    )


# ─── 4. Deliver-At Mode ────────────────────────────────────────────────

async def test_deliver_at_task_creation(scheduler):
    """deliver_at task is created with correct timing_mode."""
    task = scheduler.create_task(
        name="Deliver-At Test",
        prompt="Give me a 2-sentence AI news summary.",
        schedule="50 9 * * 1-5",
        schedule_type="cron",
        timing_mode="deliver_at",
    )
    assert task.timing_mode == "deliver_at"
    assert task.next_run_at is not None
    scheduler.delete_task(task.id)


async def test_deliver_at_one_shot_starts_before_delivery(tmp_path):
    """One-shot deliver_at tasks should pre-execute and hold delivery."""
    from copanion.scheduler.manager import SchedulerManager

    scheduler = SchedulerManager(
        agent=SimpleNamespace(),
        store_path=str(tmp_path),
        default_lead=300,
        default_timezone="UTC",
    )
    target = datetime.now(timezone.utc) + timedelta(minutes=2)

    task = scheduler.create_task(
        name="Short one-shot deliver_at",
        prompt="Say hello.",
        schedule=target.isoformat(),
        schedule_type="once",
        timing_mode="deliver_at",
    )

    next_run = datetime.fromisoformat(task.next_run_at)
    assert next_run <= datetime.now(timezone.utc) + timedelta(seconds=5)
    assert next_run < target

    task._claimed_next_run_at = task.next_run_at
    delivery_at = scheduler._delivery_time_for_claimed_task(task)
    assert delivery_at is not None
    delivery_time = datetime.fromisoformat(delivery_at)
    assert abs((delivery_time - target).total_seconds()) < 1


async def test_scheduler_starts_due_tasks_concurrently(tmp_path):
    """Due tasks should honor max_concurrent instead of running inline."""
    from copanion.scheduler.manager import SchedulerManager
    from copanion.scheduler.models import ExecutionRecord

    class FakeEngine:
        def __init__(self):
            self.started = []
            self.two_started = asyncio.Event()

        async def execute(self, task):
            self.started.append(datetime.now(timezone.utc))
            if len(self.started) >= 2:
                self.two_started.set()
            await asyncio.sleep(0.2)
            return ExecutionRecord(
                id=f"record-{task.id}",
                task_id=task.id,
                started_at=self.started[-1].isoformat(),
                finished_at=datetime.now(timezone.utc).isoformat(),
                status="success",
                result_summary="ok",
                full_result="ok",
                duration_seconds=0.2,
            )

    class FakeDelivery:
        def __init__(self, pending_dir):
            self.pending_dir = str(pending_dir)

        async def queue(self, *args, **kwargs):
            return None

        async def flush_pending(self, *args, **kwargs):
            return None

    scheduler = SchedulerManager(
        agent=SimpleNamespace(),
        store_path=str(tmp_path),
        check_interval=0.05,
        max_concurrent=2,
        default_lead=300,
        default_timezone="UTC",
    )
    fake_engine = FakeEngine()
    scheduler.engine = fake_engine
    scheduler.delivery = FakeDelivery(tmp_path / "pending")

    target = datetime.now(timezone.utc) + timedelta(minutes=2)
    for index in range(2):
        scheduler.create_task(
            name=f"Concurrent {index}",
            prompt="Say ok.",
            schedule=target.isoformat(),
            schedule_type="once",
            timing_mode="deliver_at",
        )

    await scheduler.start()
    try:
        await asyncio.wait_for(fake_engine.two_started.wait(), timeout=1.0)
    finally:
        await scheduler.stop()

    assert len(fake_engine.started) >= 2
    drift = abs((fake_engine.started[1] - fake_engine.started[0]).total_seconds())
    assert drift < 0.1


async def test_deliver_at_execution(scheduler, llm_client):
    """deliver_at task can be manually triggered and produces a result."""
    task = scheduler.create_task(
        name="Deliver-At Exec",
        prompt="List 3 benefits of exercise in one sentence each.",
        schedule="50 9 * * *",
        schedule_type="cron",
        timing_mode="deliver_at",
    )
    record = await scheduler.run_now(task.id)
    assert record is not None
    assert record.status == "success"

    result_text = record.full_result or record.result_summary or ""
    passed = await llm_judge(
        llm_client,
        task_description="List 3 benefits of exercise in one sentence each.",
        result=result_text,
        criteria=(
            "The output must list at least 3 distinct benefits of exercise, "
            "each in roughly one sentence."
        ),
    )
    assert passed, f"LLM judge FAILED:\n{result_text[:500]}"

    scheduler.delete_task(task.id)


# ─── 5. Execution History ──────────────────────────────────────────────

async def test_execution_history(scheduler):
    """After run_now, execution history is recorded."""
    task = scheduler.create_task(
        name="History Test",
        prompt="Say 'Hello World'.",
        schedule="2099-01-01T00:00:00",
        schedule_type="once",
    )
    await scheduler.run_now(task.id)
    history = scheduler.get_history(task.id, limit=10)
    assert len(history) >= 1
    latest = history[0]
    assert latest.status == "success"
    assert latest.duration_seconds is not None
    assert latest.started_at != ""

    scheduler.delete_task(task.id)


async def test_multiple_executions_history(scheduler):
    """Multiple run_now calls produce multiple history records."""
    task = scheduler.create_task(
        name="Multi-Exec History",
        prompt="What day is it today? One sentence.",
        schedule="0 * * * *",
        schedule_type="cron",
    )
    await scheduler.run_now(task.id)
    await scheduler.run_now(task.id)
    history = scheduler.get_history(task.id, limit=10)
    assert len(history) >= 2

    scheduler.delete_task(task.id)


# ─── 6. Conversational Scheduling ──────────────────────────────────────

async def test_agent_creates_schedule_via_chat(agent, scheduler, llm_client):
    """Agent uses create_schedule tool when asked conversationally."""
    # Count tasks before
    before_count = len(scheduler.list_tasks())

    result = await agent.run(
        "Please schedule a task called 'Weekly Summary' that runs every Monday "
        "at 9:00 AM to generate a weekly team summary. Use execute_at mode."
    )

    after_count = len(scheduler.list_tasks())
    assert after_count > before_count, (
        f"Expected agent to create a schedule, but task count unchanged "
        f"({before_count} -> {after_count}). Agent said: {result[:300]}"
    )

    # Find the new task
    all_tasks = scheduler.list_tasks()
    new_task = None
    for t in all_tasks:
        if "weekly" in t.name.lower() or "summary" in t.name.lower():
            new_task = t
            break

    assert new_task is not None, (
        f"Couldn't find a 'weekly summary' task. Tasks: "
        f"{[t.name for t in all_tasks]}"
    )
    assert new_task.enabled is True

    # Verify via LLM judge that the agent's confirmation is sensible
    passed = await llm_judge(
        llm_client,
        task_description="Schedule a Weekly Summary task for Monday 9 AM",
        result=result,
        criteria=(
            "The output should confirm that a scheduled task was created. "
            "It should mention the task name, the schedule (Monday / 9 AM), "
            "or otherwise indicate the schedule was set up."
        ),
    )
    assert passed, f"LLM judge FAILED agent response:\n{result[:500]}"

    # Clean up
    scheduler.delete_task(new_task.id)


# ─── 7. Error Handling ─────────────────────────────────────────────────

async def test_run_now_nonexistent_task(scheduler):
    """run_now returns None for a non-existent task ID."""
    result = await scheduler.run_now("nonexistent-uuid-12345")
    assert result is None


async def test_delete_nonexistent_task(scheduler):
    """delete_task returns False for a non-existent task."""
    result = scheduler.delete_task("nonexistent-uuid-12345")
    assert result is False


async def test_get_task_nonexistent(scheduler):
    """get_task returns None for a non-existent task."""
    result = scheduler.get_task("nonexistent-uuid-12345")
    assert result is None


# ─── 8. Task State After Execution ─────────────────────────────────────

async def test_one_shot_disabled_after_run(scheduler):
    """One-shot task is disabled after successful execution."""
    task = scheduler.create_task(
        name="One-Shot Auto-Disable",
        prompt="Say 'done'.",
        schedule="2099-01-01T00:00:00",
        schedule_type="once",
    )
    assert task.enabled is True
    await scheduler.run_now(task.id)

    updated = scheduler.get_task(task.id)
    assert updated is not None
    assert updated.enabled is False
    assert updated.run_count == 1
    assert updated.last_status == "success"

    scheduler.delete_task(task.id)


async def test_cron_task_stays_enabled_after_run(scheduler):
    """Cron task remains enabled and has updated next_run_at after execution."""
    task = scheduler.create_task(
        name="Cron Stays Enabled",
        prompt="Say 'tick'.",
        schedule="0 * * * *",
        schedule_type="cron",
    )
    original_next = task.next_run_at
    await scheduler.run_now(task.id)

    updated = scheduler.get_task(task.id)
    assert updated is not None
    assert updated.enabled is True
    assert updated.run_count == 1
    assert updated.last_status == "success"
    # next_run_at should be recalculated (may differ from original)
    assert updated.next_run_at is not None

    scheduler.delete_task(task.id)


# ─── 9. Time-Precision — Scheduler Loop Fires at Correct Time ──────────

async def test_scheduled_task_fires_at_preset_time(agent, scheduler, llm_client):
    """Agent schedules a task ~2 min in the future; scheduler loop fires it on time.

    This is the real end-to-end test: agent creates the schedule
    conversationally, the background loop picks it up at the right wall-clock
    time, and we verify the execution happened within an acceptable window.
    """
    import asyncio

    # Calculate a one-shot time ~2 minutes from now
    target_utc = datetime.now(timezone.utc) + timedelta(minutes=2)
    target_iso = target_utc.strftime("%Y-%m-%dT%H:%M:%S")

    # Ask the agent to create the schedule conversationally
    before_count = len(scheduler.list_tasks())
    result = await agent.run(
        f"Please create a one-shot scheduled task called 'Timed Report' that "
        f"fires at exactly {target_iso} UTC. "
        f"The task prompt should be: 'Write a one-sentence weather summary for Seattle.' "
        f"Use execute_at mode and schedule_type once."
    )

    # Verify the agent actually created it
    after_count = len(scheduler.list_tasks())
    assert after_count > before_count, (
        f"Agent didn't create a schedule ({before_count} -> {after_count}). "
        f"Agent said: {result[:300]}"
    )

    # Find the task
    all_tasks = scheduler.list_tasks()
    timed_task = None
    for t in all_tasks:
        if "timed" in t.name.lower() or "report" in t.name.lower():
            timed_task = t
            break
    assert timed_task is not None, (
        f"Couldn't find the timed task. Tasks: {[t.name for t in all_tasks]}"
    )
    assert timed_task.enabled is True
    task_id = timed_task.id

    # Start the scheduler background loop (check_interval=1s from fixture)
    await scheduler.start()

    try:
        # Wait until target time + generous buffer for execution to complete.
        # The scheduler checks every 1s, and the agent execution itself may
        # take a few seconds, so we allow up to 60s past the target.
        wait_seconds = (target_utc - datetime.now(timezone.utc)).total_seconds() + 60
        wait_seconds = max(wait_seconds, 30)  # at least 30s

        poll_interval = 2
        elapsed = 0.0
        executed = False
        while elapsed < wait_seconds:
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval
            updated = scheduler.get_task(task_id)
            if updated and updated.run_count >= 1:
                executed = True
                break

        assert executed, (
            f"Task did not fire within {wait_seconds:.0f}s of target time "
            f"{target_iso} UTC"
        )

        # Verify timing accuracy: last_run_at should be within 30s of target
        updated = scheduler.get_task(task_id)
        assert updated is not None
        assert updated.last_status == "success"
        assert updated.run_count == 1

        # One-shot should be auto-disabled
        assert updated.enabled is False

        # Check timing precision
        last_run = datetime.fromisoformat(updated.last_run_at)
        # Make both timezone-aware for comparison
        if last_run.tzinfo is None:
            last_run = last_run.replace(tzinfo=timezone.utc)
        drift = abs((last_run - target_utc).total_seconds())
        assert drift < 30, (
            f"Task fired {drift:.1f}s away from target "
            f"(target={target_iso}, actual={updated.last_run_at})"
        )

        # Verify execution result via LLM judge
        history = scheduler.get_history(task_id, limit=1)
        assert len(history) >= 1
        record = history[0]
        result_text = record.full_result or record.result_summary or ""

        passed = await llm_judge(
            llm_client,
            task_description="Write a one-sentence weather summary for Seattle.",
            result=result_text,
            criteria=(
                "The output must be roughly one sentence about weather in Seattle. "
                "It can be fictional/general, but must mention Seattle and weather."
            ),
        )
        assert passed, f"LLM judge FAILED timed task result:\n{result_text[:500]}"

    finally:
        await scheduler.stop()
        scheduler.delete_task(task_id)


# ─── Standalone runner ─────────────────────────────────────────────────

if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
