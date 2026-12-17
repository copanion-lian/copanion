"""Workflow isolation regressions using independent temporary skill packages."""

import json
from types import SimpleNamespace

import pytest

from copanion.skills.executor import SkillExecutor
from copanion.skills.registry import SkillRegistry


@pytest.fixture
def registry(tmp_path):
    def write(name, **metadata):
        folder = tmp_path / name
        folder.mkdir()
        header = {"name": name, "description": "Synthetic guard fixture", **metadata}
        (folder / "SKILL.md").write_text(
            "---\n" + json.dumps(header) + "\n---\nFixture instructions.\n", encoding="utf-8",
        )
        return folder

    for family in ("alpha", "beta"):
        stages = [f"{family}-intake", f"{family}-report"]
        metadata = {"kind": "orchestrator", "steps": [{"skill": s} for s in stages]}
        if family == "alpha":
            metadata["critical_stages_script"] = "critical.py"
        folder = write(family, **metadata)
        if family == "alpha":
            (folder / "scripts").mkdir()
            (folder / "scripts/critical.py").write_text(
                "print(" + repr(json.dumps({"critical_stage_ids": stages})) + ")\n", encoding="utf-8",
            )
        for stage in stages:
            write(stage, parent_skill=family)
    for name in ("helper", "11-standalone", "12-standalone"):
        write(name)
    return SkillRegistry([tmp_path])


@pytest.fixture
def ex(registry):
    context = SimpleNamespace(get_environment_state=lambda key: None)
    return SkillExecutor(agent=SimpleNamespace(context=context), registry=registry)


@pytest.mark.parametrize("foreign", ["alpha-intake", "alpha-report"])
def test_cross_workflow_step_refused(ex, foreign):
    assert ex.activate_skill("beta") is not None
    assert ex.activate_skill("beta-intake") is not None
    assert ex.activate_skill(foreign) is None
    assert ex.get_active_skill().name == "beta-intake"


@pytest.mark.parametrize("family", ["alpha", "beta"])
def test_same_family_walk(ex, family):
    assert ex.activate_skill(family) is not None
    for step in (f"{family}-intake", f"{family}-report"):
        assert ex.activate_skill(step) is not None
        assert ex.get_active_skill().name == step
        ex.deactivate_skill()


def test_cold_start_workflow_step_without_master(ex):
    assert ex._last_master_skill_path is None
    assert ex.activate_skill("alpha-intake") is not None
    assert ex.get_active_skill().name == "alpha-intake"
    assert ex._last_master_skill_path is not None


def test_legitimate_cross_family_switch_via_master(ex):
    ex.activate_skill("beta")
    ex.activate_skill("beta-intake")
    ex.deactivate_skill()
    assert ex.activate_skill("alpha") is not None
    assert ex.activate_skill("alpha-intake") is not None


def test_critical_script_comes_from_own_parent(ex):
    ex.activate_skill("alpha")
    ex.activate_skill("alpha-intake")
    assert ex._resolve_critical_stage_ids() == {"alpha-intake", "alpha-report"}


@pytest.mark.parametrize("deactivated", [False, True])
def test_critical_script_is_not_borrowed_from_previous_family(ex, deactivated):
    ex.activate_skill("alpha")
    assert ex._resolve_critical_stage_ids()
    ex.deactivate_skill()
    ex.activate_skill("beta")
    ex.activate_skill("beta-intake")
    if deactivated:
        ex.deactivate_skill()
    assert ex._resolve_critical_stage_ids() is None


def test_stage_paths_keep_explicit_parent_metadata(registry):
    for family in ("alpha", "beta"):
        master, stage = registry.get(family), registry.get(f"{family}-intake")
        assert stage.metadata.parent_skill == master.name
        assert stage.path != master.path
    assert registry.get("alpha").path != registry.get("beta").path


def test_master_activation_refreshes_guard(ex):
    ex.activate_skill("alpha")
    assert ex._last_master_skill_path.name == "alpha"
    assert ex.activate_skill("alpha-intake") is not None


@pytest.mark.parametrize("name", ["helper", "11-standalone", "12-standalone"])
def test_standalone_skills_activate_without_workflow(ex, name):
    assert ex.activate_skill(name) is not None
    assert ex.get_active_skill().name == name


def test_standalone_numbered_skills_can_switch(ex):
    assert ex.activate_skill("11-standalone") is not None
    assert ex.activate_skill("12-standalone") is not None
    assert ex.get_active_skill().name == "12-standalone"
