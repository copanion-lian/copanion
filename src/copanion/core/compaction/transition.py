"""Deterministic compact boundaries at workflow-stage transitions."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from copanion.core.compaction.boundary import (
    COMPACT_BOUNDARY_HINT,
    rebuild_history,
    split_history_for_compaction,
)
from copanion.core.context import Message, MessageRole, ToolCall
from copanion.utils.config import get_settings


@dataclass(frozen=True)
class TransitionCompactionResult:
    applied: bool = False
    elided_count: int = 0
    artifact_count: int = 0


def _path_values(value: Any, *, key: str = "") -> Iterable[str]:
    if isinstance(value, dict):
        for child_key, child in value.items():
            yield from _path_values(child, key=str(child_key))
    elif isinstance(value, (list, tuple, set)):
        for child in value:
            yield from _path_values(child, key=key)
    elif isinstance(value, str) and any(
        token in key.lower().replace("-", "_").split("_")
        for token in ("path", "file", "artifact", "dir", "directory")
    ):
        candidate = value.strip()
        if candidate and len(candidate) <= 500 and "\n" not in candidate:
            yield candidate


def _artifact_paths(actions: Iterable[ToolCall]) -> list[str]:
    paths: list[str] = []
    for action in actions:
        paths.extend(str(path) for path in action.artifacts if str(path).strip())
        paths.extend(_path_values(action.tool_input))
    return paths


def _most_recent_unique(paths: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    newest_first: list[str] = []
    for path in reversed(list(paths)):
        if path not in seen:
            seen.add(path)
            newest_first.append(path)
    return list(reversed(newest_first))


def _summary(
    *,
    agent: Any,
    completed_skill: str,
    actions: list[ToolCall],
    prior_summary: str,
    prior_stages: list[str],
    prior_artifacts: list[str],
    artifact_limit: int,
) -> tuple[str, list[str], list[str]]:
    counts = Counter(action.tool_name for action in actions)
    stages = list(dict.fromkeys(prior_stages + [completed_skill]))
    artifacts = _most_recent_unique(
        prior_artifacts + _artifact_paths(actions)
    )[-artifact_limit:]
    failures = [
        f"{action.tool_name}: {(action.error or 'failed').splitlines()[0][:240]}"
        for action in actions
        if not action.success or action.error
    ][:12]
    task = str(getattr(agent.context.state, "current_task", "") or "").strip()
    sections = [
        "### Completed workflow stages: " + " -> ".join(stages),
        f"Latest completed stage: {completed_skill}",
        f"Task: {task[:1200] or '(not recorded)'}",
    ]
    if prior_summary and not prior_stages:
        sections.append("Prior boundary:\n" + prior_summary[-3000:])
    if counts:
        sections.append(
            "Operations since prior boundary: "
            + ", ".join(f"{name}={count}" for name, count in counts.most_common())
        )
    if artifacts:
        sections.append("Durable artifacts:\n" + "\n".join(f"- {path}" for path in artifacts))
    if failures:
        sections.append("Unresolved/recoverable failures:\n" + "\n".join(f"- {item}" for item in failures))
    sections.append(
        "Exact prior tool output is intentionally elided. Re-read the durable "
        "artifact when exact bytes or detailed evidence are needed."
    )
    return "\n\n".join(sections), stages, artifacts


def apply_transition_compaction(
    agent: Any,
    completed_skill: str,
) -> TransitionCompactionResult:
    """Replace prior stage traffic with an artifact-oriented compact boundary."""
    settings = get_settings()
    if not getattr(settings, "agent_compaction_on_skill_transition", True):
        return TransitionCompactionResult()
    keep_tail = max(
        1,
        int(getattr(settings, "agent_compaction_transition_keep_tail_turns", 4) or 4),
    )
    artifact_limit = max(
        1,
        int(getattr(settings, "agent_compaction_transition_artifact_limit", 40) or 40),
    )
    slice_ = split_history_for_compaction(
        agent.context.conversation_history,
        keep_tail_turns=keep_tail,
    )
    if slice_ is None:
        return TransitionCompactionResult()

    prior_index = 0
    prior_summary = ""
    prior_stages: list[str] = []
    prior_artifacts: list[str] = []
    if slice_.existing_summary is not None:
        prior_summary = str(slice_.existing_summary.content or "")
        prior_stages = [
            str(stage)
            for stage in slice_.existing_summary.metadata.get("transition_stages", [])
            if str(stage).strip()
        ]
        prior_artifacts = [
            str(path)
            for path in slice_.existing_summary.metadata.get("transition_artifacts", [])
            if str(path).strip()
        ]
        prior_index = int(
            slice_.existing_summary.metadata.get("transition_action_index") or 0
        )
    actions = list(agent.context.action_history[prior_index:])
    summary, stages, artifacts = _summary(
        agent=agent,
        completed_skill=completed_skill,
        actions=actions,
        prior_summary=prior_summary,
        prior_stages=prior_stages,
        prior_artifacts=prior_artifacts,
        artifact_limit=artifact_limit,
    )
    placeholder = Message(
        role=MessageRole.USER,
        content=(
            f"{COMPACT_BOUNDARY_HINT}\n{summary}\n[[/AGENT_HINT]]"
        ),
        timestamp=datetime.now(),
        metadata={
            "compact_marker": "skill_transition",
            "completed_skill": completed_skill,
            "transition_stages": stages,
            "transition_artifacts": artifacts,
            "transition_action_index": len(agent.context.action_history),
        },
    )
    agent.context.conversation_history = rebuild_history(slice_, placeholder)
    return TransitionCompactionResult(
        applied=True,
        elided_count=len(slice_.elidable),
        artifact_count=len(artifacts),
    )
