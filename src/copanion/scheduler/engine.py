"""Execution engine — runs scheduled tasks via agent.run()."""

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from copanion.scheduler.models import ExecutionRecord, ScheduledTask


def build_execution_prompt(task: ScheduledTask) -> str:
    """Build the prompt for a scheduled task execution.

    This is injected as a USER message — the same way any interactive
    user message enters the conversation.
    """
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(task.get_timezone())
    now = datetime.now(tz)

    prompt = f"[Scheduled Task: {task.name}]\n"
    prompt += f"Execution time: {now.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
    prompt += f"Timezone: {task.get_timezone()}\n"
    if task.description:
        prompt += f"Context: {task.description}\n"
    prompt += f"\n{task.prompt}"

    # Help the execution agent understand that its text output IS the
    # delivery mechanism — no need to send notifications or over-plan.
    prompt += (
        "\n\nEXECUTION NOTE: This is a scheduled task now being executed. "
        "Your text response will be delivered directly to the user as the "
        "notification or reminder. Produce the requested content concisely — "
        "do NOT create additional schedules or over-complicate with "
        "unnecessary tool calls."
    )

    return prompt


def update_duration_stats(task: ScheduledTask, actual_duration: float) -> None:
    """Update per-task duration statistics after execution.

    Uses exponential moving average: 70% history, 30% recent.
    """
    task.last_duration_seconds = actual_duration

    if task.avg_duration_seconds == 0:
        # First run — use actual duration as the baseline
        task.avg_duration_seconds = actual_duration
    else:
        # Exponential moving average
        task.avg_duration_seconds = (
            0.7 * task.avg_duration_seconds + 0.3 * actual_duration
        )


class ExecutionEngine:
    """Executes scheduled tasks via a temporary agent clone.

    Creates a **separate Agent instance** for each execution so that
    the interactive agent's context / state is never touched.  This
    avoids race conditions when a user is chatting via WebSocket while a
    scheduled task fires in the background.
    """

    def __init__(self, agent: Any):
        self.agent = agent

    def _create_execution_agent(self, timeout: int) -> Any:
        """Create a temporary Agent clone for isolated scheduled execution.

        The clone shares the main agent's MemoryManager so scheduled tasks
        benefit from long-term knowledge, similar-past-task recall, and
        episode storage — the same way channels, API, and CLI calls do.
        SchedulerManager bounds concurrency before calling into this engine.

        IMPORTANT: We create a **fresh** SkillExecutor for the clone so that
        any skill active in the main agent (e.g., auto-research) does NOT
        leak into scheduled task execution.  The fresh executor shares the
        same skill registry so skill auto-detection still works.
        """
        from copanion.core.agent import Agent
        from copanion.skills.executor import SkillExecutor

        # Create a fresh SkillExecutor with no active skill — prevents the
        # main agent's active skill from contaminating scheduled tasks.
        main_executor = self.agent.skill_executor
        fresh_executor = SkillExecutor(
            agent=None,  # Will be set after Agent creation
            registry=main_executor.registry if main_executor else None,
        )

        exec_agent = Agent(
            llm_client=self.agent.llm_client,
            tools=list(self.agent.tools.values()),
            max_steps=self.agent.max_steps,
            timeout=timeout,
            temperature=self.agent.temperature,
            debug=self.agent.debug,
            memory_manager=self.agent.memory_manager,
            log_dir=self.agent.log_dir,
            skill_executor=fresh_executor,
        )

        # Back-link the fresh executor to the execution agent
        fresh_executor.agent = exec_agent

        # Scheduled tasks are typically simple — cap reflections to avoid
        # over-working tasks like reminders (19 steps → 1-2 steps).
        exec_agent.max_reflections = 1

        # Carry over user preferences if available
        if hasattr(self.agent, '_user_preferences'):
            exec_agent._user_preferences = self.agent._user_preferences

        return exec_agent

    async def _create_execution_agent_async(self, timeout: int) -> Any:
        """Create the isolated scheduled runtime through RunFactory when available."""

        run_factory = getattr(self.agent, "_run_factory", None)
        if run_factory is not None and hasattr(run_factory, "create_child_runtime"):
            return await run_factory.create_child_runtime(
                kind="scheduler",
                timeout=timeout,
            )
        return self._create_execution_agent(timeout)

    async def execute(self, task: ScheduledTask) -> ExecutionRecord:
        """Execute a scheduled task.

        1. Create a temporary agent clone with fresh context
        2. Build execution prompt
        3. Call exec_agent.run(prompt)
        4. Record result and duration
        5. Update task duration stats

        Args:
            task: The scheduled task to execute

        Returns:
            ExecutionRecord with the result
        """
        record = ExecutionRecord(
            id=str(uuid.uuid4()),
            task_id=task.id,
            started_at=datetime.now(timezone.utc).isoformat(),
            status="running",
        )

        start_time = datetime.now(timezone.utc)
        exec_agent = await self._create_execution_agent_async(timeout=task.timeout)

        try:
            prompt = build_execution_prompt(task)
            logger.info(
                f"Executing scheduled task '{task.name}' (id={task.id})"
            )

            result = await asyncio.wait_for(
                exec_agent.run(prompt),
                timeout=task.timeout,
            )

            end_time = datetime.now(timezone.utc)
            duration = (end_time - start_time).total_seconds()

            record.finished_at = end_time.isoformat()
            record.status = "success"
            record.result_summary = (
                result[:500] if result else ""
            )
            # Store full result for delivery (not truncated)
            record.full_result = result or ""
            record.duration_seconds = duration

            # Capture tool call count from the execution agent
            record.tool_calls_count = len(exec_agent.context.action_history)

            # Update duration stats for deliver_at pre-execution
            update_duration_stats(task, duration)

            logger.info(
                f"Scheduled task '{task.name}' completed in {duration:.1f}s"
            )

        except asyncio.TimeoutError:
            end_time = datetime.now(timezone.utc)
            duration = (end_time - start_time).total_seconds()
            record.finished_at = end_time.isoformat()
            record.status = "timeout"
            record.error_message = f"Task timed out after {task.timeout}s"
            record.duration_seconds = duration
            logger.warning(
                f"Scheduled task '{task.name}' timed out after {task.timeout}s"
            )

        except Exception as e:
            end_time = datetime.now(timezone.utc)
            duration = (end_time - start_time).total_seconds()
            record.finished_at = end_time.isoformat()
            record.status = "error"
            record.error_message = str(e)
            record.duration_seconds = duration
            logger.error(
                f"Scheduled task '{task.name}' failed: {e}"
            )

        return record
