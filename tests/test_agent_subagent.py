"""Tests for AgentTool / clone_for_subagent.

Uses a scripted fake LLM so we can exercise the full subagent spawn
path deterministically without hitting a real model.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

import pytest

from copanion.core.agent import Agent
from copanion.core.agent_types import READ_ONLY_TOOLS, SubagentConfig, build_subagent_config
from copanion.core.exceptions import ToolExecutionError
from copanion.core.execution_context import ExecutionContext
from copanion.tools.base import BaseTool
from copanion.tools.file.tools import ReadFileTool
from copanion.tools.subagent import (
    AgentTool,
    ArtifactAnalysisTool,
    SubagentReportSynthesisTool,
    _compact_subagent_result,
    _extract_paths,
    _record_subagent_report_path,
    _subagent_progress_bridge,
)

pytestmark = pytest.mark.asyncio


class _ScriptedLLM:
    """LLM stub that routes calls by system-prompt heuristics.

    The Agent makes several *kinds* of LLM calls per turn: plan
    classifier, main turn, self-reflection judge, best-response judge.
    Only the *main-turn* calls consume the ``main_script``. Everything
    else returns canned replies so the test focuses on the subagent
    flow.
    """

    def __init__(self, main_script: List[Any]) -> None:
        self._main_script = list(main_script)
        self.calls_received: List[Dict[str, Any]] = []

    async def call(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls_received.append(kwargs)
        system = kwargs.get("system_prompt", "") or ""
        # Plan classifier: returns DIRECT / JSON plan.
        if "You are a task planner" in system:
            return {"content": "DIRECT", "tool_calls": None, "usage": {}}
        # Self-reflection inspector: expects a JSON verdict.
        if "task quality/completion inspector" in system:
            return {
                "content": '{"complete": true, "reason": "done"}',
                "tool_calls": None,
                "usage": {},
            }
        if "You are judging" in system:
            return {"content": "A", "tool_calls": None, "usage": {}}
        # Main-turn call.
        if not self._main_script:
            return {"content": "stub: out of script", "tool_calls": None, "usage": {}}
        entry = self._main_script.pop(0)
        if isinstance(entry, str):
            return {"content": entry, "tool_calls": None, "usage": {}}
        return entry

    async def call_with_vision(self, **kwargs: Any) -> Dict[str, Any]: # pragma: no cover
        return {"content": "", "tool_calls": None, "usage": {}}

    def validate_config(self) -> bool:
        return True


class _EchoTool(BaseTool):
    """Tiny read-only tool the subagent can call."""

    is_read_only = True

    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "echoes the input string"

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        }

    async def execute(self, text: str = "", **_: Any) -> str:
        return f"echo:{text}"


class _ProgressToolStub(_EchoTool):
    @property
    def name(self) -> str:
        return "report_progress"


# ── Tests ─────────────────────────────────────────────────────────────


async def test_subagent_config_defaults() -> None:
    """build_subagent_config produces sensible defaults."""
    config = build_subagent_config()
    assert config.read_only is False
    assert config.max_steps == 80
    assert config.max_cost_fraction is None
    assert config.system_prompt  # has a default addendum

    ro_config = build_subagent_config(read_only=True)
    assert ro_config.read_only is True
    assert "read-only" in ro_config.system_prompt.lower()

    custom = build_subagent_config(system_prompt="You are a planner.")
    assert custom.system_prompt == "You are a planner."

    sliced = build_subagent_config(max_cost_fraction=0.25)
    assert sliced.max_cost_fraction == 0.25


async def test_spawn_subagent_returns_summary(tmp_path: Path) -> None:
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    # Main-turn script (consumed in order by main-turn calls only;
    # classifier / reflection calls go through the heuristics in
    # _ScriptedLLM.call):
    #   1. parent: emit tool_calls spawn_subagent
    #   2. subagent: return its final answer
    #   3. parent: produce a final answer after the tool result arrives
    script = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "tc1",
                    "name": "spawn_subagent",
                    "input": {
                        "description": "quick check",
                        "prompt": "Report what you see.",
                    },
                }
            ],
            "usage": {},
        },
        "exploration summary: found 3 things",
        "parent wraps up",
    ]
    llm = _ScriptedLLM(script)

    agent = Agent(llm, tools=[_EchoTool()], max_steps=5, debug=False)
    assert "spawn_subagent" in agent.tools

    result = await agent.run("kick off")
    assert "parent wraps up" in result
    telemetry = agent._agent_loop.current_state.terminal_event["telemetry"]
    assert telemetry["parent_model_requested_tool_calls"] == 1
    assert telemetry["subagent_tool_calls"] == 0
    tool_msgs = [m for m in agent.context.conversation_history if m.role.value == "tool"]
    assert any("exploration summary: found 3 things" in m.content for m in tool_msgs)
    report_dir = Path(agent._exec_ctx.workspace_root) / "subagent_reports"
    reports = list(report_dir.glob("*.md"))
    assert reports
    assert "exploration summary: found 3 things" in reports[0].read_text(encoding="utf-8")
    receipt = json.loads(
        reports[0].with_suffix(reports[0].suffix + ".receipt.json").read_text(
            encoding="utf-8"
        )
    )
    assert receipt["kind"] == "copanion_subagent_report_receipt"
    assert receipt["mode"] == "full-access"
    assert receipt["report_sha256"] == hashlib.sha256(
        reports[0].read_bytes()
    ).hexdigest()
    assert "analyze_artifact" in agent.tools
    assert "integrate_subagent_reports" in agent.tools


async def test_spawn_subagent_uses_prebound_isolated_workspace(tmp_path: Path) -> None:
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    parent_workspace = tmp_path / "parent"
    child_workspace = parent_workspace / "subagents/M1__V1"
    child_workspace.mkdir(parents=True)
    (child_workspace / "seed.md").write_text("initialized\n", encoding="utf-8")
    llm = _ScriptedLLM(["child completed in prebound workspace"])
    agent = Agent(llm, tools=[_EchoTool()], max_steps=5, debug=False)
    agent._exec_ctx.cwd = str(parent_workspace)
    agent._exec_ctx.workspace_root = str(parent_workspace)
    agent.context.set_environment_state("active_workspace", str(parent_workspace))
    tool = AgentTool(agent)

    result = await tool.execute(
        prompt="Read seed.md and report completion.",
        description="prebound child",
        workspace_root=str(child_workspace),
    )

    payload = json.loads(result)
    assert payload["child_workspace_root"] == str(child_workspace)
    assert not any(
        path.is_dir() and path.name.startswith("SA")
        for path in (parent_workspace / "subagents").iterdir()
    )
    receipt = json.loads(
        Path(payload["report_path"] + ".receipt.json").read_text(encoding="utf-8")
    )
    assert receipt["child_workspace_root"] == str(child_workspace)


async def test_spawn_subagent_emits_compact_progress(tmp_path: Path) -> None:
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    parent_workspace = tmp_path / "parent"
    child_workspace = parent_workspace / "subagents/M1__audit"
    child_workspace.mkdir(parents=True)
    events = []
    agent = Agent(
        _ScriptedLLM(["child completed"]),
        tools=[_EchoTool()],
        max_steps=5,
        debug=False,
    )
    agent._exec_ctx.workspace_root = str(parent_workspace)
    agent._exec_ctx.on_tool_event = events.append

    await AgentTool(agent).execute(
        prompt="Inspect private source material.",
        description="audit branch",
        workspace_root=str(child_workspace),
    )

    progress = [event for event in events if event["type"] == "subagent_progress"]
    child_id = progress[0]["child_id"]
    assert child_id.startswith("subagent-")
    assert len(child_id) == len("subagent-") + 32
    assert all(event["child_id"] == child_id for event in progress)
    assert progress[0] == {
        "type": "subagent_progress",
        "child_id": child_id,
        "label": "audit branch",
        "phase": "starting",
        "activity": "",
        "status": "running",
        "depth": 1,
        "workflow_capable": False,
    }
    assert progress[-1]["status"] == "completed"
    assert progress[-1]["activity"] == "completed"
    assert all("prompt" not in event and "content" not in event for event in progress)


async def test_spawn_subagent_forwards_inherited_workflow_progress(
    tmp_path: Path,
) -> None:
    from copanion.skills.executor import SkillExecutor
    from copanion.skills.registry import SkillRegistry

    skills_root = tmp_path / "skills"
    orchestrator_dir = skills_root / "demo-workflow"
    orchestrator_dir.mkdir(parents=True)
    (orchestrator_dir / "SKILL.md").write_text(
        """---
