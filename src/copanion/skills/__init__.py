"""Skills module for Copanion.

Skills are file-based instruction packages that Claude loads dynamically to improve
performance on specialized tasks. This implementation follows the Anthropic Skills
specification (https://github.com/anthropics/skills).

A skill is a folder containing:
- SKILL.md (required): Instructions with YAML frontmatter (name, description)
- scripts/ (optional): Executable Python/Bash scripts
- references/ (optional): Documentation loaded into context as needed
- assets/ (optional): Files used in output (templates, images, fonts)

Users can easily add new skills by creating a folder with a SKILL.md file.
"""

from copanion.skills.loader import Skill, SkillLoader, SkillStep, parse_skill_md
from copanion.skills.registry import SkillRegistry, get_skill_registry
from copanion.skills.executor import SkillExecutor

__all__ = [
    "Skill",
    "SkillLoader",
    "SkillStep",
    "SkillRegistry",
    "SkillExecutor",
    "parse_skill_md",
    "get_skill_registry",
]
