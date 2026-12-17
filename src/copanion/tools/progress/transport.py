"""Pure transport tools for skill-authored IAI progress interactions."""

from __future__ import annotations

import copy
import json
import hashlib
from typing import Any, Dict, Optional

from copanion.tools.base import BaseTool, create_json_schema
from copanion.tools.progress.contracts import (
    publication_schema,
    validate_progress_publication,
)
from copanion.tools.progress.shell import compose_report_shell


def _observed_skill_activations(agent: Any) -> list[str]:
    trace: list[str] = []
    for item in agent.context.get_action_history():
        if item.get("tool_name") != "activate_skill" or item.get("success") is False:
            continue
        skill_name = str((item.get("tool_input") or {}).get("skill_name") or "")
        if skill_name:
            trace.append(skill_name)
    return trace


def _normalize_host_action(host_action: Any) -> Dict[str, Any]:
    action = copy.deepcopy(host_action) if isinstance(host_action, dict) else {}
    values = action.get("values")
    if not isinstance(values, dict):
        values = {}
    action_name = str(action.get("action") or action.get("type") or "")
    action["action"] = action_name
    if action_name == "suggest":
        action["message"] = str(
            action.get("message")
            or action.get("text")
            or values.get("message")
            or ""
        )
    elif action_name == "request_details":
        if "query" in action or "query" in values:
            action["query"] = action.get("query", values.get("query", ""))
        action["focus"] = str(
            action.get("focus")
            or action.get("detail_focus")
            or values.get("focus")
            or ""
        )
    return action