name: demo-workflow
description: Demo workflow for nested progress.
kind: orchestrator
steps:
  - skill: stage-one
    description: First stage.
  - skill: stage-two
    description: Second stage.
---
# Demo workflow
""",
        encoding="utf-8",
    )
    parent_workspace = tmp_path / "parent"
    child_workspace = parent_workspace / "subagents" / "demo-child"
    child_workspace.mkdir(parents=True)
    events = []
    llm = _ScriptedLLM([
        {
            "content": "",
            "tool_calls": [{
                "id": "activate-demo",
                "name": "activate_skill",
                "input": {"skill_name": "demo-workflow"},
            }],
            "usage": {},
        },
        "child completed",
    ])
    executor = SkillExecutor(
        agent=None,
        registry=SkillRegistry(skill_dirs=[skills_root]),
    )
    agent = Agent(
        llm,
        tools=[],
        max_steps=5,
        debug=False,
        skill_executor=executor,
    )
    executor.agent = agent
    agent._exec_ctx.workspace_root = str(parent_workspace)
    agent._exec_ctx.on_tool_event = events.append

    await AgentTool(agent).execute(
        prompt="Activate demo-workflow, then finish.",
        description="workflow child",
        inherit_skills=True,
        workspace_root=str(child_workspace),
    )

    progress = [event for event in events if event["type"] == "subagent_progress"]
    structured = [event for event in progress if event.get("workflow_shape")]
    assert structured
    assert structured[-1]["phase"] == "workflow progress 0/2"
    assert structured[-1]["completed"] == 0
    assert structured[-1]["total"] == 2
    assert structured[-1]["workflow_statuses"] == ["todo", "todo"]


async def test_subagent_progress_does_not_forward_child_workflow_text() -> None:
    events = []
    parent_ctx = SimpleNamespace(on_tool_event=events.append)
    child = SimpleNamespace(_exec_ctx=SimpleNamespace(subagent_depth=1))
    publish, observe, _terminal = _subagent_progress_bridge(
        parent_ctx,
        child,
        description="public branch label",
    )
    publish()
    observe({
        "type": "workflow_status",
        "workflow": {"id": "public-workflow"},
        "steps": [{
            "status": "doing",
            "label": "SECRET customer label",
            "description": "SECRET prompt excerpt",
            "skill": "SECRET skill",
            "id": "SECRET id",
        }],
        "progress": {"completed": 0, "total": 1},
    })

    serialized = json.dumps(events)
    assert "SECRET" not in serialized
    assert events[-1]["phase"] == "workflow step 1/1"


async def test_subagent_progress_reads_dynamic_child_workflow_status() -> None:
    events = []
    parent_ctx = SimpleNamespace(on_tool_event=events.append)
    workflow_status = {
        "workflow": {
            "id": "auto-research",
            "goal": "SECRET user task",
        },
        "steps": [
            {"step_id": "stage-1", "status": "done"},
            {"step_id": "stage-2", "status": "done"},
            {
                "step_id": "stage-3",
                "status": "doing",
                "description": "SECRET stage details",
            },
            {"step_id": "stage-4", "status": "todo"},
            {"step_id": "stage-5", "status": "SECRET custom status"},
        ],
        "progress": {"completed": 2, "total": 5},
    }
    workflow_holder = {"status": workflow_status}
    child = SimpleNamespace(
        _exec_ctx=SimpleNamespace(subagent_depth=1),
        skill_executor=SimpleNamespace(
            get_active_workflow_status=lambda: workflow_holder["status"],
        ),
    )
    publish, observe, _terminal = _subagent_progress_bridge(
        parent_ctx,
        child,
        description="candidate branch",
    )
    publish()
    observe({"type": "tool_result", "tool_name": "activate_skill"})

    serialized = json.dumps(events)
    assert "SECRET" not in serialized
    assert events[-1]["phase"] == "workflow step 3/5"
    assert events[-1]["completed"] == 2
    assert events[-1]["total"] == 5
    assert events[-1]["workflow_shape"]
    assert events[-1]["workflow_statuses"] == [
        "done", "done", "doing", "todo", "todo",
    ]

    observe({"type": "tool_start", "tool_name": "read_file"})
    assert events[-1]["activity"] == "running read_file"
    assert events[-1]["completed"] == 2
    assert events[-1]["workflow_statuses"][2] == "doing"

    workflow_holder["status"] = {}
    observe({"type": "tool_result", "tool_name": "deactivate_skill"})
    assert events[-1]["phase"] == "working"
    assert "completed" not in events[-1]
    assert "total" not in events[-1]
    assert "workflow_shape" not in events[-1]
    assert "workflow_statuses" not in events[-1]

    workflow_holder["status"] = workflow_status
    observe({"type": "tool_result", "tool_name": "activate_skill"})
    child.skill_executor.get_active_workflow_status = lambda: (_ for _ in ()).throw(
        RuntimeError("transient lookup failure")
    )
    observe({"type": "tool_result", "tool_name": "read_file"})
    assert events[-1]["completed"] == 2
    assert events[-1]["workflow_shape"]
    assert events[-1]["activity"] == ""

    before_malformed = dict(events[-1])
    workflow_holder["status"] = {"workflow": {"id": "bad"}, "steps": "bad"}
    observe({"type": "tool_result", "tool_name": "read_file"})
    assert events[-1] == before_malformed
    workflow_holder["status"] = {
        "workflow": {"id": "bad"},
        "steps": [{"step_id": "valid"}, None],
    }
    observe({"type": "tool_result", "tool_name": "read_file"})
    assert events[-1] == before_malformed
    observe(None)
    assert events[-1] == before_malformed


async def test_spawn_subagent_does_not_overwrite_stopped_status(
    monkeypatch,
) -> None:
    events = []
    agent = Agent(_ScriptedLLM([]), tools=[], debug=False)
    agent._exec_ctx.on_tool_event = events.append

    class _Child:
        def __init__(self):
            self._exec_ctx = SimpleNamespace(
                workspace_root=None,
                subagent_depth=1,
                metadata={},
            )
            self._last_log_path = None
            self._session_id = "child"
            self._observer = None

        def register_event_observer(self, observer):
            self._observer = observer

        async def run(self, _prompt):
            self._observer({"type": "aborted", "message": "stopped"})
            return "Task aborted."

    agent._run_factory = SimpleNamespace(
        create_child_runtime=AsyncMock(return_value=_Child())
    )
    monkeypatch.setattr(
        "copanion.tools.subagent._write_subagent_report",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "copanion.tools.subagent._record_subagent_report_path",
        lambda *args, **kwargs: "",
    )

    await AgentTool(agent).execute(prompt="inspect", description="inspect")

    progress = [event for event in events if event["type"] == "subagent_progress"]
    assert progress[-1]["status"] == "stopped"
    assert not any(event["status"] == "completed" for event in progress)


async def test_analyze_artifact_delegates_to_read_only_subagent(tmp_path: Path) -> None:
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    artifact = tmp_path / "large_tool_result.txt"
    artifact.write_text("important section: alpha\nirrelevant bulk", encoding="utf-8")

    llm = _ScriptedLLM([
        '{"findings": [{"message": "alpha is the relevant section", "path": "%s"}]}'
        % artifact
    ])
    agent = Agent(
        llm,
        tools=[ReadFileTool(base_path=str(tmp_path)), _SearchTool()],
        max_steps=5,
        debug=False,
    )
    tool = ArtifactAnalysisTool(agent)

    result = await tool.execute(
        path=str(artifact),
        goal="Extract the important section only.",
        context="Parent is writing a concise report.",
        output_schema="findings",
        max_return_chars=4000,
    )

    assert "alpha is the relevant section" in result
    assert "child_workspace_root" in result
    child_call = llm.calls_received[-1]
    child_messages = child_call["messages"]
    child_user_text = "\n".join(str(m.get("content", "")) for m in child_messages)
    assert str(artifact) in child_user_text
    assert "Extract the important section only" in child_user_text


async def test_analyze_artifact_uses_readable_generic_label(monkeypatch, tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    delegate = AsyncMock(return_value="analysis complete")
    monkeypatch.setattr(AgentTool, "execute", delegate)
    agent = Agent(_ScriptedLLM([]), tools=[ReadFileTool(base_path=str(tmp_path))],
                  max_steps=5, debug=False)
    tool = ArtifactAnalysisTool(agent)
    for filename in ("training.log", "call_yROTcQJ37puZkXzpoNRE3u0Y.txt"):
        await tool.execute(path=str(tmp_path / filename), goal="Summarize findings")
        assert delegate.call_args.kwargs["description"] == "Analyze artifact"
        assert delegate.call_args.kwargs["read_only"] is True


async def test_analyze_artifact_requires_path_and_goal() -> None:
    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[], debug=False)
    tool = ArtifactAnalysisTool(agent)

    with pytest.raises(ToolExecutionError, match="requires 'path'"):
        await tool.execute(goal="summarize")
    with pytest.raises(ToolExecutionError, match="requires 'goal'"):
        await tool.execute(path="/tmp/artifact.txt")


async def test_analyze_artifact_requires_read_file_tool() -> None:
    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[], debug=False)
    agent.tools.pop("read_file", None)
    tool = ArtifactAnalysisTool(agent)

    with pytest.raises(ToolExecutionError, match="requires the read_file tool"):
        await tool.execute(path="/tmp/artifact.txt", goal="summarize")


async def test_compact_subagent_result_lifts_nested_json_findings() -> None:
    nested_report = {
        "report_type": "inspection_report",
        "findings": [
            {
                "area": "Tool layer",
                "finding": "Tools implement a typed call contract.",
                "path": "/repo/src/Tool.ts",
            },
            {
                "area": "Loop",
                "finding": "The runtime streams step events.",
                "path": "/repo/src/QueryEngine.ts",
            },
        ],
    }
    result = json.dumps(
        {
            "summary": json.dumps(nested_report),
            "findings": [],
            "paths": [],
        }
    )

    compact = _compact_subagent_result(
        result=result,
        description="inspect core",
        mode_label="read-only",
        output_schema="inspection_report",
        max_return_chars=5000,
        full_log_path="/tmp/subagent.json",
    )
    payload = json.loads(compact)

    assert payload["findings"]
    assert any("typed call contract" in item["message"] for item in payload["findings"])
    assert "/repo/src/Tool.ts" in payload["paths"]


async def test_subagent_path_extraction_filters_slash_fragments() -> None:
    paths = _extract_paths(
        {
            "summary": "Noisy fragments: / loop, /Claude, /build pipeline.",
            "findings": [
                "path: /home/user/project/src/agent.py",
                "relative source src/tools/runner.ts and config pyproject.toml",
            ],
        }
    )

    assert "/ loop" not in paths
    assert "/Claude" not in paths
    assert "/home/user/project/src/agent.py" in paths
    assert "src/tools/runner.ts" in paths
    assert "pyproject.toml" in paths


async def test_compact_subagent_result_preserves_report_path_under_budget() -> None:
    compact = _compact_subagent_result(
        result="Very long worker report.\n" + ("finding detail\n" * 200),
        description="budgeted worker",
        mode_label="read-only",
        output_schema="inspection_report",
        max_return_chars=900,
        full_log_path="/tmp/subagent-log.json",
        report_path="/tmp/parent/subagent_reports/report.md",
        child_workspace_root="/tmp/parent/subagents/SA001",
    )
    payload = json.loads(compact)

    assert payload["report_path"] == "/tmp/parent/subagent_reports/report.md"
    assert payload["child_workspace_root"] == "/tmp/parent/subagents/SA001"


async def test_subagent_report_metadata_nudges_after_multiple_outputs(tmp_path: Path) -> None:
    ctx = ExecutionContext(session_id="s", cwd=str(tmp_path), workspace_root=str(tmp_path))

    first = _record_subagent_report_path(ctx, str(tmp_path / "subagent_reports" / "a.md"))
    second = _record_subagent_report_path(ctx, str(tmp_path / "subagent_reports" / "b.md"))

    assert first is None
    assert second is not None
    assert "integrate_subagent_reports" in second
    assert ctx.metadata["subagent_report_paths"] == [
        str(tmp_path / "subagent_reports" / "a.md"),
        str(tmp_path / "subagent_reports" / "b.md"),
    ]


async def test_dynamic_context_surfaces_unsynthesized_subagent_outputs(tmp_path: Path) -> None:
    agent = Agent(_ScriptedLLM([]), tools=[], debug=False)
    agent._exec_ctx = ExecutionContext(
        session_id="s",
        cwd=str(tmp_path),
        workspace_root=str(tmp_path),
        metadata={
            "subagent_report_paths": [
                str(tmp_path / "subagent_reports" / "a.md"),
                str(tmp_path / "subagent_reports" / "b.md"),
            ],
            "subagent_reports_synthesized_count": 0,
        },
    )

    hint = agent._build_subagent_outputs_hint()

    assert "Subagent Outputs Awaiting Synthesis" in hint
    assert "integrate_subagent_reports" in hint
    assert "If the delegated work was only tiny checks" in hint


async def test_integrate_subagent_reports_marks_reports_synthesized(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    report_dir = workspace / "subagent_reports"
    report_dir.mkdir(parents=True)
    first = report_dir / "one.md"
    second = report_dir / "two.md"
    first.write_text("# One\n\n- Finding from /repo/one.py", encoding="utf-8")
    second.write_text("# Two\n\n- Finding from /repo/two.py", encoding="utf-8")
    ctx = ExecutionContext(
        session_id="s",
        cwd=str(workspace),
        workspace_root=str(workspace),
        metadata={"subagent_report_paths": [str(first), str(second)]},
    )
    tool = SubagentReportSynthesisTool()

    result = await tool.execute_with_context(
        ctx,
        report_paths=[str(first), str(second)],
        task_goal="Synthesize reports.",
    )
    payload = json.loads(result)

    assert payload["success"] is True
    assert ctx.metadata["subagent_reports_synthesized_count"] == 2
    assert ctx.metadata["subagent_reports_synthesized_paths"] == [str(first), str(second)]
    assert ctx.metadata["last_subagent_synthesis_path"] == payload["synthesis_path"]


async def test_spawn_subagent_depth_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # ``get_settings()`` builds a fresh Settings each call, so passing the
    # depth cap through the env var is the reliable way to tweak it.
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_MAX_SUBAGENT_DEPTH", "1")

    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[], debug=False)
    agent._exec_ctx.subagent_depth = 1

    tool = AgentTool(agent)
    with pytest.raises(ToolExecutionError, match="Maximum subagent depth"):
        await tool.execute(prompt="anything")


async def test_integrate_subagent_reports_discovers_and_synthesizes(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    report_dir = workspace / "subagent_reports"
    report_dir.mkdir(parents=True)
    (report_dir / "one.md").write_text(
        "\n".join(
            [
                "# Alpha Report",
                "",
                "## Findings",
                "- Alpha uses a typed loop in /repo/src/alpha.py.",
                "- However, Alpha has limited retry handling.",
                "",
                "## Evidence",
                "- /repo/src/alpha.py: Loop.run coordinates tool calls.",
            ]
        ),
        encoding="utf-8",
    )
    (report_dir / "two.md").write_text(
        "\n".join(
            [
                "# Beta Report",
                "",
                "## Observations",
                "- Beta also uses a typed loop in /repo/src/beta.py.",
                "- Unlike Alpha, Beta separates planning from execution.",
                "",
                "## Evidence",
                "- /repo/src/beta.py: Planner emits executable steps.",
            ]
        ),
        encoding="utf-8",
    )
    ctx = ExecutionContext(session_id="s", cwd=str(workspace), workspace_root=str(workspace))
    tool = SubagentReportSynthesisTool()

    result = await tool.execute_with_context(
        ctx,
        task_goal="Compare Alpha and Beta.",
        focus="implementation tradeoffs",
    )
    payload = json.loads(result)
    synthesis_path = Path(payload["synthesis_path"])
    text = synthesis_path.read_text(encoding="utf-8")

    assert payload["success"] is True
    assert len(payload["reports_read"]) == 2
    assert payload["key_findings_count"] >= 4
    assert payload["evidence_items_count"] >= 2
    assert "Cross-Report Themes" in text
    assert "Contrasts, Tradeoffs, Or Disagreements" in text
    assert "/repo/src/alpha.py" in text
    assert "/repo/src/beta.py" in text
    assert "implementation tradeoffs" in text


async def test_integrate_subagent_reports_handles_bad_paths(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ctx = ExecutionContext(session_id="s", cwd=str(workspace), workspace_root=str(workspace))
    tool = SubagentReportSynthesisTool()

    with pytest.raises(ToolExecutionError, match="No subagent reports found"):
        await tool.execute_with_context(
            ctx,
            report_paths=[str(workspace / "missing.md")],
            task_goal="Summarize missing reports.",
        )


async def test_clone_filters_tools_when_read_only(tmp_path: Path) -> None:
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[_EchoTool()], debug=False)

    config = build_subagent_config(read_only=True)
    # 'echo' is not in READ_ONLY_TOOLS, so the child should lose it.
    child = agent.clone_for_subagent(config, agent._exec_ctx)
    assert "echo" not in child.tools


async def test_clone_inherits_full_tools_when_not_read_only(tmp_path: Path) -> None:
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[_EchoTool(), _ProgressToolStub()], debug=False)

    config = build_subagent_config(read_only=False)
    child = agent.clone_for_subagent(config, agent._exec_ctx)
    assert "echo" in child.tools
    assert "report_progress" not in child.tools


async def test_clone_forks_file_state(tmp_path: Path) -> None:
    """Parent's FileStateCache is unaffected by child's writes."""
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[], debug=False)

    # Seed parent's file_state.
    target = tmp_path / "seed.txt"
    target.write_text("seed")
    await agent._exec_ctx.file_state.record_read(str(target))

    config = build_subagent_config()
    child = agent.clone_for_subagent(config, agent._exec_ctx)
    # Child sees the snapshot.
    assert await child._exec_ctx.file_state.is_stale(str(target)) is False

    # Mutating the child's cache does not leak back.
    await child._exec_ctx.file_state.invalidate(str(target))
    assert await child._exec_ctx.file_state.is_stale(str(target)) is None
    assert await agent._exec_ctx.file_state.is_stale(str(target)) is False


async def test_clone_increments_depth(tmp_path: Path) -> None:
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[], debug=False)
    config = build_subagent_config()
    child = agent.clone_for_subagent(config, agent._exec_ctx)
    assert child._exec_ctx.subagent_depth == 1
    assert child._exec_ctx.parent_agent_id == agent._session_id

    grandchild = child.clone_for_subagent(config, child._exec_ctx)
    assert grandchild._exec_ctx.subagent_depth == 2
    assert "spawn_subagent" not in grandchild.tools
    assert "analyze_artifact" not in grandchild.tools


# ── Additional tool stubs for tool-filtering tests ────────────────────


class _WriteTool(BaseTool):
    """A mutating tool (NOT read-only)."""

    @property
    def name(self) -> str:
        return "write_stuff"

    @property
    def description(self) -> str:
        return "writes stuff"

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **_: Any) -> str:
        return "wrote it"


class _SearchTool(BaseTool):
    """A read-only tool that's in READ_ONLY_TOOLS."""

    is_read_only = True

    @property
    def name(self) -> str:
        return "web_search"

    @property
    def description(self) -> str:
        return "searches the web"

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {"query": {"type": "string"}}}

    async def execute(self, **_: Any) -> str:
        return "found results"


