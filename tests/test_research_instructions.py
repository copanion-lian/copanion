from types import SimpleNamespace

import pytest

from copanion.core.agent import Agent
from copanion.core.research_instructions import instruction_record, persist_instructions


def test_original_preserved_and_followups_idempotent(tmp_path):
    item = instruction_record("  Keep this text.\n", "webui", 0)
    persist_instructions(str(tmp_path), "/auto-research Original\n", [item])
    persist_instructions(str(tmp_path), "Replacement", [item])
    assert (tmp_path / "user/initial_instruction.md").read_text() == "/auto-research Original\n"
    text = (tmp_path / "user/followup_instructions.md").read_text()
    assert text.count(item["id"]) == 1
    assert "1970-01-01T00:00:00+00:00 · webui" in text
    assert "  Keep this text.\n" in text


@pytest.mark.parametrize("source,recorded", [("cli", True), ("webui", True),
                                            ("iai_progress", False), ("user", False)])
def test_steering_sources(tmp_path, source, recorded):
    agent = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path / "logs"))
    agent._exec_ctx.workspace_root = str(tmp_path)
    agent._research_initial_instruction = "Original research request"
    agent._record_research_instructions(activate=True)
    agent.steer("  Follow up\n", source=source)
    path = tmp_path / "user/followup_instructions.md"
    assert path.exists() is recorded
    if recorded:
        assert "  Follow up\n" in path.read_text()
    assert agent._pending_steers[-1]["message"] == "Follow up"


def test_deferred_selection_records_prior_steering_but_not_other_tasks(tmp_path):
    agent = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path / "logs"))
    agent._exec_ctx.workspace_root = str(tmp_path)
    agent._research_initial_instruction = "Research requested without a slash command"
    agent.steer("Additional requirement", source="webui")
    assert not (tmp_path / "user").exists()
    agent._record_research_instructions(activate=True)
    assert (tmp_path / "user/initial_instruction.md").read_text() == agent._research_initial_instruction
    assert "Additional requirement" in (tmp_path / "user/followup_instructions.md").read_text()


def test_resumed_workflow_and_subagent_exclusion(tmp_path):
    agent = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path / "logs"))
    agent._exec_ctx.workspace_root = str(tmp_path)
    agent._research_initial_instruction = "Resume"
    agent.skill_executor = SimpleNamespace(get_active_workflow_status=lambda: {
        "workflow": {"id": "auto-research"}})
    agent._exec_ctx.subagent_depth = 1
    agent._record_research_instructions()
    assert not (tmp_path / "user").exists()
    agent._exec_ctx.subagent_depth = 0
    agent._record_research_instructions()
    assert (tmp_path / "user/initial_instruction.md").read_text() == "Resume"


def test_explicit_auto_research_activation_records_initial(tmp_path):
    agent = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path / "logs"))
    agent._exec_ctx.workspace_root = str(tmp_path)
    agent._research_initial_instruction = "/auto-research Study quantization"
    active = []
    agent.skill_executor = SimpleNamespace(
        registry=SimpleNamespace(list_skills=lambda: ["auto-research"]),
        get_active_skill=lambda: SimpleNamespace(name=active[-1]) if active else None,
        activate_skill=active.append,
    )
    agent._maybe_auto_activate_skill(agent._research_initial_instruction)
    agent._maybe_auto_activate_skill(agent._research_initial_instruction)
    assert active == ["auto-research"]
    assert (tmp_path / "user/initial_instruction.md").read_text() == agent._research_initial_instruction


def test_instruction_symlink_rejected(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("untouched")
    (tmp_path / "user").mkdir()
    (tmp_path / "user/initial_instruction.md").symlink_to(outside)
    with pytest.raises(ValueError):
        persist_instructions(str(tmp_path), "new", [])
    assert outside.read_text() == "untouched"
