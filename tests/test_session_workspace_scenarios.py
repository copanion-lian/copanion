from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from copanion.core.agent import Agent
from copanion.core.context import MessageRole
from copanion.core.session_runtime import (
    ensure_session,
    get_or_create_current_session_id,
    new_session_id,
    set_current_session_id,
)
from copanion.core.agent_types import build_subagent_config
from copanion.core.plan import TaskPlan
from copanion.tools.base import BaseTool


class _NoopLLM:
    def validate_config(self) -> bool:
        return True


class _WorkspaceJudgeLLM(_NoopLLM):
    def __init__(self, *, reuse: bool, confidence: float = 0.9, scope: str = "workspace_edit"):
        self.reuse = reuse
        self.confidence = confidence
        self.scope = scope
        self.calls = []

    async def call(self, **kwargs):
        self.calls.append(kwargs)
        if "The target workspace is fixed" in str(
            kwargs.get("system_prompt") or ""
        ):
            return {
                "content": json.dumps({
                    "request_kind": "continuation",
                    "scope": self.scope,
                    "rationale": "scope for selected target",
                })
            }
        return {
            "content": json.dumps({
                "request_kind": "continuation" if self.reuse else "new_task",
                "reuse": self.reuse,
                "workspace_index": 0 if self.reuse else None,
                "confidence": self.confidence,
                "scope": self.scope,
                "rationale": "semantic continuation verdict from test judge",
            })
        }


class _SelectByKeywordJudgeLLM(_NoopLLM):
    """Continuation judge that reuses whichever offered candidate workspace has
    a keyword in its metadata, returning that candidate's ``index``.

    Generic stand-in: it parses the candidate list out of the judge prompt and
    matches semantically by keyword, so the test exercises selecting the right
    workspace among several rather than hard-coding an order.
    """

    def __init__(self, keyword: str, *, confidence: float = 0.9, scope: str = "workspace_edit"):
        self.keyword = keyword.lower()
        self.confidence = confidence
        self.scope = scope
        self.calls = []

    async def call(self, **kwargs):
        self.calls.append(kwargs)
        user_msg = (kwargs.get("messages") or [{}])[0].get("content", "")
        idx = None
        try:
            start = user_msg.index("[")
            end = user_msg.rindex("]") + 1
            listed = json.loads(user_msg[start:end])
            for item in listed:
                blob = " ".join(
                    str(item.get(k, ""))
                    for k in ("title", "initial_request", "latest_request")
                ).lower()
                if self.keyword in blob:
                    idx = item.get("index")
                    break
        except (ValueError, json.JSONDecodeError):
            idx = None
        return {
            "content": json.dumps({
                "request_kind": "continuation" if idx is not None else "new_task",
                "reuse": idx is not None,
                "workspace_index": idx,
                "confidence": self.confidence,
                "scope": self.scope,
                "rationale": "keyword match from test judge",
            })
        }


class _FailingStringTool(BaseTool):
    @property
    def name(self) -> str:
        return "execute_command"

    @property
    def description(self) -> str:
        return "fake command tool"

    @property
    def input_schema(self):
        return {}

    async def execute(self, **kwargs) -> str:
        return "Command failed with code 1\n\nError: bad flag"


class _NoCallLLM(_NoopLLM):
    async def call(self, **kwargs):
        raise AssertionError("reflection judge should not be called")


class _DirectPlannerLLM(_NoopLLM):
    _INJECTED_MSG_PREFIXES = ()

    def __init__(self):
        self.calls = []

    async def call(self, **kwargs):
        self.calls.append(kwargs)
        return {"content": "DIRECT", "usage": {}}


class _PassingSkillExecutor:
    class _Registry:
        def list_skills(self):
            return []

    registry = _Registry()
    _activated_stages = {"13-final"}

    def get_active_skill(self):
        return None

    def has_history(self):
        return True

    def get_critical_unvisited_stages(self):
        return []

    def validate_completion(self, *, reason: str = "validation"):
        return None


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.utils.config import get_settings

    settings = get_settings()
    settings.file_base_path = str(tmp_path)
    yield settings


@pytest.mark.asyncio
async def test_multi_turn_followup_reuses_same_task_workspace(tmp_path: Path):
    llm = _WorkspaceJudgeLLM(reuse=True, scope="answer_only")
    agent = Agent(llm, tools=[], debug=False)
    agent.set_session_id("session_followup")

    await agent._resolve_and_apply_workspace("Build a tiny report about retrieval errors")
    first_root = agent._exec_ctx.workspace_root
    first_task = agent._exec_ctx.task_id

    await agent._resolve_and_apply_workspace("Add one more section to the same report")

    assert agent._exec_ctx.workspace_root == first_root
    assert agent._exec_ctx.task_id == first_task
    assert first_root is not None
    assert Path(first_root).name.startswith("T001__")
    assert llm.calls, "active workspace reuse should be decided by the judge"
    assert agent._exec_ctx.metadata["workspace_continuation_scope"] == "answer_only"


@pytest.mark.asyncio
async def test_unrelated_turn_gets_fresh_workspace_even_with_active_workspace(tmp_path: Path):
    agent = Agent(_WorkspaceJudgeLLM(reuse=False), tools=[], debug=False)
    agent.set_session_id("session_unrelated")

    await agent._resolve_and_apply_workspace("Build a tiny report about retrieval errors")
    first_root = agent._exec_ctx.workspace_root

    await agent._resolve_and_apply_workspace("Create a separate benchmark runner")

    assert agent._exec_ctx.workspace_root != first_root
    assert agent._exec_ctx.task_id != "T001"