# ── Simulation tests ──────────────────────────────────────────────────


async def test_default_spawn_inherits_all_tools(tmp_path: Path) -> None:
    """Default spawn (read_only=False) should inherit all tools including mutating ones."""
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[_WriteTool(), _SearchTool()], debug=False)

    config = build_subagent_config()
    child = agent.clone_for_subagent(config, agent._exec_ctx)

    assert "write_stuff" in child.tools
    assert "web_search" in child.tools


async def test_read_only_spawn_filters_mutating_tools(tmp_path: Path) -> None:
    """read_only=True should drop mutating tools, keep read-only ones."""
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[_WriteTool(), _SearchTool()], debug=False)

    config = build_subagent_config(read_only=True)
    child = agent.clone_for_subagent(config, agent._exec_ctx)

    assert "write_stuff" not in child.tools
    assert "web_search" in child.tools


async def test_custom_system_prompt_preserved() -> None:
    """Custom system_prompt should be preserved verbatim."""
    config = build_subagent_config(
        system_prompt="You are a LaTeX expert. Only fix compilation errors.",
    )
    assert config.system_prompt == "You are a LaTeX expert. Only fix compilation errors."


async def test_read_only_with_custom_prompt(tmp_path: Path) -> None:
    """read_only + custom system_prompt: both should apply."""
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    config = build_subagent_config(
        read_only=True,
        system_prompt="You are a code reviewer. Be concise.",
    )
    assert config.read_only is True
    assert config.system_prompt == "You are a code reviewer. Be concise."

    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[_WriteTool(), _SearchTool()], debug=False)
    child = agent.clone_for_subagent(config, agent._exec_ctx)
    assert "write_stuff" not in child.tools


