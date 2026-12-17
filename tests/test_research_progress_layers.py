"""Contracts for the template-preserving research IAI integration."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from copanion.api.server import _TaskSession
from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import parse_skill_md
from copanion.skills.registry import SkillRegistry
from copanion.tools.progress import ResearchProgressSnapshotBuilder
from copanion.tools.skill_tools import ActivateSkillTool, DeactivateSkillTool

ROOT = Path(__file__).resolve().parents[1]
STAGES = [
    "research-topic-init", "research-problem-formulation",
    "research-solution-survey", "research-readiness-check",
    "research-evaluation-setup", "research-method-optimization",
    "research-analysis-experiment", "research-experimental-review",
    "research-paper-plan", "research-paper-draft",
    "research-paper-review", "research-paper-export",
]


class _SkillExecutor:
    def get_active_skill(self):
        return SimpleNamespace(name="research-experiment-run")

    def get_active_workflow_status(self):
        return {
            "steps": [
                {"skill": "research-method-design", "status": "done", "label": "Method"},
                {"skill": "research-experiment-run", "status": "doing", "label": "Run"},
            ],
            "progress": {"completed": 1, "total": 2, "label": "1/2 workflow steps"},
            "next_step": {"skill": "research-experiment-run", "description": "Run matrix"},
        }


class _Agent:
    session_id = "session-test"
    skill_executor = _SkillExecutor()
    llm_client = None

    def __init__(self, workspace: Path):
        self._exec_ctx = SimpleNamespace(
            workspace_root=str(workspace), task_id="T001", budget=None,
            subagent_depth=0, on_tool_event=None,
        )


def test_research_iai_skills_activate_with_shared_core_context():
    registry = SkillRegistry()
    for path in (ROOT / "skills").glob("iai-*/SKILL.md"):
        skill = registry.register_from_path(path.parent)
        assert skill.name == path.parent.name
    assert {p.parent.name for p in (ROOT / "skills").glob("iai-l2-*/SKILL.md")} == {
        "iai-l2-research-topic-scope",
        "iai-l2-research-literature-evidence",
        "iai-l2-research-progress",
    }
    assert {p.parent.name for p in (ROOT / "skills").glob("iai-l3-*/SKILL.md")} == {
        "iai-l3-presentation-design",
        "iai-l3-scope-contract-form",
        "iai-l3-evidence-shortlist-review",
        "iai-l3-research-steering-execution",
    }
    executor = SkillExecutor(agent=SimpleNamespace(), registry=registry)
    for path in sorted((ROOT / "skills").glob("iai-*/SKILL.md")):
        name = path.parent.name
        assert executor.activate_skill(name) is not None
        assert executor.get_active_skill().name == name
        context = executor.get_active_skill_context()
        assert context.count("# Skill: iai-l1-core-module\n") == 1
        assert f"# Skill: {name}\n" in context
        for dependency in registry.get(name).metadata.requires:
            assert registry.get(dependency) is not None


@pytest.mark.parametrize(("alias", "canonical"), [
    ("iai-l0-core-protocol", "iai-l1-core-module"),
    ("iai-l1-progress-report", "iai-l2-research-progress"),
    ("iai-l1-progress-detail", "iai-l2-research-progress"),
    ("iai-l2-presentation-design", "iai-l3-presentation-design"),
    ("iai-l3-progress-timeline", "iai-l3-presentation-design"),
    ("iai-l3-evidence-overview", "iai-l3-presentation-design"),
    ("iai-l3-readiness-matrix", "iai-l3-presentation-design"),
    ("iai-l3-metric-dashboard", "iai-l3-presentation-design"),
    ("iai-l3-readiness-checklist", "iai-l3-presentation-design"),
    ("iai-l3-progress-detail-report", "iai-l3-presentation-design"),
    ("iai-l3-progress-renderer", "iai-l4-research-progress-renderer"),
])
def test_previous_research_skill_names_resolve_to_canonical_chain(alias, canonical):
    registry = SkillRegistry()
    for path in (ROOT / "skills").glob("iai-*/SKILL.md"):
        registry.register_from_path(path.parent)
    executor = SkillExecutor(agent=SimpleNamespace(), registry=registry)
    assert executor.activate_skill(alias) is not None
    assert executor.get_active_skill().name == canonical


def test_primary_steering_helpers_restore_owner_without_workflow_mutation():
    registry = SkillRegistry()
    for path in (ROOT / "skills").glob("iai-*/SKILL.md"):
        registry.register_from_path(path.parent)
    for name in ("auto-research", "research-topic-init"):
        registry.register_from_path(ROOT / "skills" / name)
    executor = SkillExecutor(agent=SimpleNamespace(), registry=registry)
    owner = registry.get("research-topic-init")
    executor._active_orchestrator = registry.get("auto-research")
    executor._active_skill = owner
    executor.get_active_workflow_status()
    initial = executor.export_execution_state()
    for name in (
        "iai-l1-core-module", "iai-l2-research-topic-scope",
        "iai-l3-scope-contract-form", "iai-l4-auto-research-steering-renderer",
        "iai-l1-core-module", "iai-l2-research-topic-scope",
        "iai-l3-research-steering-execution",
    ):
        assert executor.activate_skill(name) is not None
        assert executor.has_active_helper()
        executor.deactivate_skill()
        assert executor.get_active_skill() is owner
        assert not executor.has_active_helper()
    final = executor.export_execution_state()
    for key in (
        "_workflow_states_by_ws", "_activated_stages_by_ws",
        "_completed_stages_by_ws", "_skipped_stages_by_ws", "skills", "paths",
    ):
        assert final[key] == initial[key]


@pytest.mark.asyncio
@pytest.mark.parametrize(("owner_name", "planner", "designer"), [
    ("research-topic-init", "research-topic-scope", "scope-contract-form"),
    ("research-solution-survey", "research-literature-evidence", "evidence-shortlist-review"),
])
async def test_real_skill_tools_unwind_complete_steering_chain(owner_name, planner, designer):
    registry = SkillRegistry()
    for path in (ROOT / "skills").glob("iai-*/SKILL.md"):
        registry.register_from_path(path.parent)
    for name in ("auto-research", owner_name):
        registry.register_from_path(ROOT / "skills" / name)
    executor = SkillExecutor(agent=SimpleNamespace(), registry=registry)
    owner = registry.get(owner_name)
    executor._active_orchestrator = registry.get("auto-research")
    executor._active_skill = owner
    executor.get_active_workflow_status()
    initial = executor.export_execution_state()
    activate = ActivateSkillTool(executor)
    deactivate = DeactivateSkillTool(executor)
    for name in (
        "iai-l1-core-module", f"iai-l2-{planner}", f"iai-l3-{designer}",
        "iai-l4-auto-research-steering-renderer", "iai-l1-core-module",
        f"iai-l2-{planner}", "iai-l3-research-steering-execution",
    ):
        await activate.execute(skill_name=name)
        assert executor.get_active_skill().name == name
        assert executor.has_active_helper()
        await deactivate.execute()
        assert executor.get_active_skill() is owner
        assert not executor.has_active_helper()
    final = executor.export_execution_state()
    for key in ("_workflow_states_by_ws", "_completed_stages_by_ws", "_skipped_stages_by_ws"):
        assert final[key] == initial[key]


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_name", ["research-topic-init", "research-solution-survey"])
async def test_direct_research_owner_can_suspend_for_iai_helper(tmp_path, monkeypatch, owner_name):
    registry = SkillRegistry()
    for name in ("auto-research", owner_name, "iai-l1-core-module"):
        registry.register_from_path(ROOT / "skills" / name)
    executor = SkillExecutor(agent=SimpleNamespace(), registry=registry)
    monkeypatch.setattr(executor, "_ensure_skill_deps", lambda skill: None)
    executor.bind_workspace_scope(str(tmp_path))
    (tmp_path / "workflow_plan.json").write_text(json.dumps({"planned_stages": [owner_name]}))
    assert executor.activate_skill(owner_name) is not None
    initial = executor.export_execution_state()
    result = await ActivateSkillTool(executor).execute(skill_name="iai-l1-core-module")
    assert executor.get_active_skill().name == "iai-l1-core-module", result
    assert executor.has_active_helper()
    await DeactivateSkillTool(executor).execute()
    assert executor.get_active_skill().name == owner_name
    assert not executor.has_active_helper()
    final = executor.export_execution_state()
    for key in ("_workflow_states_by_ws", "_completed_stages_by_ws", "_skipped_stages_by_ws"):
        assert final[key] == initial[key]


def test_presentation_design_loads_shared_information_guidance():
    registry = SkillRegistry()
    for name in ("iai-l1-core-module", "iai-l3-presentation-design"):
        registry.register_from_path(ROOT / "skills" / name)
    executor = SkillExecutor(agent=SimpleNamespace(), registry=registry)
    assert executor.activate_skill("iai-l3-presentation-design") is not None
    for reference in (
        "presentation-design-guidance", "presentation-design-filling-guide",
    ):
        assert executor.get_reference(reference)



def test_all_research_stages_own_shared_progress_record():
    for stage in ("auto-research", *STAGES):
        text = (ROOT / "skills" / stage / "SKILL.md").read_text(encoding="utf-8")
        assert "references/stage-progress-filling-guide.md" in text, stage
        assert "templates/stage-progress.template.json" in text, stage
        assert "progress/current.json" in text, stage
        section = re.split(
            r"(?m)^#[# ]*Progress Reporting[ \t]*$", text, maxsplit=1,
        )[1].split("\n#", 1)[0]
        for field in ("milestone", "barriers", "next", "stage", "status"):
            assert field in section.lower(), (stage, field)
        assert f"{stage}.json" not in text, stage
        assert "snapshot" not in section.lower(), stage
        assert "index.json" not in section, stage


def test_report_writing_and_presentation_are_separate():
    progress = ROOT / "skills/iai-l2-research-progress"
    content = (progress / "SKILL.md").read_text()
    metadata, _ = parse_skill_md(content)
    assert metadata.requires == ["iai-l1-core-module"]
    for name in ("overview-report", "detail-report"):
        content = (progress / "references" / f"{name}.md").read_text()
        assert "Markdown" in content
        assert "iai-l2-research-progress" in content
        assert "resolve_progress_action" not in content
    content = (ROOT / "skills/iai-l3-presentation-design/SKILL.md").read_text()
    assert "presentation-design.template.json" in content
    assert "full semantic `widget_contract`" in content
    assert "Do not\nmerge the semantic fields into that template" in content
    template_dir = ROOT / "skills/iai-l3-presentation-design/templates"
    templates = list(template_dir.glob("*.json"))
    assert len(templates) == 1
    template = json.loads(templates[0].read_text())
    assert set(template) == {"blocks"}
    block = template["blocks"][0]
    assert set(block) == {"order", "content", "design"}
    assert block["order"] == 1
    assert set(block["design"]) == {"format", "organization", "emphasis"}
    assert isinstance(block["design"]["format"], list)
    guide = (template_dir.parent / "references/presentation-design-filling-guide.md").read_text()
    assert "../templates/presentation-design.template.json" in guide


def test_renderer_loads_publication_contract():
    registry = SkillRegistry()
    for name in ("iai-l1-core-module", "iai-l4-research-progress-renderer"):
        registry.register_from_path(ROOT / "skills" / name)
    executor = SkillExecutor(agent=SimpleNamespace(), registry=registry)
    assert executor.activate_skill("iai-l4-research-progress-renderer") is not None
    assert executor.get_reference("publication-contract")


def test_renderer_requires_working_original_chart_interactions():
    content = (ROOT / "skills/iai-l4-research-progress-renderer/SKILL.md").read_text()
    assert "Chart tooltips,\n   filtering, and series toggles" in content
    assert "`series.style.display`" in content
    assert "`series.hidden` does not hide an SVG" in content
    assert "changes the visible\n   plotted marks" in content
    assert "Hover and keyboard-focus" in content
    assert "Unequal numeric intervals must have proportional spacing" in content
    assert "both plotted marks and ticks from the same declared" in content


def test_steering_restores_widgets_without_changing_progress_dispatch():
    bootstrap = (ROOT / "src/copanion/core/bootstrap.py").read_text(encoding="utf-8")
    server = (ROOT / "src/copanion/api/server.py").read_text(encoding="utf-8")
    frontend = (ROOT / "frontend/app.js").read_text(encoding="utf-8")
    l1 = (ROOT / "skills/iai-l1-core-module/SKILL.md").read_text(encoding="utf-8")

    assert "RenderHtmlWidgetTool" in bootstrap
    assert "widget_input_fn_var" in server
    assert "widget_restores" in server
    assert 'msg_type == "widget_response"' in server
    assert "progress_manager.schedule_details(" in server
    assert 'action_ack["detail_progress_id"]' in server
    assert "await reporter.progress_manager.request_details(" not in server
    assert "asyncio.create_task(resolve_progress_action(" in server
    assert "action_key not in sess._progress_action_tasks" in server
    assert "emit=emit_detail" in server
    l2 = (ROOT / "skills/iai-l2-research-progress/SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "resolve_progress_action" not in l2
    assert "case 'widget_request':" not in frontend
    assert "window.submitWidget" in frontend
    assert "research-topic-scope" in l1
    assert "research-literature-evidence" in l1
    assert "writing-draft" not in l1
    assert "image-generation" not in l1


def test_stage_progress_template_and_guide_omit_version():
    base = ROOT / "skills/auto-research"
    template = json.loads(
        (base / "templates/stage-progress.template.json").read_text(encoding="utf-8")
    )
    guide = (base / "references/stage-progress-filling-guide.md").read_text(
        encoding="utf-8"
    )
    assert "schema_version" not in template
    assert "schema_version" not in guide


def test_stage_progress_template_includes_barrier_evidence():
    template = json.loads(
        (ROOT / "skills/auto-research/templates/stage-progress.template.json")
        .read_text(encoding="utf-8")
    )
    assert set(template["milestone"]) == {"description", "evidence_paths"}
    assert isinstance(template["milestone"]["evidence_paths"], list)
    assert all(
        isinstance(path, str) and path.strip()
        for path in template["milestone"]["evidence_paths"]
    )
    assert set(template["barriers"]) == {"description", "evidence_paths"}
    assert isinstance(template["barriers"]["evidence_paths"], list)
    assert all(isinstance(path, str) and path.strip() for path in template["barriers"]["evidence_paths"])
    assert set(template["next_steps"]) == {"description"}
    for field in ("milestone", "barriers", "next_steps"):
        assert isinstance(template[field]["description"], str)
        assert template[field]["description"].strip()
    assert "outputs" not in template
    assert "stage_detail" not in template
    assert "artifact_refs" not in template
    assert "revision" not in template
    assert "updated_at" not in template


def test_reporter_preserves_stage_owned_experiment_findings(tmp_path):
    progress_dir = tmp_path / "progress"
    progress_dir.mkdir(parents=True)
    record = {
        "schema_version": "2.0",
        "stage": "research-experiment-run",
        "status": "in_progress",
        "milestone": {
            "description": "Typed feedback restored formal validity to 1.0.",
            "evidence_paths": ["experiment/results.jsonl"],
        },
        "barriers": {
            "description": "The oracle-backed controller limits interpretation to synthetic results.",
        },
        "next_steps": {"description": "Run ablation"},
    }
    (progress_dir / "current.json").write_text(json.dumps(record), encoding="utf-8")
    builder = ResearchProgressSnapshotBuilder(_Agent(tmp_path))

    context = builder.build(
        task="Research task", step=7, elapsed=600, milestone="", revision=1
    )

    assert context["stage_family"] == "experiment"
    assert context["current"] == record
    assert context["current"]["milestone"] == record["milestone"]
    assert context["current"]["milestone"]["evidence_paths"] == [
        "experiment/results.jsonl"
    ]


def test_reporter_uses_frozen_current_even_during_stage_transition(tmp_path):
    progress_dir = tmp_path / "progress"
    progress_dir.mkdir(parents=True)
    artifact = tmp_path / "idea" / "review.md"
    artifact.parent.mkdir()
    artifact.write_text("Grounded review", encoding="utf-8")
    record = {
        "stage": "research-direction-literature-review",
        "status": "completed",
        "milestone": {
            "description": "The literature review supports continuing the Direction.",
            "evidence_paths": ["idea/review.md"],
        },
    }
    (progress_dir / "current.json").write_text(json.dumps(record), encoding="utf-8")

    context = ResearchProgressSnapshotBuilder(_Agent(tmp_path)).build(
        task="Research task", step=4, elapsed=900, milestone="ignored", revision=2
    )

    assert context["current"] == record
    assert context["active_stage"] == "research-direction-literature-review"
    assert context["framework_active_stage"] == "research-experiment-run"
    assert context["evidence_manifest"] == ["idea/review.md"]


def test_unresolved_cards_restore_but_resolved_cards_do_not():
    session = _TaskSession("session-test")
    for progress_id in ("progress:one", "progress:two"):
        session.append_event({
            "type": "human_response", "content": "Progress",
            "progress_card": {"id": progress_id, "revision": 1},
        })
    session.resolve_progress_card("progress:one")
    assert session.unresolved_progress_card("progress:one") is None
    assert session.unresolved_progress_card("progress:two")["id"] == "progress:two"
    restored = session.progress_card_restore_events([])
    assert [event["progress_card"]["id"] for event in restored] == ["progress:two"]


def test_presentation_review_maps_to_manuscript_family(tmp_path):
    expected_families = {
        "framing": {"research-topic-init", "research-direction-formulation"},
        "evidence": {
            "research-literature-search",
            "research-direction-literature-review",
            "research-novelty-check",
        },
        "readiness": {
            "research-method-design",
            "research-experiment-design",
            "research-code-generation",
        },
        "experiment": {"research-experiment-run", "research-result-analysis"},
        "manuscript": {
            "research-paper-draft",
            "research-manuscript-review",
            "research-presentation-review",
            "research-latex-export",
        },
    }
    for family, stages in expected_families.items():
        for stage in stages:
            assert ResearchProgressSnapshotBuilder.stage_family(stage) == family


@pytest.mark.parametrize(("stage", "family"), zip(STAGES, (
    "framing", "framing", "evidence", "readiness", "readiness", "experiment",
    "experiment", "experiment", "manuscript", "manuscript", "manuscript", "manuscript",
)))
def test_current_research_stages_have_matching_progress_capabilities(stage, family):
    assert ResearchProgressSnapshotBuilder.stage_family(stage) == family
    content = (ROOT / "skills/iai-l2-research-progress/SKILL.md").read_text()
    assert f"`{stage}`" in content


@pytest.mark.parametrize(("skill", "script", "template"), [
    ("iai-l2-research-progress", "load_report_template", "progress-report.template.md"),
    ("iai-l3-presentation-design", "load_presentation_template", "presentation-design.template.json"),
])
def test_sidecar_can_load_actual_templates_without_live_file_access(skill, script, template):
    root = ROOT / "skills" / skill
    registry = SkillRegistry()
    registry.register_from_path(ROOT / "skills/iai-l1-core-module")
    registry.register_from_path(root)
    executor = SkillExecutor(agent=SimpleNamespace(), registry=registry)
    assert executor.activate_skill(skill) is not None
    assert executor.get_script(script)
    result = subprocess.check_output(
        [sys.executable, str(root / "scripts" / f"{script}.py")], text=True,
    )
    assert result == (root / "templates" / template).read_text(encoding="utf-8")


def test_progress_gap_registry_routes_directly_to_one_semantic_design_l3():
    registry = (ROOT / "skills/iai-l2-research-progress/references/progress-realization.md").read_text()
    names = re.findall(r"`(iai-l3-[a-z-]+)`", registry)
    assert set(names) == {"iai-l3-presentation-design"}
    content = (ROOT / "skills/iai-l3-presentation-design/SKILL.md").read_text()
    routes = re.findall(r"\| `([^`]+)` \| `([^`]+)` \| `([^`]+)` \|", content)
    assert {gap: (widget, reference) for gap, widget, reference in routes} == {
        "research_framing_visibility_gap": ("progress_timeline", "profile-progress-timeline"),
        "literature_evidence_visibility_gap": ("evidence_overview", "profile-evidence-overview"),
        "method_readiness_visibility_gap": ("readiness_matrix", "profile-readiness-matrix"),
        "experiment_performance_visibility_gap": ("metric_dashboard", "profile-metric-dashboard"),
        "manuscript_release_visibility_gap": ("readiness_checklist", "profile-readiness-checklist"),
        "progress_detail_visibility_gap": ("progress_detail_report", "profile-progress-detail-report"),
    }
    assert len(routes) == 6
    assert "iai-l4-research-progress-renderer" in content
    assert "unsupported gap" in content
    assert "explicit contract error" in content


@pytest.mark.parametrize(("owner", "planner"), [
    ("research-topic-init", "research-topic-scope"),
    ("research-problem-formulation", "research-topic-scope"),
    ("research-problem-formulation", "research-literature-evidence"),
    ("research-solution-survey", "research-literature-evidence"),
])
def test_steering_is_wired_to_template_owning_research_stages(owner, planner):
    content = (ROOT / "skills" / owner / "SKILL.md").read_text()
    assert "iai-l2-" not in content
    assert "planner_id" not in content
    assert "iai-l1-core-module" in content
    assert "request_id" in content
    assert "templates/" in content
    assert "dismissal" in content.lower()


def test_steering_return_boundaries_use_current_registry_and_supported_transport():
    literature = (ROOT / "skills/iai-l2-research-literature-evidence/SKILL.md").read_text()
    for invariant in (
        "keep_paper_ids", "drop_paper_ids", "unique, disjoint", "request_id",
        "paper.json", "approve | revise_selection", "never means approval",
    ):
        assert invariant in literature
    renderer = (ROOT / "skills/iai-l4-auto-research-steering-renderer/SKILL.md").read_text()
    assert "`render_html_widget`" in renderer
    assert "iai-l1-core-module" in renderer
    assert "response verbatim" in renderer
    assert "window.configureSteering({collectValues, validateValues})" in renderer


def test_external_skills_only_name_the_l1_iai_entry_point():
    for path in (ROOT / "skills").glob("*/SKILL.md"):
        if path.parent.name.startswith("iai-"):
            continue
        content = path.read_text()
        assert not re.search(r"iai-l[2-4]-", content), path
        assert "planner_id: research-" not in content, path
    core = (ROOT / "skills/iai-l1-core-module/SKILL.md").read_text()
    assert "They need not supply a planner ID" in core
    assert "L1 assigns `planner_id`" in core


def test_steering_returns_take_precedence_over_original_gaps():
    core = (ROOT / "skills/iai-l1-core-module/SKILL.md").read_text()
    assert core.index("| A bound `steering_return`") < core.index("| Unresolved scope")
    assert "takes precedence over the original unresolved request" in core
    assert "state_snapshot.steering_return" in core
    assert "nonempty `prior_returns`" in core
    assert "do not reopen the" in core
    renderer = (ROOT / "skills/iai-l4-auto-research-steering-renderer/SKILL.md").read_text()
    assert "complete `steering_return` as the current routing" in renderer


def test_canonical_core_and_progress_handoffs_have_required_fields():
    core = (ROOT / "skills/iai-l1-core-module/SKILL.md").read_text()
    handoff = json.loads(re.findall(r"```json\n(.*?)\n```", core, re.DOTALL)[0])
    assert set(handoff) == {
        "handoff_type", "decision", "selected_planner", "state_snapshot",
    }
    assert handoff["handoff_type"] == "core_handoff"
    assert set(handoff["state_snapshot"]) == {"user_text", "prior_returns"}
    content = (ROOT / "skills/iai-l2-research-progress/SKILL.md").read_text()
    planner = json.loads(re.findall(r"```json\n(.*?)\n```", content, re.DOTALL)[0])
    assert set(planner) == {
        "handoff_type", "planner_id", "planner_decision", "widget_composition",
        "gap_requests", "return_to",
    }
    assert planner["widget_composition"] == "sequential"
    assert planner["return_to"] == "iai-l1-core-module"
    assert "execution_instruction" not in planner
    gap = planner["gap_requests"][0]
    assert set(gap) == {
        "gap_type", "interaction_goal", "iai_binding", "expected_return",
        "display_context", "order", "depends_on_previous",
    }
    assert set(gap["iai_binding"]) == {
        "source_nodes", "maps_to_edge", "target_node", "reason",
    }
    assert gap["order"] == 1
    assert gap["depends_on_previous"] is False
    assert not {"widget_type", "target_widget", "renderer", "html", "css", "js"} & gap.keys()


def test_one_l3_owns_realization_and_design_and_steering_keeps_execution_authority():
    design = (ROOT / "skills/iai-l3-presentation-design/SKILL.md").read_text()
    assert "Build Core's complete semantic `widget_contract`" in design
    assert "Do not rediagnose the gap" in design
    assert "not additional skill activations" in design
    assert "do not output HTML/CSS/JS" in design
    for planner in ("research-topic-scope", "research-literature-evidence"):
        content = (ROOT / "skills" / f"iai-l2-{planner}" / "SKILL.md").read_text()
        assert "execution_instruction" in content
        assert "iai-l3-research-steering-execution" in content


@pytest.mark.parametrize(("primitive", "archetype", "specialized"), [
    ("progress-timeline", "milestone_timeline", "framing_artifact_status"),
    ("evidence-overview", "evidence_overview", "evidence_coverage_and_quality"),
    ("readiness-matrix", "readiness_matrix", "method_and_implementation_readiness"),
    ("metric-dashboard", "metric_dashboard", "findings_and_performance_evidence"),
    ("readiness-checklist", "readiness_checklist", "manuscript_and_release_readiness"),
    ("progress-detail-report", "progress_detail_report", "focused_detail"),
])
def test_sidecar_capabilities_define_complete_reference_presentation_profiles(primitive, archetype, specialized):
    registry = SkillRegistry()
    for name in ("iai-l1-core-module", "iai-l3-presentation-design"):
        registry.register_from_path(ROOT / "skills" / name)
    executor = SkillExecutor(agent=SimpleNamespace(), registry=registry)
    assert executor.activate_skill("iai-l3-presentation-design") is not None
    content = executor.get_reference(f"profile-{primitive}")
    assert content
    assert content.startswith("# ")
    assert "activate_skill(" not in content
    assert "## Handoff" not in content
    profile = json.loads(re.findall(r"```json\n(.*?)\n```", content, re.DOTALL)[0])
    assert set(profile) == {
        "archetype", "summary", "content", "interaction", "appearance",
        "signature_features", "anatomy", "responsive_layout", "section_labels",
    }
    assert profile["archetype"] == archetype
    assert profile["summary"]
    for key in ("content", "interaction", "appearance", "signature_features", "anatomy"):
        assert isinstance(profile[key], list) and all(isinstance(item, str) and item for item in profile[key])
    assert set(profile["responsive_layout"]) == {"wide", "narrow"}
    assert profile["anatomy"][0] == "header_and_progress"
    assert profile["anatomy"][-1] == "optional_controls"
    assert specialized in profile["anatomy"]
    assert "dev-inflak" in content
    if primitive == "progress-detail-report":
        assert profile["anatomy"] == ["header_and_progress", "focused_detail", "optional_controls"]
        assert "mandatory_triad" not in profile["content"]
    else:
        assert profile["anatomy"][1] == "milestone_and_current_risk"
        assert profile["section_labels"]["next"] == "What happens next"
        assert "what_happens_next" in profile["anatomy"]


def test_sidecar_profile_adapter_preserves_research_shell_and_publication_contract():
    design = (ROOT / "skills/iai-l3-presentation-design/SKILL.md").read_text()
    adapter = (ROOT / "skills/iai-l3-presentation-design/references/sidecar-presentation.md").read_text()
    renderer = (ROOT / "skills/iai-l4-research-progress-renderer/SKILL.md").read_text()
    assert 'get_skill_reference(reference_name="sidecar-presentation")' in design
    for field in ("archetype", "anatomy", "responsive", "section"):
        assert field in design
    for invariant in (
        "four-argument publication API", "optional", "0-3 points",
        "not the donor's", "existing User intervention panel",
        "original free-text question", "Completed-run",
    ):
        assert invariant.lower() in (adapter + renderer).lower()
    assert "not with the donor's whole-card renderer" in renderer
    template = json.loads(
        (ROOT / "skills/iai-l3-presentation-design/templates/presentation-design.template.json").read_text()
    )
    for block in template["blocks"]:
        assert isinstance(block["content"], str)
        assert isinstance(block["design"]["format"], list)
        assert isinstance(block["design"]["organization"], str)
        assert isinstance(block["design"]["emphasis"], str)


def test_widget_host_css_uses_iai_namespace_not_donor_branding():
    for name in ("app.js", "styles.css"):
        content = (ROOT / "frontend" / name).read_text()
        assert "iai-widget-shell" in content
        assert "inflak-widget-" not in content