@pytest.mark.asyncio
async def test_forced_cwd_existing_task_workspace_is_reuse(
    tmp_path: Path,
    _isolated_settings,
    monkeypatch,
):
    target = tmp_path / "sessions/session_forced/workspaces/T001__existing"
    target.mkdir(parents=True)
    (target / "task.json").write_text(json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
        "initial_request": "Existing task",
        "workspace_root": str(target),
    }), encoding="utf-8")
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    agent.set_session_id("session_forced")
    agent._exec_ctx.cwd = str(target)
    previous_mode = _isolated_settings.workspace_resolution
    _isolated_settings.workspace_resolution = "cwd"
    monkeypatch.setattr(
        "copanion.core.agent.get_settings",
        lambda: _isolated_settings,
    )
    try:
        await agent._resolve_and_apply_workspace("Continue existing task")
    finally:
        _isolated_settings.workspace_resolution = previous_mode

    assert agent._exec_ctx.workspace_root == str(target)
    assert agent._exec_ctx.metadata["workspace_source"] == "active_task_reuse"
    assert agent._exec_ctx.metadata["accepted_workspace_root"] == str(target)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_text", "request_kind", "expected_scope"),
    [
        ("Hello there", "standalone_social", "new_task"),
        ("Start a separate benchmark", "new_task", "new_task"),
        ("Could you help?", "ambiguous", "ambiguous"),
    ],
)
async def test_forced_cwd_classifies_current_request_without_resuming(
    tmp_path: Path,
    task_text: str,
    request_kind: str,
    expected_scope: str,
):
    class _FixedTargetJudgeLLM(_NoopLLM):
        async def call(self, **kwargs):
            return {"content": json.dumps({
                "request_kind": request_kind,
                "scope": expected_scope,
                "rationale": "current request is not a continuation",
            })}

    target = tmp_path / "selected"
    target.mkdir()
    (target / "task.json").write_text(json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
        "workspace_root": str(target),
    }), encoding="utf-8")
    (target / "turns.jsonl").write_text(
        json.dumps({"request": "prior task"}) + "\n",
        encoding="utf-8",
    )
    agent = Agent(_FixedTargetJudgeLLM(), tools=[], debug=False)
    agent._exec_ctx.workspace_root = str(target)
    agent._exec_ctx.metadata.update({
        "_workspace_scope_pending": True,
        "accepted_workspace_root": str(target),
        "current_request_kind": "continuation",
    })
    agent._exec_ctx.task_id = "T001"
    agent._current_plan = TaskPlan(goal="Prior task")

    await agent._resolve_pending_workspace_scope(task_text)

    assert agent._exec_ctx.workspace_root == str(target)
    assert agent._exec_ctx.metadata["current_request_kind"] == request_kind
    assert agent._exec_ctx.metadata["workspace_continuation_scope"] == expected_scope
    assert agent._exec_ctx.task_id is None
    assert agent._current_plan is None
    assert agent._exec_ctx.usage_ledger_binding is None
    turns = (target / "turns.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(turns) == 1


@pytest.mark.asyncio
async def test_fixed_target_attaches_usage_ledger_only_after_continuation(
    tmp_path: Path,
):
    target = tmp_path / "selected"
    target.mkdir()
    (target / "task.json").write_text(json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
        "workspace_root": str(target),
    }), encoding="utf-8")
    agent = Agent(
        _WorkspaceJudgeLLM(reuse=True, scope="pipeline_resume"),
        tools=[],
        debug=False,
    )
    agent._exec_ctx.workspace_root = str(target)
    agent._exec_ctx.task_id = "T001"
    agent._exec_ctx.metadata.update({
        "_workspace_scope_pending": True,
        "accepted_workspace_root": str(target),
    })

    assert agent._exec_ctx.usage_ledger_binding is None
    await agent._resolve_pending_workspace_scope("Resume remaining stages")

    binding = agent._exec_ctx.usage_ledger_binding
    assert binding is not None
    assert binding.task_id == "T001"
    assert binding.logical_task_uuid == "a" * 32


def test_multiple_workspace_paths_require_semantic_target_selection(
    tmp_path: Path,
):
    first = tmp_path / "T001__first"
    second = tmp_path / "T002__second"
    for task_id, workspace in (("T001", first), ("T002", second)):
        workspace.mkdir()
        (workspace / "task.json").write_text(json.dumps({
            "task_id": task_id,
            "logical_task_uuid": task_id.lower().ljust(32, "0"),
            "workspace_root": str(workspace),
        }), encoding="utf-8")
    agent = Agent(_NoopLLM(), tools=[], debug=False)

    selected = agent._detect_explicit_workspace_target(
        f"Compare {first} with {second}",
        str(tmp_path),
    )

    assert selected is None


def test_declared_workspace_target_precedes_other_mentioned_paths(
    tmp_path: Path,
):
    target = tmp_path / "T001__target"
    source = tmp_path / "T002__source"
    for task_id, workspace in (("T001", target), ("T002", source)):
        workspace.mkdir()
        (workspace / "task.json").write_text(json.dumps({
            "task_id": task_id,
            "logical_task_uuid": task_id.lower().ljust(32, "0"),
            "workspace_root": str(workspace),
        }), encoding="utf-8")
    agent = Agent(_NoopLLM(), tools=[], debug=False)

    selected = agent._detect_explicit_workspace_target(
        f"workspace={target} compare against {source}",
        str(tmp_path),
    )

    assert selected == str(target)


@pytest.mark.asyncio
async def test_current_request_intent_controls_workspace_reuse(tmp_path: Path):
    class _IntentJudgeLLM(_NoopLLM):
        def __init__(self):
            self.calls = []

        async def call(self, **kwargs):
            self.calls.append(kwargs)
            prompt = (kwargs.get("messages") or [{}])[0].get("content", "")
            request = prompt.split("## New user request\n", 1)[-1].split(
                "\n\nWhich workspace", 1
            )[0].strip()
            if request == "Hi!":
                # Contradictory reuse=true must fail closed because current
                # request intent is social, not continuation.
                decision = {
                    "request_kind": "standalone_social",
                    "reuse": True,
                    "workspace_index": 0,
                    "confidence": 0.99,
                    "scope": "pipeline_resume",
                    "rationale": "social turn",
                }
            elif request == "Start a separate benchmark":
                decision = {
                    "request_kind": "new_task",
                    "reuse": False,
                    "workspace_index": None,
                    "confidence": 0.99,
                    "scope": "new_task",
                    "rationale": "separate objective",
                }
            elif request == "Could you help?":
                decision = {
                    "request_kind": "ambiguous",
                    "reuse": False,
                    "workspace_index": None,
                    "confidence": 0.5,
                    "scope": "ambiguous",
                    "rationale": "no target task established",
                }
            elif request == "Maybe continue?":
                decision = {
                    "request_kind": "continuation",
                    "reuse": False,
                    "workspace_index": None,
                    "confidence": 0.4,
                    "scope": "pipeline_resume",
                    "rationale": "continuation target not established",
                }
            else:
                decision = {
                    "request_kind": "continuation",
                    "reuse": True,
                    "workspace_index": 0,
                    "confidence": 0.95,
                    "scope": (
                        "pipeline_resume"
                        if "remaining stages" in request
                        else "workspace_edit"
                    ),
                    "rationale": "current request continues prior work",
                }
            return {"content": json.dumps(decision)}

    class _ResumeProbe:
        def __init__(self):
            self.resume_calls = []

        def bind_workspace_scope(self, path):
            pass

        def reset_live_state(self):
            pass

        def run_resume_transition_hook(self, workspace=None):
            self.resume_calls.append(workspace)
            return "resume prior workflow"

    judge = _IntentJudgeLLM()
    agent = Agent(judge, tools=[], debug=False)
    agent.set_session_id("session_greeting")
    resume_probe = _ResumeProbe()
    agent.skill_executor = resume_probe

    await agent._resolve_and_apply_workspace("Run a long research workflow")
    first_root = agent._exec_ctx.workspace_root
    judge.calls.clear()
    resume_probe.resume_calls.clear()
    agent._exec_ctx.metadata.update({
        "resume_status_advisory": "stale prior workflow",
        "resume_status_workspace": first_root,
    })

    await agent._resolve_and_apply_workspace("Hi!")

    assert judge.calls
    assert resume_probe.resume_calls == []
    assert agent._exec_ctx.workspace_root != first_root
    assert agent._exec_ctx.metadata["workspace_source"] == "session_task_workspace"
    assert agent._exec_ctx.metadata["workspace_continuation_scope"] == "new_task"
    assert "resume_status_advisory" not in agent._exec_ctx.metadata

    scenarios = (
        ("Start a separate benchmark", None, "new_task"),
        ("Could you help?", None, "ambiguous"),
        ("Maybe continue?", None, "ambiguous"),
        ("Add one section to the report", first_root, "workspace_edit"),
        ("Resume the remaining stages", first_root, "pipeline_resume"),
    )
    for request, expected_workspace, expected_scope in scenarios:
        chosen, _, scope = await agent._judge_workspace_continuation(
            task=request,
            candidate_workspaces=[first_root],
        )
        assert chosen == expected_workspace
        assert scope == expected_scope
        if request == "Maybe continue?":
            assert agent._exec_ctx.metadata["current_request_kind"] == "ambiguous"


