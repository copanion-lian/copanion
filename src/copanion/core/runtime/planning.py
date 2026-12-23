"""Durable task-plan runtime helpers."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from loguru import logger

from copanion.core.plan import TaskPlan
from copanion.core.session_runtime import (
    clear_session_active_plan,
    delete_task_plan_payload,
    load_task_plan_payload,
    refresh_task_plan_status,
    save_task_plan_payload,
)


def public_plan(plan: TaskPlan) -> dict[str, Any]:
    """The parts of a plan a viewer sees; evidence is left out."""
    payload = plan.to_dict()
    return {
        "goal": payload.get("goal"),
        "time_strategy": payload.get("time_strategy"),
        "steps": [
            {
                key: step.get(key)
                for key in ("id", "description", "status", "result", "blocked_reason")
                if step.get(key) is not None
            }
            for step in payload["steps"]
        ],
    }


class AgentPlanRuntime:
    """Persist and hydrate the live task plan for an Agent-compatible runtime.

    Planning state is still stored on ``Agent`` for compatibility, but all disk
    synchronization now lives here. That gives loop/lifecycle code a small
    runtime object for durable task plans and keeps session-workspace persistence
    out of strategy bodies.
    """

    def __init__(self, agent: Any) -> None:
        self.agent = agent

    def set_current_plan(self, plan: Optional[TaskPlan]) -> None:
        """Replace the active plan and immediately persist it when possible."""

        agent = self.agent
        agent._current_plan = plan
        agent._durable_plan_reconcile_pending = False
        agent._durable_plan_loaded_path = None
        self.sync_current_plan_to_disk()

    def clear_current_plan(
        self,
        *,
        delete_disk: bool = False,
        clear_status: bool = True,
    ) -> None:
        """Clear in-memory and optionally persisted plan state.

        ``delete_disk`` removes the plan payload for a task workspace. When
        false, ``clear_status`` only clears the session's active-plan pointer so
        a completed workspace can still retain its durable plan file.
        """

        agent = self.agent
        workspace_root = agent._plan_workspace_root()
        task_id = (
            getattr(agent._exec_ctx, "task_id", None)
            if agent._exec_ctx is not None
            else None
        )
        agent._current_plan = None
        agent._durable_plan_reconcile_pending = False
        agent._durable_plan_loaded_path = None
        agent._plan_before_run = None
        file_base = agent._plan_file_base_path()
        if not file_base:
            if delete_disk and workspace_root:
                try:
                    (Path(workspace_root) / "plan.json").unlink()
                except OSError:
                    pass
            return
        try:
            if delete_disk and workspace_root:
                delete_task_plan_payload(
                    file_base,
                    agent._session_id,
                    workspace_root,
                    task_id=task_id,
                )
            elif clear_status:
                clear_session_active_plan(file_base, agent._session_id)
        except Exception:
            logger.debug("Failed to clear persisted plan state", exc_info=True)

    def sync_current_plan_to_disk(self) -> None:
        """Write the current plan to the task workspace if one is active."""

        agent = self.agent
        plan = agent._current_plan
        if plan is None:
            return
        workspace_root = agent._plan_workspace_root()
        if not workspace_root:
            return
        task_id = (
            getattr(agent._exec_ctx, "task_id", None)
            if agent._exec_ctx is not None
            else None
        )
        task_slug = (
            getattr(agent._exec_ctx, "task_slug", None)
            if agent._exec_ctx is not None
            else None
        )
        payload = plan.to_dict()
        file_base = agent._plan_file_base_path()
        try:
            if file_base:
                save_task_plan_payload(
                    file_base,
                    agent._session_id,
                    workspace_root,
                    payload,
                    task_id=task_id,
                    task_slug=task_slug,
                )
            else:
                path = Path(workspace_root) / "plan.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(path.suffix + ".tmp")
                tmp.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "kind": "copanion_task_plan",
                            "session_id": agent._session_id,
                            "task_id": task_id,
                            "task_slug": task_slug,
                            "workspace_root": workspace_root,
                            "updated_at": datetime.now().isoformat(
                                timespec="seconds"
                            ),
                            "plan": payload,
                        },
                        ensure_ascii=False,
                        indent=2,
                        sort_keys=True,
                    ),
                    encoding="utf-8",
                )
                os.replace(tmp, path)
        except Exception:
            logger.debug("Failed to persist task plan", exc_info=True)

    def load_current_plan_from_disk(self) -> bool:
        """Hydrate a plan from the active task workspace.

        Returns ``True`` only when a valid plan was loaded and reconciled into
        the session status metadata. Invalid/missing payloads are treated as a
        cache miss rather than a hard runtime failure.
        """

        agent = self.agent
        if agent._current_plan is not None:
            return False
        workspace_root = agent._plan_workspace_root()
        if not workspace_root:
            return False
        payload = load_task_plan_payload(workspace_root)
        if not payload:
            return False
        raw_plan = payload.get("plan") if "plan" in payload else payload
        if not isinstance(raw_plan, dict):
            return False
        try:
            plan = TaskPlan.from_dict(raw_plan)
            agent._current_plan = plan
            agent._plan_before_run = (public_plan(plan), plan.finished_steps())
            plan_path = Path(workspace_root) / "plan.json"
            agent._durable_plan_reconcile_pending = True
            agent._durable_plan_loaded_path = str(plan_path)
            file_base = agent._plan_file_base_path()
            task_id = (
                getattr(agent._exec_ctx, "task_id", None)
                if agent._exec_ctx is not None
                else None
            )
            if file_base:
                refresh_task_plan_status(
                    file_base,
                    agent._session_id,
                    workspace_root,
                    raw_plan,
                    task_id=task_id,
                )
            logger.info(f"Loaded persisted task plan from {plan_path}")
            return True
        except Exception:
            logger.debug("Failed to load persisted task plan", exc_info=True)
            return False