async def test_spawn_without_prompt_raises() -> None:
    """Missing prompt should raise ToolExecutionError."""
    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[], debug=False)
    tool = AgentTool(agent)
    with pytest.raises(ToolExecutionError, match="requires 'prompt'"):
        await tool.execute(read_only=True)


async def test_spawn_empty_prompt_raises() -> None:
    """Empty prompt should raise ToolExecutionError."""
    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[], debug=False)
    tool = AgentTool(agent)
    with pytest.raises(ToolExecutionError, match="requires 'prompt'"):
        await tool.execute(prompt="", read_only=True)


async def test_spawn_subagent_aggregates_child_tool_telemetry(monkeypatch) -> None:
    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[], debug=False)

    class _Child:
        def __init__(self):
            self._exec_ctx = SimpleNamespace(
                workspace_root=None,
                subagent_depth=1,
                metadata={
                    "run_telemetry": {
                        "parent_model_requested_tool_calls": 3,
                        "subagent_tool_calls": 2,
                    }
                },
            )
            self._last_log_path = None
            self._session_id = "child"

        async def run(self, prompt):
            return "done"

    agent._run_factory = SimpleNamespace(
        create_child_runtime=AsyncMock(return_value=_Child())
    )
    monkeypatch.setattr(
        "copanion.tools.subagent._write_subagent_report",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        "copanion.tools.subagent._record_subagent_report_path",
        lambda *args, **kwargs: "",
    )

    await AgentTool(agent).execute(prompt="inspect", description="inspect")

    assert agent._exec_ctx.metadata["subagent_tool_calls"] == 5


