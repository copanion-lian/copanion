"""Loading skill bodies must not mutate the discovery catalog sent to the model."""

from unittest.mock import MagicMock

from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import Skill, SkillLoader, SkillMetadata
from copanion.skills.registry import SkillRegistry


def make_skill(tmp_path):
    root = tmp_path / "readiness"
    (root / "scripts").mkdir(parents=True)
    (root / "references").mkdir()
    (root / "SKILL.md").write_text(
        "---\nname: readiness\ndescription: Check readiness\n---\nReview the task.\n"
    )
    for name in ["z_check.py", "a_check.sh"]:
        (root / "scripts" / name).write_text("SCRIPT BODY")
    (root / "scripts" / "ignored.bin").write_bytes(b"\xff")
    (root / "scripts" / "directory.py").mkdir()
    (root / "references" / "guide.md").write_text("REFERENCE BODY")
    (root / "references" / "ignored.bin").write_bytes(b"\xff")
    return root


def test_catalog_is_identical_before_and_after_real_activation(tmp_path):
    root = make_skill(tmp_path)
    registry = SkillRegistry([tmp_path])
    skill = registry.get("readiness")
    # Discovery lists names without reading any resource bodies.
    assert skill.scripts == {} and skill.references == {}
    before = registry.get_skills_for_prompt()
    summary = registry.get_skill_summary("readiness")
    assert "**Scripts:** a_check.sh, z_check.py" in before
    assert "**References:** guide.md" in before
    assert "ignored.bin" not in before and "directory.py" not in before
    assert "SCRIPT BODY" not in before and "REFERENCE BODY" not in before

    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor.activate_skill("readiness")
    assert skill.get_script("z_check.py") == "SCRIPT BODY"
    assert skill.get_reference("guide.md") == "REFERENCE BODY"
    assert registry.get_skills_for_prompt() == before
    assert registry.get_skill_summary("readiness") == summary
    # The catalog also stays stable if disk contents change after discovery.
    (root / "references" / "later.md").write_text("NEW FILE")
    assert registry.get_skills_for_prompt() == before
    registry.rescan()
    assert "later.md" in registry.get_skills_for_prompt()


def test_lazy_and_eager_discovery_have_the_same_resource_index(tmp_path):
    root = make_skill(tmp_path)
    lazy = SkillLoader(lazy_load_resources=True).load(root)
    eager = SkillLoader(lazy_load_resources=False).load(root)
    assert lazy.script_names == eager.script_names == ("a_check.sh", "z_check.py")
    assert lazy.reference_names == eager.reference_names == ("guide.md",)
    assert lazy.scripts == {} and lazy.references == {}


def test_in_memory_resources_are_indexed_for_programmatically_created_skills(tmp_path):
    skill = Skill(path=tmp_path / "virtual", metadata=SkillMetadata(name="virtual", description="test"),
                  instructions="test", scripts={"check.py": "pass"}, references={"guide.md": "guide"})
    registry = SkillRegistry()
    registry.register(skill)
    before = registry.get_skills_for_prompt()
    skill.scripts.clear()
    skill.references.clear()
    assert registry.get_skills_for_prompt() == before


async def test_real_activation_delivery_resume_and_failed_guard(tmp_path, monkeypatch):
    from copanion.core.agent import Agent
    from copanion.core.context import MessageRole
    from copanion.core.context_store import ContextSnapshotStore
    from copanion.tools.skill_tools import ActivateSkillTool
    from copanion.skills.instructions import instruction_block

    class LLM:
        def validate_config(self):
            return True

    make_skill(tmp_path)
    registry = SkillRegistry([tmp_path])
    agent = Agent(LLM(), tools=[], debug=False, persist_context=False)
    executor = SkillExecutor(agent=agent, registry=registry)
    agent.skill_executor = executor
    tool = ActivateSkillTool(executor)
    result = await tool.execute("readiness")
    body = instruction_block(executor.get_active_skill_context(include_workflow=False))
    assert body in result
    agent.context.add_message(MessageRole.ASSISTANT, "", metadata={
        "tool_calls": [{"id": "activation", "name": "activate_skill", "input": {"skill_name": "readiness"}}]})
    agent.context.add_message(MessageRole.TOOL, result, metadata={
        "tool_name": "activate_skill", "tool_call_id": "activation"})
    agent._refresh_dynamic_context_frames()
    assert not any(m.metadata.get("dynamic_context_frame_key") == "skill"
                   for m in agent.context.conversation_history)

    store = ContextSnapshotStore(tmp_path, "skill-result")
    store.save(agent.context)
    agent.context = store.load()
    agent._refresh_dynamic_context_frames()
    assert sum(body in str(m.content) for m in agent.context.conversation_history) == 1
    assert not any(m.metadata.get("dynamic_context_frame_key") == "skill"
                   for m in agent.context.conversation_history)

    target = Skill(path=tmp_path / "target", metadata=SkillMetadata(
        name="target", description="test"), instructions="TARGET SECRET RULE")
    registry.register(target)
    original = executor.get_active_skill()
    monkeypatch.setattr(executor, "run_step_transition_guard", lambda *a, **k: "HARD BLOCK: guard rejected")
    rejected = await tool.execute("target")
    assert "guard rejected" in rejected
    assert "TARGET SECRET RULE" not in rejected
    assert "## ACTIVE SKILL INSTRUCTIONS" not in rejected
    assert executor.get_active_skill() is original
    agent._refresh_dynamic_context_frames()
    assert not any("TARGET SECRET RULE" in str(m.content) for m in agent.context.conversation_history)