@pytest.mark.asyncio
async def test_planner_treats_hydrated_history_as_context_not_resume_authority():
    llm = _NoCallLLM()
    agent = Agent(llm, tools=[], debug=False)
    agent.context.add_message(
        MessageRole.USER,
        "Run a long auto-research workflow",
        metadata={"source": "hydration"},
    )
    agent.context.add_message(
        MessageRole.ASSISTANT,
        "The workflow was interrupted and remains unfinished.",
        metadata={"source": "hydration"},
    )
    agent.context.add_message(MessageRole.USER, "Hi")
    agent._exec_ctx.metadata["current_request_kind"] = "standalone_social"

    await agent._maybe_plan_first("Hi", "")

    assert agent._first_step_was_direct is True
    assert agent._current_plan is None


@pytest.mark.asyncio
async def test_planner_cannot_rediscover_after_workspace_selection(tmp_path: Path):
    llm = _DirectPlannerLLM()
    agent = Agent(llm, tools=[], debug=False)
    agent._exec_ctx.workspace_root = str(tmp_path)
    agent._exec_ctx.metadata.update({
        "current_request_kind": "continuation",
        "workspace_continuation_scope": "pipeline_resume",
    })

    await agent._maybe_plan_first("Resume the remaining stages", "")

    planner_prompt = llm.calls[0]["system_prompt"]
    assert f"Resolved workspace: `{tmp_path}`" in planner_prompt
    assert "Do not call\n`list_workspaces`" in planner_prompt
    assert "do not switch\nto a different prior task" in planner_prompt