async def test_tool_schema_has_no_enum() -> None:
    """The tool schema should NOT have an enum constraint on agent_type."""
    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[], debug=False)
    tool = AgentTool(agent)
    schema = tool.input_schema
    props = schema["properties"]

    assert "agent_type" not in props
    assert props["read_only"]["type"] == "boolean"
    assert props["system_prompt"]["type"] == "string"
    assert "prompt" in schema.get("required", [])
    assert "read_only" not in schema.get("required", [])


async def test_full_e2e_spawn_with_read_only(tmp_path: Path) -> None:
    """End-to-end: parent spawns read_only subagent, gets result back."""
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    script = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "tc1",
                    "name": "spawn_subagent",
                    "input": {
                        "read_only": True,
                        "system_prompt": "You are a research assistant.",
                        "description": "research papers",
                        "prompt": "Find the top 3 papers on LLM agents.",
                    },
                }
            ],
            "usage": {},
        },
        "Found 3 papers: Paper A, Paper B, Paper C",
        "Here are the top 3 papers I found via my research assistant.",
    ]
    llm = _ScriptedLLM(script)

    agent = Agent(llm, tools=[_WriteTool(), _SearchTool()], max_steps=5, debug=False)
    result = await agent.run("Find papers on LLM agents")
    assert "top 3 papers" in result

    tool_msgs = [m for m in agent.context.conversation_history if m.role.value == "tool"]
    assert any("Paper A" in m.content for m in tool_msgs)


