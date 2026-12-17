"""Internal sidecar runtime and publication state for generated progress cards."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from uuid import uuid4
from collections.abc import Callable
from typing import Any

from loguru import logger

from copanion.core.agent_types import build_subagent_config
from copanion.tools.progress.context import ResearchProgressSnapshotBuilder
from copanion.tools.progress.evidence import ReadProgressArtifactTool
from copanion.tools.progress.transport import (
    PublishProgressCardTool,
)

EventFactory = Callable[..., dict[str, Any]]


class ProgressSidecarService:
    """Run publication and action passes through a normal inherited-skills child."""

    def __init__(self, agent: Any) -> None:
        self._agent = agent

    async def _create_child(self) -> Any:
        config = build_subagent_config(
            read_only=True,
            inherit_skills=True,
            system_prompt=(
                "Handle the supplied progress task using the normal IAI skills. "
                "Switch layers with activate_skill and retain the original input in "
                "conversation context; no separate Core input wrapper is needed. "
                "Use the supplied transport "
                "tool only when the skill instructions request it."
            ),
            description="IAI research progress",
        )
        run_factory = getattr(self._agent, "_run_factory", None)
        if run_factory is not None and hasattr(run_factory, "create_child_runtime"):
            child = await run_factory.create_child_runtime(
                kind="subagent",
                config=config,
                parent_exec_ctx=self._agent._exec_ctx,
            )
        else:
            child = self._agent.clone_for_subagent(config, self._agent._exec_ctx)
        self._restrict_to_progress_tools(child)
        return child

    @staticmethod
    def _restrict_to_progress_tools(child: Any) -> None:
        """Keep skill routing; evidence is added later through one scoped tool."""
        tools = getattr(child, "tools", None)
        if not isinstance(tools, dict):
            return
        from copanion.tools.skill_tools import SKILL_TOOL_NAMES

        child.tools = {
            name: tool for name, tool in tools.items() if name in SKILL_TOOL_NAMES
        }
        script_tool = child.tools.get("run_skill_script")
        if script_tool is not None:
            # Template code must reach L4 intact: this sidecar has no read_file
            # tool to recover an offloaded head/tail projection. Copy first so
            # the parent and other child runtimes keep their normal limits.
            script_tool = copy.copy(script_tool)
            script_tool.conversation_inline_chars = script_tool.max_result_chars
            child.tools["run_skill_script"] = script_tool

    async def publish(
        self,
        progress_snapshot: dict[str, Any],
    ) -> dict[str, Any] | None:
        child = await self._create_child()
        builder = ResearchProgressSnapshotBuilder(self._agent)
        source_id = str(
            progress_snapshot.get("source_snapshot_id")
            or progress_snapshot.get("snapshot_id")
            or ""
        )
        frozen = builder.load_snapshot(source_id)
        if builder.workspace_root() is not None and frozen is None:
            raise ValueError("frozen progress snapshot is unavailable")
        if frozen is not None:
            if progress_snapshot.get("report_kind") == "progress_detail_report":
                frozen.update({
                    key: copy.deepcopy(value)
                    for key, value in progress_snapshot.items()
                    if key in {
                        "snapshot_id", "widget_id", "revision", "report_kind",
                        "source_snapshot_id", "source_snapshot_revision",
                        "detail_focus", "details_expanded", "detail_request",
                        "detail_actions", "source_report",
                    }
                })
            progress_snapshot = frozen
        tool = PublishProgressCardTool(child, progress_snapshot)
        child.register_tool(tool)
        child.register_tool(
            ReadProgressArtifactTool(
                builder.snapshot_artifact_root(source_id),
                progress_snapshot.get("evidence_manifest") or [],
            )
        )
        prompt = (
            "Build one asynchronous research progress interaction using IAI. "
            "Begin by activating iai-l1-core-module, then follow each activated "
            "skill's instructions. Switch skills with activate_skill; read the "
            "original input directly from this conversation. The supplied "
            "progress_snapshot contains the frozen report context and, for details, "
            "the selected report text and user request. Read declared evidence with "
            "read_progress_artifact using its original workspace-relative path; "
            "the host maps it to the bound snapshot. Use only the supplied context "
            "and frozen evidence, not the live workspace or internal logs. "
            "L1 routes only; L2 research-progress alone selects the awareness gap "
            "and consolidates report content from current, "
            "evidence, and supplied workflow, elapsed-time, and cost metadata. "
            "L3 is one iai-l3-presentation-design activation: it loads a profile "
            "reference, realizes the gap and designs only L2's report using the "
            "existing "
            "presentation template; L4 renders only L3's plan. Neither "
            "adds report facts or progress headers from the original snapshot. "
            "Host identity, theme, and user-action settings remain runtime data. "
            "Follow Core's overview/detail routing and each layer's instructions. "
            "The pass is complete only after publish_progress_card returns published=true. "
            "A report, design plan, or textual handoff is not completion: actually call "
            "activate_skill for the next layer and continue through L4 publication.\n\n"
            f"progress_snapshot:\n{json.dumps(progress_snapshot, ensure_ascii=False, sort_keys=True)}"
        )
        await child.run(prompt)
        # A normal child may return a final answer at an intermediate handoff.
        # Resume the SAME child/context and bound tools; never rebuild the snapshot
        # or start another publication after the first successful one.
        for attempt in range(2):
            if tool.publication is not None:
                break
            logger.warning(
                "IAI report {} ended without publication; continuing ({}/2)",
                progress_snapshot.get("snapshot_id"), attempt + 1,
            )
            await child.run(
                "The report pass is not complete: publish_progress_card has not "
                "successfully published a report. Continue in this conversation "
                "from the last completed IAI layer, retaining the existing report, "
                "design plan, and bound snapshot. Do not restart L1/L2 or reread "
                "the live workspace. If you wrote a skill-transition message, "
                "actually call activate_skill for its next skill. If L4 is already "
                "active, finish its interface and call publish_progress_card. "
                "Correct any returned validation errors and stop only when the "
                "tool returns published=true. Do not merely describe the next action."
            )
        if tool.publication is None:
            logger.warning("IAI report {} still has no publication after continuations",
                           progress_snapshot.get("snapshot_id"))
        return tool.publication

    async def resolve_action(
        self,
        card: dict[str, Any],
        action_return: dict[str, Any],
    ) -> dict[str, Any] | None:
        # The API verifies card/task authorization before dispatch. No LLM pass.
        values = action_return.get("values")
        if not isinstance(values, dict):
            return None
        action = action_return.get("action")
        if action == "abort":
            if values.get("confirmed") is not True:
                return None
            return {"host_action": {"action": "abort", "confirmed": True}}
        if action != "request_details":
            return None
        contract = card.get("iai", {}).get("widget_contract", {})
        detail_action = next((a for a in contract.get("actions", [])
                              if isinstance(a, dict) and a.get("id") == action), None)
        if detail_action is None:
            return None
        query = values.get("query", "")
        try:
            limit = min(2000, int(detail_action.get("max_length") or 2000))
        except (TypeError, ValueError):
            return None
        if not isinstance(query, str) or len(query) > limit:
            return None
        if (detail_action.get("requires_text") or "query" in values) and not query.strip():
            return None
        # Focus is an optional display hint, not an approval decision.
        focus = values.get("focus") or "all"
        if not isinstance(focus, str) or not focus.strip() or len(focus) > 200:
            return None
        return {"host_action": {
            "action": "request_details", "focus": focus, "query": query,
        }}


class ProgressPublicationManager:
    """Own generated-card state and async sidecar work outside the core reporter."""

    def __init__(self, agent: Any, event_factory: EventFactory) -> None:
        self._agent = agent
        self._event_factory = event_factory
        self.snapshot_builder = ResearchProgressSnapshotBuilder(agent)
        self.sidecar = ProgressSidecarService(agent)
        self._revision = 0
        self._latest_card: dict[str, Any] | None = None
        self._latest_context: dict[str, Any] | None = None
        self._latest_report_id = ""
        self._latest_report_path: str | None = None
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._pending_ids: set[str] = set()
        self._background_tasks: set[asyncio.Task[Any]] = set()

    def reset(self) -> None:
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()
        self._revision = 0
        self._latest_card = None
        self._latest_context = None
        self._latest_report_id = ""
        self._latest_report_path = None
        self._snapshots.clear()
        self._pending_ids.clear()

    @property
    def publication_pending(self) -> bool:
        return bool(self._pending_ids)

    def active_stage(self) -> str:
        return self.snapshot_builder.active_stage()

    def build_context(
        self,
        *,
        task: str,
        step: int | None,
        elapsed: float,
        milestone: str = "",
        revision_floor: int = 0,
    ) -> dict[str, Any] | None:
        self._revision = max(self._revision, revision_floor)
        next_revision = self._revision + 1
        try:
            context = self.snapshot_builder.build(
                task=task,
                step=step,
                elapsed=elapsed,
                milestone=milestone,
                revision=next_revision,
            )
        except (TypeError, ValueError, OSError, UnicodeError, json.JSONDecodeError):
            return None
        self._revision = next_revision
        return context

    def schedule(
        self,
        progress_context: dict[str, Any],
        report_path: str | None,
        report_id: str,
        trigger: str,
    ) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._latest_context = copy.deepcopy(progress_context)
        snapshot_id = str(progress_context.get("snapshot_id") or "")
        if snapshot_id:
            self._snapshots[snapshot_id] = copy.deepcopy(progress_context)
            if len(self._snapshots) > 256:
                self._snapshots.pop(next(iter(self._snapshots)))
        self._latest_card = None
        self._latest_report_id = report_id
        self._latest_report_path = report_path
        progress_id = str(progress_context["widget_id"])
        self._pending_ids.add(progress_id)
        task = loop.create_task(
            self._publication_worker(
                copy.deepcopy(progress_context),
                report_path,
                report_id,
                trigger,
            )
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return True

    @staticmethod
    def pending_event(
        progress_context: dict[str, Any],
        *,
        report_id: str,
        trigger: str,
    ) -> dict[str, Any]:
        return {
            "type": "human_response",
            "content": "Preparing the next generated progress report...",
            "progress_pending": {
                "id": str(progress_context.get("widget_id") or ""),
                "revision": int(progress_context.get("revision") or 0),
                "status": "preparing",
            },
            "report_id": report_id,
            "report_trigger": trigger,
        }

    async def _publication_worker(
        self,
        progress_context: dict[str, Any],
        report_path: str | None,
        report_id: str,
        trigger: str,
        *,
        track_latest: bool = True,
        emit: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        try:
            publication = await self.sidecar.publish(progress_context)
        except Exception:
            logger.debug("IAI progress skills subagent failed", exc_info=True)
            publication = None
        progress_id = str(progress_context.get("widget_id") or "")
        if publication is not None:
            card = publication.get("progress_card")
            if (
                not isinstance(card, dict)
                or str(card.get("id") or "") != progress_id
                or card.get("revision") != progress_context.get("revision")
            ):
                publication = None
            else:
                # Snapshot lineage is host-owned, never inferred by the model.
                publication = copy.deepcopy(publication)
                card = publication["progress_card"]
                lineage = {
                    "source_snapshot_id": str(
                        progress_context.get("source_snapshot_id")
                        or progress_context.get("snapshot_id")
                        or progress_id
                    ),
                    "source_snapshot_revision": int(
                        progress_context.get("source_snapshot_revision")
                        or progress_context.get("revision") or 0
                    ),
                }
                card.update(lineage)
                display = card.get("iai", {}).get("widget_contract", {}).get("display")
                if isinstance(display, dict):
                    display.update(lineage)
        self._pending_ids.discard(progress_id)
        if publication is None:
            event = self._event_factory(
                "The GenUI report was not successfully published. You can download the basic progress report below.",
                report_path,
                report_id=report_id,
                trigger=trigger,
            )
            event["progress_pending"] = {
                "id": progress_id,
                "revision": int(progress_context.get("revision") or 0),
                "status": "failed",
            }
        else:
            event = self.accept_publication(
                publication,
                report_path,
                report_id=report_id,
                trigger=trigger,
                track_latest=track_latest,
            )
        event_sink = emit or self._event_sink()
        if event_sink is not None:
            try:
                delivery = event_sink(event)
                if inspect.isawaitable(delivery):
                    await delivery
            except Exception:
                logger.debug("emit generated progress publication failed", exc_info=True)

    def accept_publication(
        self,
        publication: dict[str, Any],
        report_path: str | None,
        *,
        report_id: str,
        trigger: str,
        track_latest: bool = True,
    ) -> dict[str, Any]:
        card = copy.deepcopy(publication["progress_card"])
        current_revision = int((self._latest_card or {}).get("revision") or 0)
        if track_latest and int(card.get("revision") or 0) >= current_revision:
            self._latest_card = card
        return self._event_factory(
            str(publication.get("content") or "Progress updated"),
            report_path,
            report_id=report_id,
            trigger=trigger,
            progress_card=card,
        )

    def latest_card(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._latest_card)

    async def resolve_action(
        self,
        card: dict[str, Any],
        action_return: dict[str, Any],
    ) -> dict[str, Any] | None:
        return await self.sidecar.resolve_action(card, action_return)

    def schedule_details(
        self,
        host_action: dict[str, Any],
        *,
        card: dict[str, Any],
        progress_id: str,
        revision: int | None,
        emit: Callable[[dict[str, Any]], Any] | None = None,
    ) -> str | None:
        if not isinstance(host_action, dict) or host_action.get("action") != "request_details":
            return None
        query = host_action.get("query", "")
        if not isinstance(query, str) or len(query) > 2000:
            return None
        if query and not query.strip():
            return None
        focus = str(host_action.get("focus") or ("all" if query else "")).strip()
        if not focus:
            return None
        if progress_id != card.get("id"):
            return None
        try:
            clicked_revision = int(card.get("revision") or 0)
            if revision is not None and int(revision) != clicked_revision:
                return None
        except (TypeError, ValueError):
            return None
        contract = card.get("iai", {}).get("widget_contract", {})
        actions = contract.get("actions") if isinstance(contract, dict) else None
        display = contract.get("display") if isinstance(contract, dict) else None
        display = display if isinstance(display, dict) else {}
        source_id = str(
            card.get("source_snapshot_id")
            or display.get("source_snapshot_id")
            or card.get("id")
            or ""
        )
        source_revision_value = (
            card.get("source_snapshot_revision")
            or display.get("source_snapshot_revision")
            or clicked_revision
        )
        try:
            source_revision = int(source_revision_value)
        except (TypeError, ValueError):
            return None
        context = self.snapshot_builder.load_snapshot(source_id) or {}
        if not context and self.snapshot_builder.workspace_root() is None:
            context = copy.deepcopy(self._snapshots.get(source_id) or {})
        if not context or (emit is None and self._event_sink() is None):
            return None
        detail_id = f"progress-detail:{source_id}:{source_revision}:{focus}"
        if query:
            detail_id += f":{uuid4().hex}"
        if detail_id in self._pending_ids:
            return detail_id
        report_text = card.get("iai", {}).get("report_text")
        context.update({
            "snapshot_id": detail_id,
            "widget_id": detail_id,
            "revision": 1,
            "report_kind": "progress_detail_report",
            "source_snapshot_id": source_id,
            "source_snapshot_revision": source_revision,
            "detail_focus": focus,
            "details_expanded": True,
            "source_report": {
                "id": progress_id,
                "revision": clicked_revision,
                "report_text": report_text if isinstance(report_text, str) else None,
                "text_available": isinstance(report_text, str) and bool(report_text.strip()),
            },
            "detail_request": {
                "focus": focus,
                "query": query,
                "source_snapshot_id": source_id,
                "source_snapshot_revision": source_revision,
            },
            "detail_actions": [
                {
                    **copy.deepcopy(action),
                    "snapshot_revision": 1,
                }
                for action in (actions or [])
                if isinstance(action, dict)
            ],
        })
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._pending_ids.add(detail_id)
        task = loop.create_task(
            self._publication_worker(
                context,
                self._latest_report_path,
                f"detail:{source_id}:{source_revision}:{focus}",
                "request_details",
                track_latest=False,
                emit=emit,
            )
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return detail_id

    def _event_sink(self) -> Any | None:
        try:
            exec_ctx = getattr(self._agent, "_exec_ctx", None)
            emit = getattr(exec_ctx, "on_tool_event", None) if exec_ctx is not None else None
            return emit if callable(emit) else None
        except Exception:
            return None