def test_workspace_target_requires_durable_task_identity(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    empty = tmp_path / "sessions/s/workspaces/T001__empty"
    empty.mkdir(parents=True)
    valid = tmp_path / "sessions/s/workspaces/T002__valid"
    valid.mkdir(parents=True)
    (valid / "task.json").write_text(json.dumps({
        "task_id": "T002",
        "logical_task_uuid": "a" * 32,
    }), encoding="utf-8")

    assert not agent._is_task_workspace_dir(str(empty), str(tmp_path))
    assert agent._is_task_workspace_dir(str(valid), str(tmp_path))


@pytest.mark.asyncio
async def test_selected_continuation_rejects_target_changing_tool(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    agent._exec_ctx.workspace_root = str(first)
    agent._exec_ctx.metadata.update({
        "current_request_kind": "continuation",
        "workspace_source": "active_task_reuse",
        "accepted_workspace_root": str(first),
    })

    result = await agent.tools["set_current_workspace"].execute(
        path=str(second),
        rationale="switch targets",
    )
    clear_result = await agent.tools["set_current_workspace"].execute(
        path=None,
        rationale="clear target",
    )
    same_result = await agent.tools["set_current_workspace"].execute(
        path=str(first),
        rationale="same target",
    )

    payload = json.loads(result)
    clear_payload = json.loads(clear_result)
    same_payload = json.loads(same_result)
    assert payload["status"] == "error"
    assert clear_payload["status"] == "error"
    assert same_payload["status"] == "ok"
    assert agent._exec_ctx.workspace_root == str(first)
    assert agent._exec_ctx.metadata["workspace_source"] == "active_task_reuse"


@pytest.mark.asyncio
async def test_followup_binds_to_matching_prior_workspace_among_several(tmp_path: Path):
    """A follow-up continues the task it semantically matches, even when the
    most-recent active workspace belongs to a different prior task."""
    session_id = "session_multi_candidate"

    a1 = Agent(_WorkspaceJudgeLLM(reuse=False), tools=[], debug=False)
    a1.set_session_id(session_id)
    await a1._resolve_and_apply_workspace("Build a tiny report about retrieval errors")
    report_ws = a1._exec_ctx.workspace_root
    (Path(report_ws) / "report.md").write_text("# report", encoding="utf-8")

    a2 = Agent(_WorkspaceJudgeLLM(reuse=False), tools=[], debug=False)
    a2.set_session_id(session_id)
    await a2._resolve_and_apply_workspace("Create a separate benchmark runner")
    bench_ws = a2._exec_ctx.workspace_root
    (Path(bench_ws) / "runner.py").write_text("print(1)", encoding="utf-8")
    assert report_ws != bench_ws

    # The most recent active workspace is the benchmark one, but the request
    # continues the earlier retrieval-errors report.
    judge = _SelectByKeywordJudgeLLM("retrieval")
    follow = Agent(judge, tools=[], debug=False)
    follow.set_session_id(session_id)
    await follow._resolve_and_apply_workspace("Add a conclusion to the retrieval errors writeup")

    assert judge.calls, "the multi-candidate judge should be consulted"
    assert follow._exec_ctx.workspace_root == report_ws
    assert follow._exec_ctx.metadata["workspace_source"] == "active_task_reuse"


@pytest.mark.asyncio
async def test_new_unrelated_task_resets_carried_over_active_skill(tmp_path: Path):
    """A new, non-continuation top-level turn must not inherit the prior task's
    active skill (which would otherwise run its workflow on an unrelated turn)."""

    class _MiniSkillExecutor:
        def __init__(self):
            self._active_skill = None

        def get_active_skill(self):
            return self._active_skill

        def reset_live_state(self):
            self._active_skill = None

        def bind_workspace_scope(self, path):
            pass

    agent = Agent(_WorkspaceJudgeLLM(reuse=False), tools=[], debug=False)
    agent.set_session_id("session_skill_reset")
    agent.skill_executor = _MiniSkillExecutor()

    await agent._resolve_and_apply_workspace("Build a tiny report about retrieval errors")
    # Simulate an orchestrator skill left active by the prior task.
    agent.skill_executor._active_skill = SimpleNamespace(name="auto-research")
    assert agent.skill_executor.get_active_skill() is not None

    await agent._resolve_and_apply_workspace("Create a separate benchmark runner")

    assert agent.skill_executor.get_active_skill() is None
    assert agent._exec_ctx.workspace_root is not None
    assert Path(agent._exec_ctx.workspace_root).name.startswith("T002__")


class _MiniSkillExecutor:
    """Minimal skill-executor stand-in that tracks the active skill and whether
    ``reset_live_state`` was invoked."""

    def __init__(self):
        self._active_skill = None
        self.reset_calls = 0
        self.workspace_scope = None

    def get_active_skill(self):
        return self._active_skill

    def reset_live_state(self):
        self._active_skill = None
        self.reset_calls += 1

    def bind_workspace_scope(self, path):
        self.workspace_scope = path


@pytest.mark.asyncio
async def test_reused_workspace_non_resume_scope_resets_stale_skill(tmp_path: Path):
    """A follow-up that reuses a prior workspace for a substantive edit (scope
    ``workspace_edit``) must drop a stale orchestrator skill left active by the
    previous run, so that skill's completion contract cannot hijack the
    request (the "improve the paper" -> stuck-in-latex-export bug)."""
    agent = Agent(_WorkspaceJudgeLLM(reuse=True, scope="workspace_edit"), tools=[], debug=False)
    agent.set_session_id("session_reuse_reset")
    agent.skill_executor = _MiniSkillExecutor()

    await agent._resolve_and_apply_workspace("Draft a paper about persona drift")
    first_root = agent._exec_ctx.workspace_root

    # Prior run left a formatting/export orchestrator skill active.
    agent.skill_executor._active_skill = SimpleNamespace(name="research-latex-export")
    agent.skill_executor.reset_calls = 0  # isolate the follow-up turn

    await agent._resolve_and_apply_workspace(
        "Improve the paper by addressing these five reviewer weaknesses"
    )

    assert agent._exec_ctx.workspace_root == first_root  # reused, not a new task
    assert agent._exec_ctx.metadata["workspace_source"] == "active_task_reuse"
    assert agent.skill_executor.get_active_skill() is None
    assert agent.skill_executor.reset_calls == 1
    assert agent.skill_executor.workspace_scope == first_root


@pytest.mark.asyncio
async def test_reused_workspace_pipeline_resume_keeps_active_skill(tmp_path: Path):
    """A deliberate resume of the prior workflow (scope ``pipeline_resume``)
    must keep the active skill so the multi-stage pipeline can continue."""
    agent = Agent(_WorkspaceJudgeLLM(reuse=True, scope="pipeline_resume"), tools=[], debug=False)
    agent.set_session_id("session_reuse_keep")
    agent.skill_executor = _MiniSkillExecutor()

    await agent._resolve_and_apply_workspace("Run the auto-research pipeline on persona drift")
    first_root = agent._exec_ctx.workspace_root

    active = SimpleNamespace(name="auto-research")
    agent.skill_executor._active_skill = active
    agent.skill_executor.reset_calls = 0  # isolate the follow-up turn

    await agent._resolve_and_apply_workspace("Continue the auto-research and finish the remaining stages")

    assert agent._exec_ctx.workspace_root == first_root
    assert agent._exec_ctx.metadata["workspace_source"] == "active_task_reuse"
    assert agent.skill_executor.get_active_skill() is active
    assert agent.skill_executor.reset_calls == 0


@pytest.mark.asyncio
async def test_explicit_path_reuse_resets_stale_skill(tmp_path: Path):
    """Naming an existing workspace binds it directly while semantic scope
    still distinguishes an edit from a pipeline resume. A path-named edit must
    reset a stale orchestrator skill instead of inheriting its completion
    contract."""
    # The explicit path controls workspace selection. The judge classifies only
    # how this turn uses that workspace, which is ``workspace_edit`` here.
    agent = Agent(_WorkspaceJudgeLLM(reuse=False), tools=[], debug=False)
    agent.set_session_id("session_explicit_path_reset")
    agent.skill_executor = _MiniSkillExecutor()

    await agent._resolve_and_apply_workspace("Draft a paper about persona drift")
    first_root = agent._exec_ctx.workspace_root

    agent.skill_executor._active_skill = SimpleNamespace(name="research-latex-export")
    agent.skill_executor.reset_calls = 0  # isolate the follow-up turn
    agent.llm_client.calls.clear()

    await agent._resolve_and_apply_workspace(
        f"Rework the deliverables in {first_root} to address reviewer weaknesses"
    )
    await agent._resolve_pending_workspace_scope(
        f"Rework the deliverables in {first_root} to address reviewer weaknesses"
    )

    assert len(agent.llm_client.calls) == 1
    assert "The target workspace is fixed" in (
        agent.llm_client.calls[0]["system_prompt"]
    )
    assert agent._exec_ctx.workspace_root == first_root  # bound to the named path
    assert agent._exec_ctx.metadata["workspace_source"] == "active_task_reuse"
    assert agent._exec_ctx.metadata["workspace_continuation_scope"] == "workspace_edit"
    assert agent.skill_executor.get_active_skill() is None
    assert agent.skill_executor.reset_calls == 1


@pytest.mark.asyncio
async def test_explicit_path_pipeline_resume_keeps_active_skill(tmp_path: Path):
    agent = Agent(
        _WorkspaceJudgeLLM(reuse=True, scope="pipeline_resume"),
        tools=[],
        debug=False,
    )
    agent.set_session_id("session_explicit_path_resume")
    agent.skill_executor = _MiniSkillExecutor()
    await agent._resolve_and_apply_workspace("Run a research workflow")
    workspace = agent._exec_ctx.workspace_root
    active = SimpleNamespace(name="auto-research")
    agent.skill_executor._active_skill = active
    agent.skill_executor.reset_calls = 0

    request = f"Resume the remaining workflow stages in {workspace}"
    await agent._resolve_and_apply_workspace(request)
    await agent._resolve_pending_workspace_scope(request)

    assert agent._exec_ctx.metadata["workspace_continuation_scope"] == (
        "pipeline_resume"
    )
    assert agent.skill_executor.get_active_skill() is active
    assert agent.skill_executor.reset_calls == 0


@pytest.mark.asyncio
async def test_workspace_resolution_failure_drops_stale_authority(
    tmp_path: Path,
    monkeypatch,
):
    agent = Agent(_WorkspaceJudgeLLM(reuse=False), tools=[], debug=False)
    agent.set_session_id("session_resolution_failure")
    agent.skill_executor = _MiniSkillExecutor()
    await agent._resolve_and_apply_workspace("Build the first report")
    prior_workspace = agent._exec_ctx.workspace_root
    assert prior_workspace is not None
    agent.skill_executor._active_skill = SimpleNamespace(name="auto-research")

    monkeypatch.setattr(
        "copanion.core.agent.reserve_task_workspace",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk failed")),
    )
    await agent._resolve_and_apply_workspace("Start a separate task")

    assert agent._exec_ctx.workspace_root is None
    assert agent._exec_ctx.task_id is None
    assert agent._exec_ctx.usage_ledger_binding is None
    assert agent._exec_ctx.metadata["workspace_source"] == "workspace_unresolved"
    assert agent._exec_ctx.metadata["current_request_kind"] == "ambiguous"
    assert agent._exec_ctx.cwd != prior_workspace
    assert agent.skill_executor.get_active_skill() is None


@pytest.mark.asyncio
async def test_new_task_never_runs_prior_workspace_resume_hook(tmp_path: Path):
    class _ResumeProbe(_MiniSkillExecutor):
        def __init__(self):
            super().__init__()
            self.resume_calls = []

        def run_resume_transition_hook(self, workspace=None):
            self.resume_calls.append(workspace)
            return "prior workflow advisory"

    agent = Agent(_WorkspaceJudgeLLM(reuse=False), tools=[], debug=False)
    agent.set_session_id("session_new_task_hook")
    probe = _ResumeProbe()
    agent.skill_executor = probe
    await agent._resolve_and_apply_workspace("Build the first report")
    probe.resume_calls.clear()

    await agent._resolve_and_apply_workspace("Thanks for the help")

    assert probe.resume_calls == []
    assert agent._exec_ctx.metadata["workspace_continuation_scope"] == "new_task"
    assert "resume_status_advisory" not in agent._exec_ctx.metadata


@pytest.mark.asyncio
async def test_unused_task_workspace_is_reaped_at_task_end(tmp_path: Path):
    """A chat/Q&A turn that writes no output leaves no workspace behind."""
    import time as _time

    agent = Agent(_NoopLLM(), tools=[], debug=False)
    agent.set_session_id("session_chat")

    await agent._resolve_and_apply_workspace("What is the capital of France?")
    workspace = agent._exec_ctx.workspace_root
    assert workspace is not None
    assert Path(workspace).is_dir()  # allocated up front for the turn
    assert agent._reapable_workspace is not None

    await agent._finalize_task(
        task="What is the capital of France?",
        outcome="Paris.",
        step=1,
        tool_call_count=0,
        start_time=_time.time(),
        success=True,
    )

    # The unused workspace and its manifest entry are gone.
    assert not Path(workspace).exists()
    assert agent._reapable_workspace is None
    status_path = tmp_path / "sessions" / "session_chat" / "status.json"
    status = json.loads(status_path.read_text())
    assert status.get("task_workspaces", {}) == {}
    assert status.get("active_workspace_root") is None


@pytest.mark.asyncio
async def test_task_with_output_is_not_reaped_at_task_end(tmp_path: Path):
    """A turn that writes a deliverable keeps its workspace and manifest."""
    import time as _time

    agent = Agent(_NoopLLM(), tools=[], debug=False)
    agent.set_session_id("session_work")

    await agent._resolve_and_apply_workspace("Build a tiny report about retrieval errors")
    workspace = agent._exec_ctx.workspace_root
    assert workspace is not None
    # Simulate the task producing real output.
    (Path(workspace) / "report.md").write_text("# findings", encoding="utf-8")

    await agent._finalize_task(
        task="Build a tiny report about retrieval errors",
        outcome="Report written.",
        step=2,
        tool_call_count=3,
        start_time=_time.time(),
        success=True,
    )

    assert Path(workspace).is_dir()
    assert (Path(workspace) / "report.md").exists()
    assert agent._reapable_workspace is None
    status = json.loads((tmp_path / "sessions" / "session_work" / "status.json").read_text())
    assert status["active_workspace_root"] == workspace


def test_switching_session_id_swaps_live_conversation_context(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False)

    agent.set_session_id("session_alpha")
    agent.context.add_message(MessageRole.USER, "alpha task")
    alpha_tracker = object()
    agent._cache_tracker = alpha_tracker

    agent.set_session_id("session_beta")

    assert agent.context.get_conversation_history() == []
    assert agent._cache_tracker is None
    agent.context.add_message(MessageRole.USER, "beta task")

    agent.set_session_id("session_alpha")

    assert [m["content"] for m in agent.context.get_conversation_history()] == ["alpha task"]
    assert agent._cache_tracker is alpha_tracker

    agent.set_session_id("session_beta")

    assert [m["content"] for m in agent.context.get_conversation_history()] == ["beta task"]


@pytest.mark.asyncio
async def test_followup_hydrates_active_workspace_from_session_status(tmp_path: Path):
    first = Agent(_WorkspaceJudgeLLM(reuse=True), tools=[], debug=False)
    first.set_session_id("session_hydrate")
    await first._resolve_and_apply_workspace("Build a tiny report about retrieval errors")
    first_root = first._exec_ctx.workspace_root

    second_llm = _WorkspaceJudgeLLM(reuse=True)
    second = Agent(second_llm, tools=[], debug=False)
    second.set_session_id("session_hydrate")
    await second._resolve_and_apply_workspace("Add one more section")

    assert second._exec_ctx.workspace_root == first_root
    assert second._exec_ctx.task_id == "T001"
    assert second_llm.calls, "fresh agent should judge the hydrated active workspace"
    turns = (Path(first_root) / "turns.jsonl").read_text().strip().splitlines()
    assert len(turns) == 2
    assert json.loads(turns[-1])["request"] == "Add one more section"


@pytest.mark.asyncio
async def test_auto_research_interactive_refinement_keeps_one_session_workspace(tmp_path: Path):
    session_id = "session_auto_research_refinement"
    initial_task = (
        "[auto research] Write a research paper on calibrated uncertainty "
        "protocols for LLM-based scientific hypothesis generation. Target "
        "venue: ACL 2026."
    )
    refinement_turns = [
        "Please narrow the claim to testable hypothesis generation and add a stronger related-work section.",
        "Add an experiment plan with public datasets, baselines, and statistical aggregation.",
        "Now revise the paper framing so the contribution is a general uncertainty protocol, not a domain-specific benchmark.",
    ]

    first = Agent(_WorkspaceJudgeLLM(reuse=True), tools=[], debug=False)
    first.set_session_id(session_id)
    await first._resolve_and_apply_workspace(initial_task)
    paper_workspace = first._exec_ctx.workspace_root

    assert paper_workspace is not None
    assert Path(paper_workspace).name.startswith("T001__")
    assert "calibrated" in Path(paper_workspace).name

    for turn in refinement_turns:
        agent = Agent(_WorkspaceJudgeLLM(reuse=True), tools=[], debug=False)
        agent.set_session_id(session_id)
        await agent._resolve_and_apply_workspace(turn)
        assert agent._exec_ctx.workspace_root == paper_workspace
        assert agent._exec_ctx.task_id == "T001"
        assert agent._exec_ctx.metadata["workspace_source"] == "active_task_reuse"

    turns = (Path(paper_workspace) / "turns.jsonl").read_text().strip().splitlines()
    assert len(turns) == 1 + len(refinement_turns)
    assert json.loads(turns[0])["request"] == initial_task
    assert json.loads(turns[-1])["request"] == refinement_turns[-1]

    manifest = json.loads((Path(paper_workspace) / "task.json").read_text())
    assert manifest["initial_request"] == initial_task
    assert manifest["latest_request"] == refinement_turns[-1]

    status = json.loads((tmp_path / "sessions" / session_id / "status.json").read_text())
    assert status["active_task_id"] == "T001"
    assert status["task_workspaces"]["T001"]["workspace_root"] == paper_workspace

    separate = Agent(_WorkspaceJudgeLLM(reuse=False), tools=[], debug=False)
    separate.set_session_id(session_id)
    await separate._resolve_and_apply_workspace(
        "[auto research] Start a different paper on market reflexivity in multi-agent financial simulations."
    )

    assert separate._exec_ctx.workspace_root != paper_workspace
    assert separate._exec_ctx.task_id == "T002"
    status = json.loads((tmp_path / "sessions" / session_id / "status.json").read_text())
    assert status["active_task_id"] == "T002"
    assert status["task_workspaces"]["T001"]["workspace_root"] == paper_workspace
    assert status["task_workspaces"]["T002"]["workspace_root"] == separate._exec_ctx.workspace_root


@pytest.mark.asyncio
async def test_explicit_new_task_allocates_sibling_workspace(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    agent.set_session_id("session_new_task")

    await agent._resolve_and_apply_workspace("Build a tiny report about retrieval errors")
    first_root = agent._exec_ctx.workspace_root

    await agent._resolve_and_apply_workspace("/new_task Build a separate benchmark runner")
    second_root = agent._exec_ctx.workspace_root

    assert first_root != second_root
    assert second_root is not None
    assert Path(second_root).name.startswith("T002__")
    assert Path(second_root).parent == Path(first_root).parent


@pytest.mark.asyncio
async def test_subagent_inherits_session_and_nests_under_parent_workspace(tmp_path: Path):
    parent = Agent(_NoopLLM(), tools=[], debug=False)
    parent.set_session_id("session_subagent")
    await parent._resolve_and_apply_workspace("Write a paper review")

    child = parent.clone_for_subagent(build_subagent_config(), parent._exec_ctx)
    await child._resolve_and_apply_workspace("Verify the citations")

    assert child._session_id == parent._session_id
    assert child._exec_ctx.parent_task_id == parent._exec_ctx.task_id
    assert child._exec_ctx.workspace_root is not None
    assert Path(child._exec_ctx.workspace_root).parent == Path(parent._exec_ctx.workspace_root) / "subagents"
    assert Path(child._exec_ctx.workspace_root).name.startswith("SA001__")


@pytest.mark.asyncio
async def test_subagent_workspace_does_not_replace_human_followup_workspace(tmp_path: Path):
    parent = Agent(_WorkspaceJudgeLLM(reuse=True), tools=[], debug=False)
    parent.set_session_id("session_subagent_followup")
    await parent._resolve_and_apply_workspace("Write a compact research memo")
    parent_root = parent._exec_ctx.workspace_root

    child = parent.clone_for_subagent(build_subagent_config(), parent._exec_ctx)
    await child._resolve_and_apply_workspace("Check the reference list")

    followup = Agent(_WorkspaceJudgeLLM(reuse=True), tools=[], debug=False)
    followup.set_session_id("session_subagent_followup")
    await followup._resolve_and_apply_workspace("Revise the same memo's conclusion")

    assert followup._exec_ctx.workspace_root == parent_root
    assert followup._exec_ctx.task_id == "T001"
    assert followup._exec_ctx.parent_task_id is None


@pytest.mark.asyncio
async def test_semantic_tool_failure_is_recorded_as_failed_event(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[_FailingStringTool()], debug=False)
    agent.set_session_id("session_tool_failure")

    event = await agent._run_one_tool({
        "id": "call_1",
        "name": "execute_command",
        "input": {"command": "python bad.py --missing"},
    })

    assert event.success is False
    assert event.type == "tool_error"
    assert "Command failed with code 1" in (event.error_text or "")
    assert agent.context.action_history[-1].success is False


@pytest.mark.asyncio
async def test_passing_skill_validation_short_circuits_stale_reflection(tmp_path: Path):
    agent = Agent(_NoCallLLM(), tools=[], debug=False)
    agent.set_session_id("session_reflection")
    agent.skill_executor = _PassingSkillExecutor()
    plan = TaskPlan(goal="finish deliverables")
    plan.add_step("Rebuild final bundle", status="done")
    agent._current_plan = plan

    complete, next_action = await agent._completion_reflection_agent.reflect_on_completion(
        "[research] produce a paper",
        "Final bundle is rebuilt and validated.",
        step=12,
        reflection_count=0,
        max_reflections=3,
        tool_call_count=5,
    )

    assert complete is True
    assert next_action is None


@pytest.mark.asyncio
async def test_task_plan_persists_to_workspace_and_session_status(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    agent.set_session_id("session_plan_persist")

    await agent._resolve_and_apply_workspace("Build a long running report")
    workspace = Path(agent._exec_ctx.workspace_root)

    plan = TaskPlan(goal="Build report")
    plan.add_step("Collect evidence", status="doing")
    agent._set_current_plan(plan)

    plan_path = workspace / "plan.json"
    payload = json.loads(plan_path.read_text(encoding="utf-8"))
    assert payload["kind"] == "copanion_task_plan"
    assert payload["plan"]["goal"] == "Build report"
    assert payload["plan"]["steps"][0]["status"] == "doing"

    status = json.loads(
        (tmp_path / "sessions" / "session_plan_persist" / "status.json").read_text()
    )
    assert status["active_plan_path"] == str(plan_path)
    assert status["active_plan_goal"] == "Build report"
    assert status["active_plan_progress"] == "0/1 done"
    assert status["task_workspaces"]["T001"]["plan_path"] == str(plan_path)

    plan.steps[0].status = "done"
    plan.steps[0].result = "Evidence bundle exists"
    agent._set_current_plan(plan)

    status = json.loads(
        (tmp_path / "sessions" / "session_plan_persist" / "status.json").read_text()
    )
    assert status["active_plan_progress"] == "1/1 done"

    agent._clear_current_plan(delete_disk=True)
    assert not plan_path.exists()
    status = json.loads(
        (tmp_path / "sessions" / "session_plan_persist" / "status.json").read_text()
    )
    assert "active_plan_path" not in status
    assert "plan_path" not in status["task_workspaces"]["T001"]


@pytest.mark.asyncio
async def test_fresh_agent_loads_persisted_plan_from_reused_workspace(tmp_path: Path):
    first = Agent(_NoopLLM(), tools=[], debug=False)
    first.set_session_id("session_plan_resume")
    await first._resolve_and_apply_workspace("Build a long running report")
    workspace = first._exec_ctx.workspace_root

    plan = TaskPlan(goal="Build report")
    plan.add_step("Collect evidence", status="done")
    plan.add_step("Draft final report", status="doing")
    first._set_current_plan(plan)

    second = Agent(
        _WorkspaceJudgeLLM(reuse=True, scope="pipeline_resume"),
        tools=[],
        debug=False,
    )
    second.set_session_id("session_plan_resume")
    await second._resolve_and_apply_workspace("Continue the same report")

    assert second._exec_ctx.workspace_root == workspace
    assert second._current_plan is not None
    assert second._current_plan.goal == "Build report"
    assert [s.status for s in second._current_plan.steps] == ["done", "doing"]


@pytest.mark.asyncio
async def test_workspace_edit_does_not_hydrate_prior_durable_plan(tmp_path: Path):
    first = Agent(_NoopLLM(), tools=[], debug=False)
    first.set_session_id("session_plan_edit")
    await first._resolve_and_apply_workspace("Build a long running report")
    workspace = first._exec_ctx.workspace_root
    plan = TaskPlan(goal="Build report")
    plan.add_step("Draft final report", status="doing")
    first._set_current_plan(plan)

    second = Agent(
        _WorkspaceJudgeLLM(reuse=True, scope="workspace_edit"),
        tools=[],
        debug=False,
    )
    second.set_session_id("session_plan_edit")
    await second._resolve_and_apply_workspace("Revise the report title")

    assert second._exec_ctx.workspace_root == workspace
    assert second._current_plan is None
    assert (Path(workspace) / "plan.json").is_file()


@pytest.mark.asyncio
async def test_loaded_plan_adds_reconciliation_hint_until_plan_is_updated(tmp_path: Path):
    first = Agent(_NoopLLM(), tools=[], debug=False)
    first.set_session_id("session_plan_reconcile")
    await first._resolve_and_apply_workspace("Build a long running report")
    workspace = first._exec_ctx.workspace_root

    plan = TaskPlan(goal="Build report")
    plan.add_step("Collect evidence", status="done")
    plan.add_step("Draft final report", status="doing")
    first._set_current_plan(plan)

    second = Agent(
        _WorkspaceJudgeLLM(reuse=True, scope="pipeline_resume"),
        tools=[],
        debug=False,
    )
    second.set_session_id("session_plan_reconcile")
    await second._resolve_and_apply_workspace("Continue and add a risk section")

    second._refresh_dynamic_context_frames(step=1)
    plan_frames = [
        m for m in second.context.conversation_history
        if m.metadata.get("source") == "dynamic_context_frame"
        and m.metadata.get("dynamic_context_frame_key") == "plan"
    ]
    assert len(plan_frames) == 1
    content = plan_frames[0].content
    assert "## Durable Plan Reconciliation" in content
    assert str(Path(workspace) / "plan.json") in content
    assert "`plan_task` to revise or append steps" in content
    assert "## Plan Status" in content

    hint = second._build_dynamic_context_hint()
    assert hint is not None
    assert "Cached Context Frame: Plan" in hint["content"]
    assert "## Durable Plan Reconciliation" not in hint["content"]
    assert "## Plan Status" not in hint["content"]

    second._set_current_plan(second._current_plan)
    second._refresh_dynamic_context_frames(step=2)
    plan_frames = [
        m for m in second.context.conversation_history
        if m.metadata.get("source") == "dynamic_context_frame"
        and m.metadata.get("dynamic_context_frame_key") == "plan"
    ]
    assert len(plan_frames) == 2
    assert "## Durable Plan Reconciliation" in plan_frames[0].content
    assert "## Durable Plan Reconciliation" not in plan_frames[-1].content
    assert "## Plan Status" in plan_frames[-1].content

    hint_after_update = second._build_dynamic_context_hint()
    assert hint_after_update is not None
    assert "## Durable Plan Reconciliation" not in hint_after_update["content"]
    assert "Cached Context Frame: Plan" in hint_after_update["content"]


@pytest.mark.asyncio
async def test_first_step_planner_does_not_overwrite_loaded_plan(tmp_path: Path):
    llm = _DirectPlannerLLM()
    agent = Agent(llm, tools=[], debug=False)
    agent.set_session_id("session_plan_no_overwrite")

    plan = TaskPlan(goal="Loaded durable plan")
    plan.add_step("Continue existing work", status="doing")
    agent._set_current_plan(plan)

    created = await agent._maybe_plan_first("Continue existing work", "")

    assert created is False
    assert len(llm.calls) == 1
    assert "Existing Durable Plan" in llm.calls[0]["system_prompt"]
    assert agent._current_plan is plan
    assert agent._current_plan.goal == "Loaded durable plan"


def test_parallel_new_sessions_do_not_change_current_without_set_current(tmp_path: Path):
    current = set_current_session_id(tmp_path, "session_main", updated_by="test")

    job_a = new_session_id()
    job_b = new_session_id()
    ensure_session(tmp_path, job_a)
    ensure_session(tmp_path, job_b)

    assert get_or_create_current_session_id(tmp_path) == current
    assert (tmp_path / "sessions" / job_a).exists()
    assert (tmp_path / "sessions" / job_b).exists()
    pointer = json.loads((tmp_path / "current_session.json").read_text())
    assert pointer["current_active_session_id"] == "session_main"


def test_agent_init_without_current_session_is_lazy(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False)

    assert agent._session_id.startswith("session_")
    assert not (tmp_path / "current_session.json").exists()
    assert not (tmp_path / "sessions" / agent._session_id).exists()

    agent._materialize_session_for_task()

    pointer = json.loads((tmp_path / "current_session.json").read_text())
    assert pointer["current_active_session_id"] == agent._session_id
    assert pointer["updated_by"] == "agent-task"
    assert (tmp_path / "sessions" / agent._session_id / "status.json").exists()


def test_webui_style_session_switch_can_publish_current(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False)

    agent.set_session_id(
        "session_webui",
        publish_current=True,
        updated_by="webui-task",
    )

    pointer = json.loads((tmp_path / "current_session.json").read_text())
    assert pointer["current_active_session_id"] == "session_webui"
    assert pointer["updated_by"] == "webui-task"


@pytest.mark.asyncio
async def test_concurrent_session_bound_runs_switch_only_inside_run_lock(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    observed = []
    emitters = []

    class Loop:
        async def run_events(self, task, context=None, images=None):
            observed.append((task, agent._session_id))
            emitters.append(agent._exec_ctx.on_tool_event)
            if task == "first":
                first_started.set()
                await release_first.wait()
            yield {"type": "final_result", "content": task, "steps": 1, "tool_calls": 0}

    agent._agent_loop = Loop()
    emit_first = lambda event: None
    emit_second = lambda event: None
    first = asyncio.create_task(
        agent.run("first", session_id="session_first", on_tool_event=emit_first)
    )
    await first_started.wait()
    second = asyncio.create_task(
        agent.run("second", session_id="session_second", on_tool_event=emit_second)
    )
    await asyncio.sleep(0)

    assert agent._session_id == "session_first"
    release_first.set()
    assert await first == "first"
    assert await second == "second"
    assert observed == [
        ("first", "session_first"),
        ("second", "session_second"),
    ]
    assert emitters == [emit_first, emit_second]
    assert agent._exec_ctx.on_tool_event is None


@pytest.mark.asyncio
async def test_a_run_kept_waiting_by_another_one_says_so(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    release_first = asyncio.Event()

    class Loop:
        async def run_events(self, task, context=None, images=None):
            if task == "first":
                await release_first.wait()
            yield {"type": "final_result", "content": task, "steps": 1, "tool_calls": 0}

    agent._agent_loop = Loop()
    seen = {"first": [], "second": []}

    async def run(task):
        async for event in agent.run_stream(task, session_id=f"session_{task}"):
            seen[task].append(event.get("message") or event["type"])

    first = asyncio.create_task(run("first"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(run("second"))
    await asyncio.sleep(0.01)
    assert seen["second"] == ["Waiting for another conversation to finish…"]
    assert agent.is_running(first) and not agent.is_running(second)
    release_first.set()
    await asyncio.gather(first, second)
    assert seen["second"][1:] == ["Starting task execution", "final_result"]
    assert seen["first"] == ["final_result"]


@pytest.mark.asyncio
async def test_run_wrappers_preserve_legacy_run_events_override(tmp_path: Path):
    class LegacyAgent(Agent):
        async def run_events(self, task, context=None, *, images=None):
            yield {"type": "final_result", "content": str(task), "steps": 1, "tool_calls": 0}

    agent = LegacyAgent(_NoopLLM(), tools=[], debug=False)

    assert await agent.run("legacy-run") == "legacy-run"
    events = [event async for event in agent.run_stream("legacy-stream")]
    assert events[-1]["content"] == "legacy-stream"
    assert await agent.run("bound", session_id="session_bound") == "bound"
    assert agent._session_id == "session_bound"


@pytest.mark.asyncio
async def test_session_bound_delegating_run_events_override_does_not_deadlock(tmp_path: Path):
    observed_emitters = []

    class OneResponseLLM(_NoopLLM):
        async def call(self, **kwargs):
            observed_emitters.append(agent._exec_ctx.on_tool_event)
            return {"content": "done"}

    class DelegatingAgent(Agent):
        async def run_events(self, task, context=None, *, images=None, **kwargs):
            async for event in super().run_events(task, context, images=images, **kwargs):
                yield event

    agent = DelegatingAgent(OneResponseLLM(), tools=[], debug=False)
    emitter = lambda event: None

    result = await asyncio.wait_for(
        agent.run(
            "answer",
            session_id="session_delegating",
            on_tool_event=emitter,
        ),
        timeout=2,
    )

    assert result
    assert agent._session_id == "session_delegating"
    assert observed_emitters
    assert all(observed is emitter for observed in observed_emitters)
    assert agent._exec_ctx.on_tool_event is None


def test_agent_init_with_explicit_session_does_not_publish_current(tmp_path: Path):
    set_current_session_id(tmp_path, "session_main", updated_by="test")

    agent = Agent(_NoopLLM(), tools=[], debug=False, session_id="session_batch")

    assert agent._session_id == "session_batch"
    pointer = json.loads((tmp_path / "current_session.json").read_text())
    assert pointer["current_active_session_id"] == "session_main"
    assert (tmp_path / "sessions" / "session_batch" / "status.json").exists()


def test_final_response_sanitizer_removes_control_prefix(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False, session_id="session_sanitize")

    assert agent._sanitize_final_response("THINK: Present the answer\nActual answer") == "Actual answer"
    assert agent._sanitize_final_response("THINK: useful answer") == "useful answer"
    assert agent._sanitize_final_response("**THINK**: useful answer") == "useful answer"
    assert (
        agent._sanitize_final_response("**THINK**: internal note\nActual answer")
        == "Actual answer"
    )
    assert agent._sanitize_final_response("PLAN:\nActual answer") == "Actual answer"
    assert (
        agent._sanitize_final_response("REFLECT: enough evidence gathered\nActual answer")
        == "Actual answer"
    )


def test_explicit_skill_route_controls_limit_selection(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False, session_id="session_skill")
    agent.max_reflections = 2

    deep_meta = SimpleNamespace(name="deep-research", max_steps=None, max_reflections=4)
    auto_meta = SimpleNamespace(name="auto-research", max_steps=None, max_reflections=10)

    class _Registry:
        def list_skills(self):
            return ["auto-research", "deep-research"]

        def get(self, name):
            if name == "deep-research":
                return SimpleNamespace(metadata=deep_meta)
            if name == "auto-research":
                return SimpleNamespace(metadata=auto_meta)
            return None

    class _SkillExec:
        registry = _Registry()

        def get_active_skill(self):
            return None

    agent.skill_executor = _SkillExec()
    agent._apply_skill_limits("[deep research] summarize auto-research with LLMs")

    assert agent.max_reflections == 4

    agent.max_reflections = 2
    agent._apply_skill_limits("T11\n[deep research] summarize auto-research with LLMs")

    assert agent.max_reflections == 4


def test_core_agent_has_no_skill_specific_artifact_quality_hook(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False, session_id="session_latex")
    ws = tmp_path / "paper_ws"
    (ws / "deliverables").mkdir(parents=True)
    (ws / "deliverables" / "paper.tex").write_text(
        "\\documentclass{article}\\begin{document}No citations.\\end{document}",
        encoding="utf-8",
    )
    (ws / "deliverables" / "references.bib").write_text(
        "@article{a, title={A}, author={B}, year={2024}}\n",
        encoding="utf-8",
    )
    agent.context.set_environment_state("active_workspace", str(ws))

    assert not hasattr(agent, "_artifact_quality_signals")


def test_background_job_wait_in_same_turn_is_blocked(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False, session_id="session_bg")
    calls = [
        {"name": "start_background_command", "input": {"command": "sleep 1"}},
        {"name": "wait_for_background_command", "input": {"job_id": "job_future"}},
    ]

    agent._mark_background_job_barrier_violations(calls)

    assert "blocked_error" in calls[1]
    assert "exact returned job_id" in calls[1]["blocked_error"]


def test_background_job_wait_without_job_id_in_same_turn_is_blocked(tmp_path: Path):
    agent = Agent(_NoopLLM(), tools=[], debug=False, session_id="session_bg")
    calls = [
        {"name": "start_background_command", "input": {"command": "sleep 1"}},
        {"name": "wait_for_background_command", "input": {"progress_file": "progress.json"}},
    ]

    agent._mark_background_job_barrier_violations(calls)

    assert "blocked_error" in calls[1]
    assert "before a job_id was available" in calls[1]["blocked_error"]
    assert "exact returned job_id" in calls[1]["blocked_error"]