async def test_full_e2e_spawn_with_custom_system_prompt(tmp_path: Path) -> None:
    """End-to-end: parent spawns subagent with custom system_prompt."""
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)

    script = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "tc1",
                    "name": "spawn_subagent",
                    "input": {
                        "system_prompt": "You are a step-by-step planner. Return numbered steps only.",
                        "description": "plan migration",
                        "prompt": "Plan the migration from Python 3.8 to 3.12.",
                    },
                }
            ],
            "usage": {},
        },
        "1. Update setup.py\n2. Fix deprecated APIs\n3. Run tests",
        "Migration plan ready.",
    ]
    llm = _ScriptedLLM(script)

    agent = Agent(llm, tools=[], max_steps=5, debug=False)
    result = await agent.run("Plan our Python migration")
    assert "Migration plan" in result


async def test_depth_limit_with_new_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Depth limit works with the new API (no agent_type)."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_MAX_SUBAGENT_DEPTH", "2")

    llm = _ScriptedLLM([])
    agent = Agent(llm, tools=[], debug=False)
    agent._exec_ctx.subagent_depth = 2

    tool = AgentTool(agent)
    with pytest.raises(ToolExecutionError, match="Maximum subagent depth"):
        await tool.execute(
            prompt="do something",
            read_only=False,
            system_prompt="You are helpful.",
        )
