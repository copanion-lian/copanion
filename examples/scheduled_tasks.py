"""
Example: Scheduled Tasks / Proactive Agent

This example demonstrates the scheduler's proactivity capabilities:
1. Creating recurring and one-shot scheduled tasks
2. Two timing modes: execute_at vs deliver_at
3. Listing, toggling, and inspecting task history
4. Running the scheduler loop so tasks fire automatically

Prerequisites:
    pip install croniter tzlocal aiohttp
    Set OPENAI_API_KEY in your environment or .env file

Usage:
    # Quick demo — creates schedules, triggers one manually, shows history
    python examples/scheduled_tasks.py

    # Or start the API server with scheduler enabled:
    SCHEDULER_ENABLED=true python -m copanion.main --api

    # Or run the scheduler standalone (no API server):
    SCHEDULER_ENABLED=true python -m copanion.main --scheduler

API endpoints (when running with --api and SCHEDULER_ENABLED=true):
    GET    /schedules              — list all tasks
    POST   /schedules              — create a task
    GET    /schedules/{id}         — get a task
    PUT    /schedules/{id}         — update a task
    DELETE /schedules/{id}         — delete a task
    POST   /schedules/{id}/toggle  — enable/disable
    GET    /schedules/{id}/history — execution history
    POST   /schedules/{id}/run     — trigger immediately
    GET    /notifications          — undelivered results (mailbox)
    POST   /notifications/{id}/ack — acknowledge a notification
"""

import asyncio
import os
import shutil
import sys

# Add project root to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from copanion.core.bootstrap import bootstrap_agent
from copanion.utils.config import get_settings


async def demo_scheduler():
    """Demonstrate scheduler capabilities without running the background loop."""

    print("=" * 70)
    print("  Scheduled Tasks — Proactive Agent Demo")
    print("=" * 70)

    # ── 1. Bootstrap the agent with scheduler enabled ────────────────
    print("\n[1] Bootstrapping agent with scheduler enabled...")
    settings = get_settings()
    settings.scheduler_enabled = True
    settings.scheduler_store_path = "./scheduler_store_demo"  # isolated demo dir

    components = await bootstrap_agent(
        settings=settings,
        debug=False,
        include_search_tools=True,
        validate_llm=True,
    )

    if not components.agent:
        print("ERROR: Agent not initialized — check LLM configuration.")
        return
    if not components.scheduler:
        print("ERROR: Scheduler not initialized.")
        return

    scheduler = components.scheduler
    print(f"    Agent ready with {len(components.agent.tools)} tools")
    print(f"    Scheduler tools registered: create_schedule, list_schedules, "
          "delete_schedule, get_schedule_history, toggle_schedule")

    # ── 2. Create a recurring task (execute_at mode) ─────────────────
    print("\n[2] Creating a recurring task (execute_at) ...")
    task1 = scheduler.create_task(
        name="Hourly Time Check",
        prompt="What is the current date and time? Reply in one sentence.",
        schedule="42 * * * *",          # every hour at :42
        schedule_type="cron",
        timing_mode="execute_at",
        description="Quick demo: report the time every hour",
    )
    print(f"    Created: {task1.name}")
    print(f"    ID:       {task1.id}")
    print(f"    Schedule: Every hour at :42 ({task1.get_timezone()})")
    print(f"    Mode:     {task1.timing_mode}")
    print(f"    Next run: {task1.next_run_at}")

    # ── 3. Create a deliver_at task ──────────────────────────────────
    print("\n[3] Creating a deliver_at task ...")
    task2 = scheduler.create_task(
        name="Morning News Brief",
        prompt="Give me a 3-sentence summary of today's top AI news.",
        schedule="50 11 * * 1-5",        # weekdays at 11:50 AM
        schedule_type="cron",
        timing_mode="deliver_at",
        description="Weekday morning AI news digest — results delivered at 11:50 AM",
    )
    print(f"    Created: {task2.name}")
    print(f"    ID:       {task2.id}")
    print(f"    Schedule: Weekdays at 11:50 ({task2.get_timezone()})")
    print(f"    Mode:     {task2.timing_mode} (pre-execution adapts after first run)")
    print(f"    Next run: {task2.next_run_at}")

    # ── 4. Create a one-shot task ────────────────────────────────────
    print("\n[4] Creating a one-shot task ...")
    task3 = scheduler.create_task(
        name="Reminder",
        prompt="Remind me: 'Review the Q1 report and send comments to me.'",
        schedule="2026-02-26T11:45:00",
        schedule_type="once",
        timing_mode="execute_at",
        description="One-time reminder",
    )
    print(f"    Created: {task3.name}")
    print(f"    Type:     one-shot")
    print(f"    Fire at:  {task3.next_run_at}")

    # ── 5. List all tasks ────────────────────────────────────────────
    print("\n[5] Listing all scheduled tasks ...")
    all_tasks = scheduler.list_tasks()
    for t in all_tasks:
        status = "enabled" if t.enabled else "disabled"
        print(f"    • {t.name:25s}  [{status}]  runs: {t.run_count}  "
              f"mode: {t.timing_mode}")

    # ── 6. Toggle a task off and on ──────────────────────────────────
    print(f"\n[6] Toggling '{task1.name}' off ...")
    toggled = scheduler.toggle_task(task1.id)
    print(f"    Enabled: {toggled.enabled}")
    print(f"    Toggling back on ...")
    toggled = scheduler.toggle_task(task1.id)
    print(f"    Enabled: {toggled.enabled}")

    # ── 7. Manually trigger a task and show history ──────────────────
    print(f"\n[7] Manually triggering '{task1.name}' ...")
    print("    (This calls agent.run() — may take a few seconds)\n")
    record = await scheduler.run_now(task1.id)
    if record:
        print(f"    Status:   {record.status}")
        print(f"    Duration: {record.duration_seconds:.1f}s")
        print(f"    Result:   {(record.result_summary or '')[:200]}")
    else:
        print("    Task not found!")

    # ── 8. Show execution history ────────────────────────────────────
    print(f"\n[8] Execution history for '{task1.name}':")
    history = scheduler.get_history(task1.id, limit=5)
    if history:
        for h in history:
            print(f"    [{h.status:8s}]  {h.started_at}  "
                  f"duration={h.duration_seconds or 0:.1f}s")
    else:
        print("    (no history yet)")

    # ── 9. Check pending deliveries (mailbox) ────────────────────────
    print("\n[9] Checking mailbox (pending deliveries) ...")
    pending = scheduler.delivery.get_undelivered()
    if pending:
        for p in pending:
            print(f"    📬 {p.task_name}: {p.result[:100]}...")
    else:
        print("    (no pending deliveries)")

    # ── 10. Clean up demo data ───────────────────────────────────────
    print(f"\n[10] Cleaning up ...")
    scheduler.delete_task(task1.id)
    scheduler.delete_task(task2.id)
    scheduler.delete_task(task3.id)
    # Remove the demo store directory
    if os.path.exists("./scheduler_store_demo"):
        shutil.rmtree("./scheduler_store_demo")
    print("    Demo data removed.")

    print("\n" + "=" * 70)
    print("  Demo complete!")
    print()
    print("  To run the scheduler continuously:")
    print("    SCHEDULER_ENABLED=true python -m copanion.main --api")
    print()
    print("  The agent can also create schedules conversationally:")
    print('    User: "Send me a summary of top AI news at 10am every morning"')
    print("    → Agent uses create_schedule tool with timing_mode=deliver_at")
    print("=" * 70)


if __name__ == "__main__":
    asyncio.run(demo_scheduler())
