"""Example: Using File-Based Skills (Anthropic-style)

This example demonstrates how to:
1. Load skills from directories
2. Match skills to user input
3. Activate skills and inject instructions
4. Run skill scripts
5. Create custom skills
"""

from pathlib import Path

from copanion import Agent, OpenAIClient
from copanion.skills import SkillExecutor, SkillRegistry, Skill
from copanion.tools.search import WebSearchTool
from copanion.tools.file import ReadFileTool
from copanion.utils import get_settings


def main():
    """Demonstrate file-based skill usage."""
    
    # Initialize settings and LLM client
    settings = get_settings()
    llm_client = OpenAIClient(
        api_key=settings.openai_api_key,
        model=settings.openai_model,
    )
    
    # Create agent with tools
    tools = [
        WebSearchTool(),
        ReadFileTool(),
    ]
    agent = Agent(
        llm_client=llm_client,
        tools=tools,
    )
    
    # Set up skills directory
    skills_dir = Path(__file__).parent.parent / "skills"
    
    # Create skill executor with skill directory
    executor = SkillExecutor(agent, skill_dirs=[skills_dir])
    
    print("=" * 60)
    print("Discovered Skills:")
    print("=" * 60)
    for skill_info in executor.list_skills():
        print(f"\n📦 {skill_info['name']}")
        print(f"   {skill_info['description'][:80]}...")
        if skill_info['scripts']:
            print(f"   Scripts: {', '.join(skill_info['scripts'])}")
    print()

    # Example 1: Find and activate a skill based on user input
    print("=" * 60)
    print("Example 1: Auto-Match Skill")
    print("=" * 60)
    
    user_input = "I need to research the latest developments in AI safety"
    
    skill_context = executor.find_and_activate(user_input, min_score=0.3)
    
    if skill_context:
        print(f"✓ Matched and activated skill: {executor.get_active_skill().name}")
        print(f"\nSkill instructions (first 500 chars):")
        print("-" * 40)
        print(skill_context[:500])
        print("...")
    else:
        print("✗ No skill matched")
    
    executor.deactivate_skill()
    print()

    # Example 2: Activate a specific skill
    print("=" * 60)
    print("Example 2: Activate Specific Skill")
    print("=" * 60)
    
    context = executor.activate_skill("pdf-processor")
    if context:
        skill = executor.get_active_skill()
        print(f"✓ Activated: {skill.name}")
        print(f"  Path: {skill.path}")
        print(f"  Scripts: {list(skill.scripts.keys())}")
        print(f"  References: {list(skill.references.keys())}")
        
        # Get a reference document
        ref = executor.get_reference("page_operations.md")
        if ref:
            print(f"\n  Reference 'page_operations.md' loaded ({len(ref)} chars)")
    
    executor.deactivate_skill()
    print()

    # Example 3: Get skills for system prompt
    print("=" * 60)
    print("Example 3: Skills for System Prompt")
    print("=" * 60)
    
    skills_prompt = executor.get_skills_for_prompt()
    print(skills_prompt)
    print()

    # Example 4: Validate a skill
    print("=" * 60)
    print("Example 4: Validate Skill")
    print("=" * 60)
    
    research_skill_path = skills_dir / "research"
    is_valid, message = executor.validate_skill(research_skill_path)
    print(f"Skill 'research' valid: {is_valid}")
    print(f"Message: {message}")


def create_custom_skill_example():
    """Show how to create a custom skill."""
    
    print("\n" + "=" * 60)
    print("Creating a Custom Skill")
    print("=" * 60)
    
    # Skills are just folders with SKILL.md files!
    # Here's how to create one:
    
    skill_content = '''---
name: my-custom-skill
description: A custom skill for my specific workflow. Use when the user asks to do my special task.
---

# My Custom Skill

## Overview
This skill helps with my specific workflow.

## Steps
1. First, do this
2. Then, do that
3. Finally, complete

## Guidelines
- Be thorough
- Check your work
'''
    
    print("To create a custom skill:")
    print()
    print("1. Create a folder: skills/my-custom-skill/")
    print("2. Create SKILL.md with frontmatter:")
    print("-" * 40)
    print(skill_content)
    print("-" * 40)
    print()
    print("3. Optionally add:")
    print("   - scripts/     - Python/Bash scripts")
    print("   - references/  - Documentation files")
    print("   - assets/      - Templates, images, etc.")
    print()
    print("That's it! The skill will be auto-discovered.")


if __name__ == "__main__":
    main()
    create_custom_skill_example()
