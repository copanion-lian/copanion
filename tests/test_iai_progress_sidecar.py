"""Controlled normal-child tests for the progress skill flow."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from copanion.skills.executor import SkillExecutor
from copanion.skills.registry import SkillRegistry
from copanion.tools.progress import (
    ProgressPublicationManager,
    ProgressSidecarService,
    ReadProgressArtifactTool,
    ResearchProgressSnapshotBuilder,
)
from copanion.tools.skill_tools import ActivateSkillTool


class _Child:
    def __init__(self):
        self.tools = {}
        self.prompts = []

    def register_tool(self, tool):
        self.tools[tool.name] = tool

    async def run(self, prompt):
        self.prompts.append(prompt)
        if "publish_progress_card" in self.tools:
            self.tools["publish_progress_card"].publication = {
                "progress_card": {"id": "p1"}
            }
        if "resolve_progress_action" in self.tools:
            self.tools["resolve_progress_action"].resolution = {
                "host_action": {"action": "request_details", "focus": "all"}
            }


class _Factory:
    def __init__(self, child):
        self.child = child
        self.kwargs = None

    async def create_child_runtime(self, **kwargs):
        self.kwargs = kwargs
        return self.child


class _Parent:
    def __init__(self, child):
        self._exec_ctx = SimpleNamespace()
        self._run_factory = _Factory(child)


def _progress_card(*detail_focus_options):
    return {
        "id": "progress:session:T001:10",
        "revision": 10,
        "stage_family": "readiness",
        "iai": {
            "widget_contract": {
                "display": {
                    "active_stage": "research-experiment-design",
                    "workflow_progress": {"completed": 6, "total": 13},
                    "key_milestone_achievement": {"title": "Design verified"},
                    "most_severe_barrier": {"title": "Validation required"},
                    "next_steps": [{"label": "Validate", "status": "ready"}],
                    "stage_detail": {"readiness_rows": [{"area": "Code"}]},
                    "narrative": "Execution has not started.",
                },
                "actions": [{
                    "id": action_id,
                    "task_id": "T001",
                    "snapshot_revision": 10,
                    **(
                        {"detail_focus_options": list(detail_focus_options)}
                        if action_id == "request_details"
                        else {}
                    ),
                } for action_id in ("abort", "suggest", "request_details")],
            },
        },
    }


def _seed_snapshot(manager, card):
    source_id = card.get("source_snapshot_id", card["id"])
    manager._snapshots[source_id] = {
        "snapshot_id": source_id, "task_id": "T001",
        "revision": card.get("source_snapshot_revision", card["revision"]),
        "current": {"stage": "research-experiment-design",
                    "milestone": {"description": "Design verified", "evidence_paths": []}},
        "evidence_manifest": [],
    }


@pytest.mark.asyncio
async def test_publish_uses_normal_read_only_inherited_skills_child():
    child = _Child()
    child.tools["read_file"] = object()
    child.tools["activate_skill"] = object()
    parent = _Parent(child)
    publication = await ProgressSidecarService(parent).publish(
        {"intent": "operator_awareness"}
    )
    assert publication == {"progress_card": {"id": "p1"}}
    config = parent._run_factory.kwargs["config"]
    assert config.read_only is True
    assert config.inherit_skills is True
    assert "iai-l1-core-module" in child.prompts[0]
    assert "L1 routes only" in child.prompts[0]
    assert "L4 renders only L3's plan" in child.prompts[0]
    assert "progress_snapshot:" in child.prompts[0]
    assert "read_progress_artifact" in child.tools
    assert "activate_skill" in child.tools
    assert "read_file" not in child.tools


@pytest.mark.asyncio
@pytest.mark.parametrize(("gap", "archetype"), [
    ("research_framing_visibility_gap", "milestone_timeline"),
    ("literature_evidence_visibility_gap", "evidence_overview"),
    ("method_readiness_visibility_gap", "readiness_matrix"),
    ("experiment_performance_visibility_gap", "metric_dashboard"),
    ("manuscript_release_visibility_gap", "readiness_checklist"),
    ("progress_detail_visibility_gap", "progress_detail_report"),
])
async def test_all_profiles_publish_through_exactly_four_actual_skill_activations(gap, archetype):
    """Script model decisions while exercising real skills, assets and publication."""
    layer_path = [
        "iai-l1-core-module", "iai-l2-research-progress",
        "iai-l3-presentation-design", "iai-l4-research-progress-renderer",
    ]

    class ProfileChild(_Child):
        def __init__(self):
            super().__init__()
            registry = SkillRegistry()
            root = Path(__file__).resolve().parents[1]
            for path in (root / "skills").glob("iai-*/SKILL.md"):
                registry.register_from_path(path.parent)
            self.actions = []
            self.context = SimpleNamespace(get_action_history=lambda: self.actions)
            self.skill_executor = SkillExecutor(agent=self, registry=registry)
            self.tools["activate_skill"] = ActivateSkillTool(self.skill_executor)

        async def run(self, prompt):
            self.prompts.append(prompt)
            snapshot = json.loads(prompt.split("progress_snapshot:\n", 1)[1])
            report = "# Frozen synthetic finding\n\n" + snapshot["current"]["milestone"]["description"]
            blocks = []
            for name in layer_path:
                await self.tools["activate_skill"].execute(skill_name=name)
                assert self.skill_executor.get_active_skill().name == name
                self.actions.append({
                    "tool_name": "activate_skill", "success": True,
                    "tool_input": {"skill_name": name},
                })
                if name == "iai-l2-research-progress":
                    template = self.skill_executor.run_script("load_report_template")
                    assert template["success"], template
                elif name == "iai-l3-presentation-design":
                    context = self.skill_executor.get_active_skill_context()
                    routes = {
                        key: (widget, reference)
                        for key, widget, reference in re.findall(
                            r"\| `([^`]+)` \| `([^`]+)` \| `([^`]+)` \|", context,
                        )
                    }
                    self.widget_type, reference = routes[gap]
                    profile_text = self.skill_executor.get_reference(reference)
                    assert profile_text
                    self.profile = json.loads(re.findall(
                        r"```json\n(.*?)\n```", profile_text, re.DOTALL,
                    )[0])
                    assert self.skill_executor.get_reference("sidecar-presentation")
                    template = self.skill_executor.run_script("load_presentation_template")
                    assert template["success"], template
                    blocks = json.loads(template["stdout"])["blocks"]
                    assert len(blocks) == 1
                    blocks[0].update(
                        order=1, content=report,
                        design={
                            "format": ["prose"], "organization": "One column.",
                            "emphasis": "Keep the inconclusive finding visible.",
                        },
                    )
                elif name == "iai-l4-research-progress-renderer":
                    shell = self.skill_executor.run_script("load_report_shell")
                    assert shell["success"], shell
            assert blocks
            result = await self.tools["publish_progress_card"].execute(
                report_text=report, blocks=blocks,
                render_request={
                    "render_mode": "generated", "title": "Synthetic progress",
                    "html": "<section><p>Synthetic evidence remains inconclusive.</p></section>",
                    "css": "", "js": "", "height": 320,
                },
                content="Synthetic progress updated",
            )
            assert json.loads(result)["published"] is True

    detail = gap == "progress_detail_visibility_gap"
    snapshot = {
        "snapshot_id": "progress:synthetic:T001:1", "task_id": "T001", "revision": 1,
        "current": {"milestone": {"description": "Synthetic evidence remains inconclusive."}},
    }
    if detail:
        snapshot.update(
            snapshot_id="detail:synthetic", report_kind="progress_detail_report",
            source_snapshot_id="progress:synthetic:T001:1", source_snapshot_revision=1,
            source_report={"id": "progress:synthetic:T001:1"},
            detail_request={"query": "  Why is it inconclusive?\n"},
        )
    child = ProfileChild()
    publication = await ProgressSidecarService(_Parent(child)).publish(snapshot)
    assert publication is not None
    assert publication["activation_trace"] == layer_path
    card = publication["progress_card"]
    assert card["iai"]["layer_path"] == layer_path
    assert child.profile["archetype"] == archetype
    assert child.widget_type == ("progress_timeline" if archetype == "milestone_timeline" else archetype)
    assert len(child.prompts) == 1
    assert "one iai-l3-presentation-design activation" in child.prompts[0]
    assert card["source_snapshot_id"] == "progress:synthetic:T001:1"
    assert card["source_snapshot_revision"] == 1
    if detail:
        assert card["iai"]["widget_contract"]["display"]["query"] == snapshot["detail_request"]["query"]
        assert child.profile["anatomy"] == ["header_and_progress", "focused_detail", "optional_controls"]


@pytest.mark.asyncio
@pytest.mark.parametrize("publish_on", [1, 2, 3, None])
async def test_publication_requires_tool_success_and_bounds_continuations(publish_on):
    class PausingChild(_Child):
        async def run(self, prompt):
            self.prompts.append(prompt)
            if len(self.prompts) == publish_on:
                self.tools["publish_progress_card"].publication = {"progress_card": {"id": "p1"}}
            return '{"current":"iai-l3-presentation-design","next":"iai-l4-research-progress-renderer"}'

    child = PausingChild()
    parent = _Parent(child)
    result = await ProgressSidecarService(parent).publish({"snapshot_id": "bound-snapshot"})
    assert len(child.prompts) == (publish_on or 3)
    assert (result is not None) == (publish_on is not None)
    # Continuations reuse the same child and tools rather than a new snapshot/run.
    assert parent._run_factory.child is child
    if len(child.prompts) > 1:
        assert "actually call activate_skill" in child.prompts[1]


@pytest.mark.asyncio
async def test_publication_cancellation_does_not_trigger_retry():
    class CancelledChild(_Child):
        async def run(self, prompt):
            self.prompts.append(prompt)
            raise asyncio.CancelledError()

    child = CancelledChild()
    with pytest.raises(asyncio.CancelledError):
        await ProgressSidecarService(_Parent(child)).publish({})
    assert len(child.prompts) == 1


@pytest.mark.asyncio
async def test_action_return_does_not_start_an_llm():
    child = _Child()
    parent = _Parent(child)
    service = ProgressSidecarService(parent)
    resolution = await service.resolve_action(
        _progress_card("all"),
        {"action": "request_details", "values": {"query": "Explain the result."}},
    )
    assert resolution["host_action"] == {
        "action": "request_details", "focus": "all", "query": "Explain the result."
    }
    assert await service.resolve_action(_progress_card(), {
        "action": "abort", "values": {"confirmed": True}
    }) == {"host_action": {"action": "abort", "confirmed": True}}
    assert await service.resolve_action(_progress_card(), {
        "action": "abort", "values": {"confirmed": False}
    }) is None
    assert parent._run_factory.kwargs is None
    assert child.prompts == []


@pytest.mark.asyncio
async def test_schedule_details_is_async_and_preserves_focus():
    parent = _Parent(_Child())
    emitted = []
    parent._exec_ctx.on_tool_event = emitted.append
    manager = ProgressPublicationManager(
        parent,
        lambda content, path, **metadata: {
            "type": "human_response",
            "content": content,
            **metadata,
        },
    )
    captured = {}
    release = asyncio.Event()

    async def publish(context):
        captured.update(context)
        await release.wait()
        return {
            "content": "Detailed readiness report",
            "progress_card": {
                "id": context["widget_id"],
                "revision": context["revision"],
            },
        }

    manager.sidecar.publish = publish
    source_card = _progress_card("readiness", "risks")

    _seed_snapshot(manager, source_card)
    detail_id = manager.schedule_details(
        {"action": "request_details", "focus": "readiness"},
        card=source_card,
        progress_id=source_card["id"],
        revision=10,
    )
    duplicate_id = manager.schedule_details(
        {"action": "request_details", "focus": "readiness"},
        card=source_card,
        progress_id=source_card["id"],
        revision=10,
    )
    assert emitted == []
    assert duplicate_id == detail_id
    assert len(manager._background_tasks) == 1
    release.set()
    await asyncio.gather(*manager._background_tasks)

    assert detail_id == (
        "progress-detail:progress:session:T001:10:10:readiness"
    )
    assert emitted[0]["progress_card"]["id"] == detail_id
    assert emitted[0]["progress_card"]["revision"] == 1
    assert captured["detail_focus"] == "readiness"
    assert captured["details_expanded"] is True
    assert captured["source_snapshot_id"] == source_card["id"]
    assert captured["source_snapshot_revision"] == 10
    assert captured["current"]["milestone"]["description"] == "Design verified"
    assert [action["id"] for action in captured["detail_actions"]] == [
        "abort", "suggest", "request_details"
    ]
    assert {action["snapshot_revision"] for action in captured["detail_actions"]} == {1}


@pytest.mark.asyncio
async def test_detail_question_preserves_original_text_and_isolated_request_ids():
    parent = _Parent(_Child())
    parent._exec_ctx.on_tool_event = lambda event: None
    manager = ProgressPublicationManager(parent, lambda content, path, **kw: kw)
    card = _progress_card("all")
    _seed_snapshot(manager, card)
    captured = []

    async def publish(snapshot):
        captured.append(snapshot)
        return {"progress_card": {"id": snapshot["widget_id"], "revision": 1}}

    manager.sidecar.publish = publish
    ids = []
    questions = ["  Explain the baseline difference.\n", "What supports the conclusion?"]
    for question in questions:
        resolution = await manager.resolve_action(card, {
            "action": "request_details", "values": {"query": question},
        })
        assert resolution["host_action"]["query"] == question
        ids.append(manager.schedule_details(
            resolution["host_action"], card=card,
            progress_id=card["id"], revision=card["revision"],
        ))
    await asyncio.gather(*manager._background_tasks)
    assert ids[0] and ids[1] and ids[0] != ids[1]
    assert [s["detail_request"]["query"] for s in captured] == questions
    assert all(s["source_snapshot_id"] == card["id"] for s in captured)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "   ", "x" * 2001, 123])
async def test_detail_question_rejects_invalid_text(query):
    service = ProgressSidecarService(_Parent(_Child()))
    assert await service.resolve_action(_progress_card("all"), {
        "action": "request_details", "values": {"query": query},
    }) is None


@pytest.mark.asyncio
async def test_detail_prompt_retains_clicked_report_text_after_snapshot_reload(monkeypatch):
    child = _Child()
    parent = _Parent(child)
    frozen = {"snapshot_id": "original", "current": {"stage": "research-topic-init"}}
    monkeypatch.setattr(ResearchProgressSnapshotBuilder, "load_snapshot", lambda self, sid: frozen.copy())
    source_report = {
        "id": "clicked-detail", "revision": 1,
        "report_text": "# Answer\nA specific earlier conclusion.\n", "text_available": True,
    }
    await ProgressSidecarService(parent).publish({
        "report_kind": "progress_detail_report", "source_snapshot_id": "original",
        "snapshot_id": "new-detail", "source_report": source_report,
        "detail_request": {"query": "Explain that conclusion."},
    })
    supplied = json.loads(child.prompts[0].split("progress_snapshot:\n", 1)[1])
    assert supplied["source_report"] == source_report
    assert supplied["detail_request"]["query"] == "Explain that conclusion."
    assert supplied["current"] == frozen["current"]
    assert "widget_contract" not in supplied["source_report"]


@pytest.mark.asyncio
async def test_schedule_details_prefers_the_frozen_source_snapshot():
    parent = _Parent(_Child())
    parent._exec_ctx.on_tool_event = lambda event: None
    manager = ProgressPublicationManager(
        parent,
        lambda content, path, **metadata: {"content": content, **metadata},
    )
    source_card = _progress_card("stage_detail")
    frozen = {
        "intent": "operator_awareness",
        "read_only_sidecar": True,
        "snapshot_id": source_card["id"],
        "widget_id": source_card["id"],
        "revision": source_card["revision"],
        "current": {
            "stage": "research-experiment-design",
            "stage_detail": {"dataset": "frozen-source"},
        },
        "evidence_manifest": ["experiment/design.json"],
    }
    manager._snapshots[source_card["id"]] = frozen
    captured = {}

    async def publish(snapshot):
        captured.update(snapshot)
        return {
            "progress_card": {
                "id": snapshot["widget_id"],
                "revision": snapshot["revision"],
            },
        }

    manager.sidecar.publish = publish
    manager.schedule_details(
        {"action": "request_details", "focus": "stage_detail", "query": "Which dataset was selected?"},
        card=source_card,
        progress_id=source_card["id"],
        revision=source_card["revision"],
    )
    await asyncio.gather(*manager._background_tasks)

    assert captured["current"]["stage_detail"] == {"dataset": "frozen-source"}
    assert captured["evidence_manifest"] == ["experiment/design.json"]
    assert captured["detail_request"]["query"] == "Which dataset was selected?"
    assert captured["source_report"]["text_available"] is False
    assert captured["source_report"]["report_text"] is None


@pytest.mark.asyncio
async def test_schedule_details_preserves_overview_lineage_from_detail_card():
    parent = _Parent(_Child())
    parent._exec_ctx.on_tool_event = lambda event: None
    manager = ProgressPublicationManager(
        parent,
        lambda content, path, **metadata: {"content": content, **metadata},
    )
    captured = {}

    async def publish(context):
        captured.update(context)
        return {
            "progress_card": {
                "id": context["widget_id"],
                "revision": context["revision"],
            },
        }

    manager.sidecar.publish = publish
    detail_card = _progress_card("implementation_errors", "smoke_coverage")
    detail_card.update({
        "id": "progress-detail:progress:session:T001:14:14:implementation_errors",
        "revision": 1,
        "source_snapshot_id": "progress:session:T001:14",
        "source_snapshot_revision": 14,
    })
    detail_card["iai"]["widget_contract"]["display"].update({
        "source_snapshot_id": "progress:session:T001:14",
        "source_snapshot_revision": 14,
    })
    detail_card["iai"]["report_text"] = "# Previous detail\nThe smoke test failed.\n"

    _seed_snapshot(manager, detail_card)
    detail_id = manager.schedule_details(
        {"action": "request_details", "focus": "smoke_coverage"},
        card=detail_card,
        progress_id=detail_card["id"],
        revision=1,
    )
    await asyncio.gather(*manager._background_tasks)

    assert detail_id == (
        "progress-detail:progress:session:T001:14:14:smoke_coverage"
    )
    assert captured["source_snapshot_id"] == "progress:session:T001:14"
    assert captured["source_snapshot_revision"] == 14
    assert captured["source_report"] == {
        "id": detail_card["id"], "revision": 1,
        "report_text": "# Previous detail\nThe smoke test failed.\n",
        "text_available": True,
    }


@pytest.mark.asyncio
async def test_schedule_details_uses_explicit_session_emitter():
    parent = _Parent(_Child())
    emitted = []
    manager = ProgressPublicationManager(
        parent,
        lambda content, path, **metadata: {"content": content, **metadata},
    )

    async def publish(context):
        return {
            "progress_card": {
                "id": context["widget_id"],
                "revision": context["revision"],
            },
        }

    async def emit(event):
        await asyncio.sleep(0)
        emitted.append(event)

    manager.sidecar.publish = publish
    source_card = _progress_card("readiness")
    _seed_snapshot(manager, source_card)
    detail_id = manager.schedule_details(
        {"action": "request_details", "focus": "readiness"},
        card=source_card,
        progress_id="progress:session:T001:10",
        revision=10,
        emit=emit,
    )
    await asyncio.gather(*manager._background_tasks)

    assert emitted[0]["progress_card"]["id"] == detail_id


@pytest.mark.asyncio
async def test_schedule_details_uses_l2_focus_without_reinterpreting_card_schema():
    parent = _Parent(_Child())
    emitted = []
    parent._exec_ctx.on_tool_event = emitted.append
    manager = ProgressPublicationManager(
        parent,
        lambda content, path, **metadata: {"content": content, **metadata},
    )
    captured = {}

    async def publish(context):
        captured.update(context)
        return {
            "progress_card": {
                "id": context["widget_id"],
                "revision": context["revision"],
            },
        }

    manager.sidecar.publish = publish
    source_card = _progress_card()
    detail_action = source_card["iai"]["widget_contract"]["actions"][-1]
    detail_action["allowed_values"] = detail_action.pop("detail_focus_options")

    _seed_snapshot(manager, source_card)
    detail_id = manager.schedule_details(
        {"action": "request_details", "focus": "normalized_evidence"},
        card=source_card,
        progress_id=source_card["id"],
        revision=10,
    )
    await asyncio.gather(*manager._background_tasks)

    assert detail_id.endswith(":normalized_evidence")
    assert captured["detail_focus"] == "normalized_evidence"


@pytest.mark.asyncio
async def test_schedule_details_requires_l2_request_details_decision():
    parent = _Parent(_Child())
    parent._exec_ctx.on_tool_event = lambda event: None
    manager = ProgressPublicationManager(
        parent,
        lambda content, path, **metadata: {"content": content, **metadata},
    )
    source_card = _progress_card("readiness")

    wrong_action = manager.schedule_details(
        {"action": "suggest", "focus": "readiness"},
        card=source_card,
        progress_id=source_card["id"],
        revision=10,
    )
    missing_focus = manager.schedule_details(
        {"action": "request_details"},
        card=source_card,
        progress_id=source_card["id"],
        revision=10,
    )

    assert wrong_action is None
    assert missing_focus is None


def test_publication_schedule_without_event_loop_uses_fallback():
    manager = ProgressPublicationManager(
        _Parent(_Child()),
        lambda content, path, **metadata: {"type": "human_response", "content": content},
    )

    scheduled = manager.schedule(
        {"widget_id": "progress:one", "revision": 1},
        None,
        "report-one",
        "milestone",
    )

    assert scheduled is False
    assert manager.publication_pending is False


def test_revision_floor_prevents_continue_from_reusing_card_ids():
    manager = ProgressPublicationManager(
        _Parent(_Child()),
        lambda content, path, **metadata: {"content": content},
    )
    manager.snapshot_builder = SimpleNamespace(
        build=lambda **values: {
            "widget_id": f"progress:session:T001:{values['revision']}",
            "revision": values["revision"],
        }
    )

    first = manager.build_context(task="research", step=1, elapsed=1, revision_floor=7)
    manager.reset()
    continued = manager.build_context(
        task="continue", step=2, elapsed=2, revision_floor=8
    )

    assert first["widget_id"] == "progress:session:T001:8"
    assert continued["widget_id"] == "progress:session:T001:9"


def test_snapshot_id_uses_real_agent_session(tmp_path):
    progress_dir = tmp_path / "progress"
    progress_dir.mkdir()
    (progress_dir / "current.json").write_text(
        json.dumps({"stage": "research-topic-init"}), encoding="utf-8"
    )
    active_skill = SimpleNamespace(name="research-topic-init")
    agent = SimpleNamespace(
        _session_id="session-live",
        _exec_ctx=SimpleNamespace(
            task_id="T001", budget=None, workspace_root=str(tmp_path)
        ),
        skill_executor=SimpleNamespace(
            get_active_skill=lambda: active_skill,
            get_active_workflow_status=lambda: {
                "steps": [],
                "progress": {"completed": 0, "total": 13},
            },
        ),
    )

    context = ResearchProgressSnapshotBuilder(agent).build(
        task="research", step=1, elapsed=1, milestone="", revision=3
    )

    assert context["session_id"] == "session-live"
    assert context["widget_id"] == "progress:session-live:T001:3"
    assert ResearchProgressSnapshotBuilder(agent).load_snapshot(
        context["snapshot_id"]
    ) == context

    index = json.loads(
        (tmp_path / ".copanion/progress-reports/index.json").read_text()
    )
    assert not (tmp_path / "reports").exists()
    assert context["snapshot_storage"]["snapshot_path"].startswith(
        ".copanion/progress-reports/snapshots/"
    )
    assert [item["snapshot_id"] for item in index["reports"]] == [
        context["snapshot_id"]
    ]
    snapshot_dir = (
        tmp_path / Path(context["snapshot_storage"]["snapshot_path"]).parent
    )
    assert json.loads((snapshot_dir / "current.json").read_text()) == context["current"]
    assert json.loads((snapshot_dir / "snapshot.json").read_text()) == context


@pytest.mark.asyncio
async def test_snapshot_freezes_referenced_artifacts_and_reader_never_uses_live_file(
    tmp_path,
):
    progress_dir = tmp_path / "progress"
    progress_dir.mkdir()
    artifact = tmp_path / "experiment" / "result.json"
    artifact.parent.mkdir()
    artifact.write_text('{"score": 0.9}', encoding="utf-8")
    (progress_dir / "current.json").write_text(
        json.dumps({
            "stage": "research-experiment-run",
            "schema_version": "2.0",
            "milestone": {
                "description": "Experiment reached a score of 0.9.",
                "evidence_paths": ["experiment/result.json"],
            },
            "barriers": {"description": ""},
            "next_steps": {"description": "Analyze results."},
        }),
        encoding="utf-8",
    )
    agent = SimpleNamespace(
        _session_id="session-live",
        _exec_ctx=SimpleNamespace(
            task_id="T001", budget=None, workspace_root=str(tmp_path)
        ),
        skill_executor=SimpleNamespace(
            get_active_skill=lambda: SimpleNamespace(
                name="research-experiment-run"
            ),
            get_active_workflow_status=lambda: {"steps": [], "progress": {}},
        ),
    )
    builder = ResearchProgressSnapshotBuilder(agent)
    snapshot = builder.build(
        task="research", step=1, elapsed=1, milestone="", revision=1
    )
    artifact.write_text('{"score": 0.1}', encoding="utf-8")

    tool = ReadProgressArtifactTool(
        builder.snapshot_artifact_root(snapshot["snapshot_id"]),
        snapshot["evidence_manifest"],
    )

    assert '"score": 0.9' in await tool.execute(path="experiment/result.json")
    manifest_path = tmp_path / snapshot["snapshot_storage"]["manifest_path"]
    manifest = json.loads(manifest_path.read_text())
    frozen = next(
        item for item in manifest["artifacts"]
        if item["path"] == "experiment/result.json"
    )
    assert frozen["type"] == "file"
    assert frozen["size_bytes"] == len('{"score": 0.9}')
    assert len(frozen["sha256"]) == 64


@pytest.mark.asyncio
async def test_barrier_evidence_is_frozen_and_missing_paths_are_recorded(tmp_path):
    (tmp_path / "progress").mkdir()
    evidence = tmp_path / "failure.log"
    evidence.write_text("Original failure: out of memory", encoding="utf-8")
    (tmp_path / "progress/current.json").write_text(json.dumps({
        "schema_version": "2.0",
        "stage": "research-experiment-run",
        "milestone": {"description": "", "evidence_paths": []},
        "barriers": {
            "description": "Run failed",
            "evidence_paths": ["failure.log", "missing.log", "failure.log"],
        },
    }), encoding="utf-8")
    parent = _Parent(_Child())
    parent._exec_ctx.workspace_root = str(tmp_path)
    builder = ResearchProgressSnapshotBuilder(parent)
    snapshot = builder.build(task="research", step=1, elapsed=600, milestone="", revision=1)
    assert snapshot["evidence_manifest"] == ["failure.log"]
    evidence.write_text("Later successful run", encoding="utf-8")
    reader = ReadProgressArtifactTool(
        builder.snapshot_artifact_root(snapshot["snapshot_id"]), snapshot["evidence_manifest"]
    )
    assert await reader.execute(path="failure.log") == "Original failure: out of memory"
    manifest = json.loads((tmp_path / snapshot["snapshot_storage"]["manifest_path"]).read_text())
    assert {"path": "missing.log", "reason": "missing_file"} in manifest["skipped_artifacts"]


@pytest.mark.parametrize("description", ["Long finding " * 100, "研究进展" * 100])
def test_long_descriptions_do_not_block_snapshot_and_other_paths_remain_readable(tmp_path, description):
    (tmp_path / "progress").mkdir()
    for name in ("result.md", "extra.md", "failure.log"):
        (tmp_path / name).write_text("Frozen evidence", encoding="utf-8")
    current = {
        "schema_version": "2.0",
        "stage": "research-experiment-run",
        "milestone": {"description": description, "evidence_paths": ["result.md"]},
        "barriers": {"description": description, "evidence_paths": ["failure.log"]},
        "next_steps": {"description": description},
        "other_context": {"files": ["extra.md"]},
    }
    (tmp_path / "progress/current.json").write_text(json.dumps(current), encoding="utf-8")
    parent = _Parent(_Child())
    parent._exec_ctx.workspace_root = str(tmp_path)
    builder = ResearchProgressSnapshotBuilder(parent)
    snapshot = builder.build(task="research", step=1, elapsed=600, milestone="", revision=1)
    assert snapshot["current"] == current
    assert snapshot["evidence_manifest"] == ["extra.md", "failure.log", "result.md"]
    assert builder.load_snapshot(snapshot["snapshot_id"]) == snapshot


def test_snapshot_skips_large_and_non_text_artifacts(tmp_path):
    progress_dir = tmp_path / "progress"
    progress_dir.mkdir()
    large = tmp_path / "data" / "large.jsonl"
    large.parent.mkdir()
    large.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    binary = tmp_path / "data" / "weights.bin"
    binary.write_bytes(b"small binary")
    (progress_dir / "current.json").write_text(
        json.dumps({
            "stage": "research-experiment-run",
            "milestone": {"evidence_paths": [
                "data/large.jsonl", "data/weights.bin", "data/missing.md",
            ]},
        }),
        encoding="utf-8",
    )
    agent = SimpleNamespace(
        _session_id="session-live",
        _exec_ctx=SimpleNamespace(
            task_id="T001", budget=None, workspace_root=str(tmp_path)
        ),
        skill_executor=SimpleNamespace(
            get_active_skill=lambda: SimpleNamespace(
                name="research-experiment-run"
            ),
            get_active_workflow_status=lambda: {"steps": [], "progress": {}},
        ),
    )

    snapshot = ResearchProgressSnapshotBuilder(agent).build(
        task="research", step=1, elapsed=1, milestone="", revision=1
    )

    assert snapshot["evidence_manifest"] == []
    manifest = json.loads(
        (tmp_path / snapshot["snapshot_storage"]["manifest_path"]).read_text()
    )
    assert manifest["skipped_artifacts"] == [
        {"path": "data/large.jsonl", "reason": "file_too_large"},
        {"path": "data/missing.md", "reason": "missing_file"},
        {"path": "data/weights.bin", "reason": "non_text_file_type"},
    ]


@pytest.mark.asyncio
async def test_progress_artifact_reader_only_allows_snapshot_refs(tmp_path):
    allowed = tmp_path / "result.json"
    denied = tmp_path / "secret.txt"
    allowed.write_text('{"score": 0.9}', encoding="utf-8")
    denied.write_text("private", encoding="utf-8")
    tool = ReadProgressArtifactTool(tmp_path, ["result.json"])

    assert '"score": 0.9' in await tool.execute(path="result.json")
    assert "Access denied" in await tool.execute(path="secret.txt")
    assert "Access denied" in await tool.execute(path="../secret.txt")


@pytest.mark.asyncio
async def test_sidecar_maps_original_paths_to_selected_private_snapshot(tmp_path):
    class ReadingChild(_Child):
        async def run(self, prompt):
            await super().run(prompt)
            self.snapshot = json.loads(prompt.split("progress_snapshot:\n", 1)[1])
            reader = self.tools["read_progress_artifact"]
            self.evidence = await reader.execute(path="idea/result.md")
            self.private_read = await reader.execute(
                path=".copanion/progress-reports/index.json"
            )
            self.escape_read = await reader.execute(path="../current.json")

    child = ReadingChild()
    child.tools["read_file"] = object()
    parent = _Parent(child)
    parent._exec_ctx = SimpleNamespace(
        task_id="T001", budget=None, workspace_root=str(tmp_path)
    )
    parent._session_id = "session-test"
    progress = tmp_path / "progress"
    progress.mkdir()
    artifact = tmp_path / "idea/result.md"
    artifact.parent.mkdir()
    artifact.write_text("First verified result", encoding="utf-8")
    record = {
        "schema_version": "2.0", "stage": "research-result-analysis",
        "status": "in_progress",
        "milestone": {"description": "First result", "evidence_paths": ["idea/result.md"]},
        "barriers": {"description": ""}, "next_steps": {"description": "Write paper"},
    }
    (progress / "current.json").write_text(json.dumps(record), encoding="utf-8")
    builder = ResearchProgressSnapshotBuilder(parent)
    first = builder.build(task="research", step=1, elapsed=600, milestone="", revision=1)
    artifact.write_text("Second verified result", encoding="utf-8")
    record["milestone"]["description"] = "Second result"
    (progress / "current.json").write_text(json.dumps(record), encoding="utf-8")
    second = builder.build(task="research", step=2, elapsed=1200, milestone="", revision=2)

    # Publishing reloads the immutable snapshot, not the changed live report.
    await ProgressSidecarService(parent).publish(first)
    assert child.evidence == "First verified result"
    assert child.snapshot["current"]["milestone"]["description"] == "First result"
    assert "Access denied" in child.private_read
    assert "Access denied" in child.escape_read
    assert "read_file" not in child.tools
    await ProgressSidecarService(parent).publish(second)
    assert child.evidence == "Second verified result"
    index = json.loads((tmp_path / ".copanion/progress-reports/index.json").read_text())
    assert len(index["reports"]) == 2
    for entry in index["reports"]:
        assert entry["created_at"]
        assert (tmp_path / entry["snapshot_path"]).is_file()
    assert not (tmp_path / "reports").exists()


@pytest.mark.asyncio
async def test_historical_details_keep_host_bound_snapshot_after_manager_restart(tmp_path):
    parent = _Parent(_Child())
    parent._exec_ctx.workspace_root = str(tmp_path)
    events = []
    parent._exec_ctx.on_tool_event = events.append
    progress = tmp_path / "progress"
    progress.mkdir()
    evidence = tmp_path / "result.md"
    evidence.write_text("original evidence", encoding="utf-8")
    current = {
        "stage": "research-result-analysis",
        "milestone": {"description": "original result", "evidence_paths": ["result.md"]},
    }
    (progress / "current.json").write_text(json.dumps(current), encoding="utf-8")
    builder = ResearchProgressSnapshotBuilder(parent)
    original = builder.build(task="research", step=1, elapsed=600, milestone="", revision=1)

    def manager():
        return ProgressPublicationManager(parent, lambda content, path, **metadata: metadata)

    captured = []

    async def publish(snapshot):
        captured.append(snapshot)
        # Deliberately wrong model lineage must not reach the stored card.
        return {"progress_card": {
            "id": snapshot["widget_id"], "revision": snapshot["revision"],
            "source_snapshot_id": "wrong-model-id",
            "iai": {"widget_contract": {"display": {"source_snapshot_id": "wrong-model-id"}}},
        }}

    first = manager()
    first.sidecar.publish = publish
    first.schedule(original, None, "report-1", "timer")
    await asyncio.gather(*first._background_tasks)
    card = events[-1]["progress_card"]
    assert card["source_snapshot_id"] == original["snapshot_id"]
    assert card["iai"]["widget_contract"]["display"]["source_snapshot_id"] == original["snapshot_id"]

    evidence.write_text("new evidence", encoding="utf-8")
    current["milestone"]["description"] = "new result"
    (progress / "current.json").write_text(json.dumps(current), encoding="utf-8")
    builder.build(task="research", step=2, elapsed=1200, milestone="", revision=2)
    restarted = manager()
    restarted.sidecar.publish = publish
    assert not restarted._snapshots
    for _ in range(2):
        assert restarted.schedule_details(
            {"action": "request_details", "focus": "all"},
            card=card, progress_id=card["id"], revision=card["revision"],
        )
        await asyncio.gather(*restarted._background_tasks)
        detail = captured[-1]
        assert detail["current"]["milestone"]["description"] == "original result"
        assert detail["source_snapshot_id"] == original["snapshot_id"]
        reader = ReadProgressArtifactTool(
            builder.snapshot_artifact_root(detail["source_snapshot_id"]), detail["evidence_manifest"]
        )
        assert "original evidence" in await reader.execute(path="result.md")
        card = events[-1]["progress_card"]
        assert card["source_snapshot_id"] == original["snapshot_id"]

    card["source_snapshot_id"] = "missing-snapshot"
    assert restarted.schedule_details(
        {"action": "request_details", "focus": "all"},
        card=card, progress_id=card["id"], revision=card["revision"],
    ) is None


def test_snapshot_does_not_freeze_symlinks_or_internal_logs(tmp_path):
    (tmp_path / "progress").mkdir()
    evidence = tmp_path / "evidence.md"
    evidence.write_text("result", encoding="utf-8")
    (tmp_path / "alias.md").symlink_to(evidence)
    private = tmp_path / ".copanion/private.log"
    private.parent.mkdir()
    private.write_text("internal log", encoding="utf-8")
    (tmp_path / "progress/current.json").write_text(json.dumps({
        "stage": "research-result-analysis",
        "milestone": {"evidence_paths": ["alias.md", ".copanion/private.log", ".", ""]},
    }), encoding="utf-8")
    parent = _Parent(_Child())
    parent._exec_ctx.workspace_root = str(tmp_path)
    snapshot = ResearchProgressSnapshotBuilder(parent).build(
        task="research", step=1, elapsed=600, milestone="", revision=1
    )
    assert snapshot["evidence_manifest"] == []
    manifest = json.loads((tmp_path / snapshot["snapshot_storage"]["manifest_path"]).read_text())
    assert {"path": "alias.md", "reason": "symlink_not_frozen"} in manifest["skipped_artifacts"]


@pytest.mark.asyncio
async def test_reset_cancels_stale_publication_task():
    manager = ProgressPublicationManager(
        _Parent(_Child()),
        lambda content, path, **metadata: {"type": "human_response", "content": content},
    )
    started = asyncio.Event()

    async def slow_publish(_context):
        started.set()
        await asyncio.Event().wait()

    manager.sidecar.publish = slow_publish
    assert manager.schedule(
        {"widget_id": "progress:one", "revision": 1},
        None,
        "report-one",
        "milestone",
    ) is True
    await started.wait()

    manager.reset()
    await asyncio.sleep(0)

    assert manager.publication_pending is False
    assert not manager._background_tasks