class PublishProgressCardTool(BaseTool):
    """Capture a generated card authored by a normal skills subagent."""

    def __init__(self, agent: Any, progress_snapshot: Dict[str, Any]) -> None:
        self._agent = agent
        self._snapshot = copy.deepcopy(progress_snapshot)
        self.publication: Optional[Dict[str, Any]] = None

    @property
    def name(self) -> str:
        return "publish_progress_card"

    @property
    def description(self) -> str:
        return (
            "Publish L2 report_text, L3 blocks, generated render_request, and a short "
            "content summary. render_request contains middle-body HTML/CSS/JS and optional "
            "overview values from L3. The host assembles the fixed header, actions, and shell styles."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return publication_schema()

    def validate_input(self, tool_input: Dict[str, Any]) -> Optional[str]:
        return validate_progress_publication(tool_input)

    async def execute(self, **kwargs: Any) -> str:
        validation_error = self.validate_input(kwargs)
        if validation_error:
            return json.dumps({"published": False, "error": validation_error})
        try:
            generated_widget = compose_report_shell(kwargs['render_request'], self._agent)
        except (OSError, ValueError) as exc:
            return json.dumps({"published": False, "error": str(exc)})
        snapshot = self._snapshot
        report_id = snapshot.get("snapshot_id")
        revision = snapshot.get("revision")
        task_id = snapshot.get("task_id")
        if (not isinstance(report_id, str) or not report_id
                or not isinstance(task_id, str) or not task_id
                or type(revision) is not int or revision < 1):
            return json.dumps({"published": False, "error": "Invalid host report identity."})
        kind = snapshot.get("report_kind", "progress_overview")
        if kind not in {"progress_overview", "progress_detail_report"}:
            return json.dumps({"published": False, "error": "Invalid host report kind."})
        source_id = snapshot.get("source_snapshot_id", report_id)
        source_revision = snapshot.get("source_snapshot_revision", revision)
        if (not isinstance(source_id, str) or not source_id
                or type(source_revision) is not int or source_revision < 1
                or (kind == "progress_detail_report"
                    and ("source_snapshot_id" not in snapshot
                         or "source_snapshot_revision" not in snapshot))):
            return json.dumps({"published": False, "error": "Invalid host snapshot binding."})
        actions = []
        supplied = snapshot.get("detail_actions") or []
        for action_id, label in (
            ("abort", "Abort research"),
            ("suggest", "Suggest adjustment"),
            ("request_details", "Query Details"),
        ):
            action = copy.deepcopy(next(
                (item for item in supplied
                 if isinstance(item, dict) and item.get("id") == action_id), {}
            ))
            action.update(id=action_id, label=action.get("label") or label,
                          task_id=task_id, snapshot_revision=revision)
            if action_id == "abort":
                action["requires_confirmation"] = True
            else:
                limit = action.get("max_length", 2000)
                if type(limit) is not int or limit < 1:
                    return json.dumps({"published": False, "error": "Invalid host action limit."})
                action.update(requires_text=True, max_length=min(2000, limit))
            actions.append(action)
        report_label = f"{revision:03d}" if kind != "progress_detail_report" else (
            f"{source_revision:03d}-D{hashlib.sha256(report_id.encode()).hexdigest()[:6]}"
        )
        display = {
            "report_label": report_label,
            "snapshot_id": report_id, "revision": revision,
            "source_snapshot_id": source_id,
            "source_snapshot_revision": source_revision,
            "blocks": copy.deepcopy(kwargs["blocks"]),
        }
        if kind == "progress_detail_report":
            query = (snapshot.get("detail_request") or {}).get("query", "")
            if not isinstance(query, str):
                return json.dumps({"published": False, "error": "Invalid host detail query."})
            display["query"] = query
        widget = {
            "widget_id": report_id, "widget_type": kind,
            "surface": "progress_card", "planner_id": "research-progress",
            "display": display, "actions": actions, "return_to": "iai-l1-core-module",
            "safety": {"read_only": True, "allow_html": False, "allow_script": False},
        }
        card = {
            "id": report_id, "revision": revision,
            "report_label": report_label,
            "source_snapshot_id": source_id,
            "source_snapshot_revision": source_revision,
        }
        source_report = snapshot.get("source_report")
        if kind == "progress_detail_report" and isinstance(source_report, dict):
            card["source_report_id"] = source_report.get("id")
        for key in ("active_stage", "stage_family"):
            if key in snapshot:
                card[key] = snapshot[key]
        trace = _observed_skill_activations(self._agent)
        card["action_contracts"] = actions
        card["iai"] = {
            "schema_version": "1.0",
            "generated": True,
            "execution": "normal_subagent",
            "layer_path": trace,
            "report_text": kwargs["report_text"],
            "widget_contract": widget,
            "generated_widget": generated_widget,
            "renderer": "iai-l4-research-progress-renderer",
        }
        self.publication = {
            "content": str(kwargs.get("content") or "Progress updated")[:1000],
            "progress_card": card,
            "action_contracts": actions,
            "activation_trace": trace,
        }
        return json.dumps(
            {
                "published": True,
                "widget_id": card.get("id"),
                "revision": card.get("revision"),
            }
        )


class ResolveProgressActionTool(BaseTool):
    """Capture the host action authored by L1 in a normal skills subagent."""

    def __init__(self, agent: Any) -> None:
        self._agent = agent
        self.resolution: Optional[Dict[str, Any]] = None

    @property
    def name(self) -> str:
        return "resolve_progress_action"

    @property
    def description(self) -> str:
        return (
            "Return the L1 action handoff authored for a "
            "progress-card action without choosing or validating layers."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        object_schema = {"type": "object", "additionalProperties": True}
        return create_json_schema(
            properties={
                "planner_handoff": object_schema,
            },
            required=["planner_handoff"],
        )

    def validate_input(self, tool_input: Dict[str, Any]) -> Optional[str]:
        if not isinstance(tool_input.get("planner_handoff"), dict) or not tool_input["planner_handoff"]:
            return "planner_handoff must be a non-empty object"
        return None

    async def execute(self, **kwargs: Any) -> str:
        planner = copy.deepcopy(kwargs.get("planner_handoff") or {})
        authored_action = planner.get("host_action")
        if not isinstance(authored_action, dict):
            authored_action = planner.get("validated_action")
        self.resolution = {
            "host_action": _normalize_host_action(authored_action),
            "planner_handoff": planner,
            "activation_trace": _observed_skill_activations(self._agent),
        }
        return json.dumps(
            {
                "resolved": True,
                "action": self.resolution["host_action"].get("action"),
            }
        )
