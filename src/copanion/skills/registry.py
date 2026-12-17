"""Skill registry for discovering and managing file-based skills.

The registry scans directories for skill folders (containing SKILL.md)
and provides skill discovery based on user input matching.
"""

import re
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from loguru import logger

from copanion.skills.loader import Skill, SkillLoader, parse_skill_md


class SkillRegistry:
    """Registry for discovering and managing file-based skills.
    
    Scans skill directories for SKILL.md files and provides:
    - Skill discovery and loading
    - Matching skills to user input based on description
    - Skill metadata access
    """

    def __init__(self, skill_dirs: Optional[List[Path]] = None):
        """Initialize skill registry.
        
        Args:
            skill_dirs: List of directories to scan for skills.
                        If None, uses default locations.
        """
        self._skills: Dict[str, Skill] = {}
        self._aliases: Dict[str, str] = {}
        self._skill_dirs: List[Path] = []
        self._skill_sources: Dict[str, Path] = {}
        self._duplicates_ignored: int = 0
        self._conflicts: List[Tuple[str, str, str]] = []
        self._loader = SkillLoader(lazy_load_resources=True)
        
        if skill_dirs:
            for d in skill_dirs:
                self.add_skill_directory(d)
    
    def add_skill_directory(self, directory: Path, scan: bool = True) -> None:
        """Add a directory to scan for skills.
        
        Args:
            directory: Path to directory containing skill folders
            scan: If True, immediately scan for skills
        """
        directory = Path(directory).resolve()
        
        if not directory.exists():
            logger.warning(f"Skill directory does not exist: {directory}")
            return
        
        if directory not in self._skill_dirs:
            self._skill_dirs.append(directory)
            logger.debug(f"Added skill directory: {directory}")
        else:
            self._duplicates_ignored += 1
            logger.debug(f"Ignoring duplicate skill directory: {directory}")
            return
        
        if scan:
            self._scan_directory(directory)
    
    def _scan_directory(self, directory: Path) -> int:
        """Scan a directory for skill folders.
        
        Looks for directories containing SKILL.md, and also discovers
        stage sub-skills (standalone .md files in stages/ subdirectories).
        
        Args:
            directory: Directory to scan
            
        Returns:
            Number of skills found
        """
        count = 0
        
        for item in directory.iterdir():
            if item.is_dir():
                skill_md = item / "SKILL.md"
                if skill_md.exists():
                    try:
                        skill = self._loader.load(item)
                        if self._register_discovered(skill, item):
                            count += 1
                            logger.info(f"Discovered skill: {skill.name}")
                        
                        # Discover stage sub-skills in stages/ subdirectory
                        stages_dir = item / "stages"
                        if stages_dir.is_dir():
                            count += self._scan_stages(stages_dir, parent_path=item)
                    except Exception as e:
                        logger.warning(f"Failed to load skill from {item}: {e}")
        
        return count

    def _scan_stages(self, stages_dir: Path, parent_path: Path) -> int:
        """Scan a stages/ directory for sub-skill .md files.
        
        Each .md file is treated as a lightweight skill with YAML frontmatter.
        The file is registered as a standalone skill that can be activated
        by name (e.g. ``activate_skill("01-topic-init")``).
        
        Args:
            stages_dir: Path to the stages/ directory
            parent_path: Path of the parent skill directory
            
        Returns:
            Number of stage sub-skills registered
        """
        count = 0
        for md_file in sorted(stages_dir.glob("*.md")):
            try:
                content = md_file.read_text(encoding="utf-8")
                metadata, instructions = parse_skill_md(content)
                original_name = metadata.name
                canonical_name = _strip_number_prefix(original_name)
                metadata = replace(
                    metadata,
                    name=canonical_name,
                    aliases=[],
                    parent_skill=metadata.parent_skill or parent_path.name,
                    legacy_stage_name=None,
                )
                skill = Skill(
                    path=parent_path,  # associate with parent skill dir
                    metadata=metadata,
                    instructions=instructions,
                )
                if self._register_discovered(skill, md_file):
                    count += 1
                    logger.debug(
                        f"Discovered workflow step skill: {skill.name}"
                        + (
                            f" (from legacy file: {original_name})"
                            if original_name != skill.name
                            else ""
                        )
                    )
            except Exception as e:
                logger.warning(f"Failed to load stage sub-skill from {md_file}: {e}")
        
        if count:
            logger.info(f"Discovered {count} stage sub-skills in {stages_dir}")
        return count

    def _register_discovered(self, skill: Skill, source_path: Path) -> bool:
        """Register a discovered skill while keeping duplicate scans quiet."""
        source = source_path.resolve()
        old_source = self._skill_sources.get(skill.name)
        if old_source is None:
            self.register(skill, override=True)
            self._skill_sources[skill.name] = source
            return True
        if old_source == source:
            self._duplicates_ignored += 1
            logger.debug(f"Ignoring duplicate skill {skill.name} from {source}")
            return False
        self._conflicts.append((skill.name, str(old_source), str(source)))
        logger.warning(
            f"Skill name conflict for {skill.name}: keeping {old_source}, ignoring {source}"
        )
        return False
    
    def rescan(self) -> int:
        """Rescan all skill directories for new/updated skills.
        
        Returns:
            Total number of skills loaded
        """
        self._skills.clear()
        self._aliases.clear()
        self._skill_sources.clear()
        self._duplicates_ignored = 0
        self._conflicts.clear()
        total = 0
        
        for directory in self._skill_dirs:
            total += self._scan_directory(directory)
        
        logger.info(f"Rescanned skill directories, found {total} skills")
        return total
    
    def register(self, skill: Skill, override: bool = False) -> None:
        """Manually register a skill.
        
        Args:
            skill: Skill to register
            override: If True, allow overriding existing skill
            
        Raises:
            ValueError: If skill already registered and override=False
        """
        if skill.name in self._skills and not override:
            raise ValueError(f"Skill already registered: {skill.name}")
        
        self._skills[skill.name] = skill
        self._skill_sources[skill.name] = skill.path.resolve()
        for alias in skill.metadata.aliases:
            if alias and (override or alias not in self._aliases):
                self._aliases[alias] = skill.name
        logger.debug(f"Registered skill: {skill.name}")
    
    def register_from_path(self, skill_path: Path, override: bool = False) -> Skill:
        """Load and register a skill from a path.
        
        Args:
            skill_path: Path to skill directory
            override: If True, allow overriding existing skill
            
        Returns:
            Loaded Skill object
        """
        skill = self._loader.load(skill_path)
        self.register(skill, override=override)
        return skill
    
    def unregister(self, skill_name: str) -> None:
        """Unregister a skill.
        
        Args:
            skill_name: Name of skill to unregister
            
        Raises:
            KeyError: If skill not found
        """
        primary = self._aliases.get(skill_name, skill_name)
        if primary not in self._skills:
            raise KeyError(f"Skill not found: {skill_name}")
        
        skill = self._skills.pop(primary)
        self._skill_sources.pop(primary, None)
        for alias in list(skill.metadata.aliases):
            self._aliases.pop(alias, None)
        logger.debug(f"Unregistered skill: {primary}")
    
    def get(self, skill_name: str) -> Optional[Skill]:
        """Get a skill by name.
        
        Args:
            skill_name: Skill name
            
        Returns:
            Skill or None if not found
        """
        return self._skills.get(self._aliases.get(skill_name, skill_name))

    def canonical_name(self, skill_name: str) -> str:
        """Return the primary registered name for ``skill_name``.

        Legacy numbered stage names such as ``01-topic-init`` are kept as
        aliases during the migration to ordinary workflow-step skills. Core
        code should compare canonical names so old and new calls update the
        same workflow state.
        """
        return self._aliases.get(skill_name, skill_name)
    
    def get_all(self) -> Dict[str, Skill]:
        """Get all registered skills.
        
        Returns:
            Dictionary of skill name -> Skill
        """
        return self._skills.copy()
    
    def list_skills(self, include_aliases: bool = True) -> List[str]:
        """List all skill names.
        
        Returns:
            List of skill names
        """
        names = set(self._skills.keys())
        if include_aliases:
            names.update(self._aliases.keys())
        return sorted(names)

    def list_primary_skills(self) -> List[str]:
        """List primary skill names, excluding compatibility aliases."""
        return sorted(self._skills.keys())
    
    def get_skills_for_prompt(self, include_instructions: bool = False) -> str:
        """Get a formatted list of skills for injection into system prompt.
        
        This follows Anthropic's approach: the LLM reads skill descriptions
        and decides which skill to activate based on semantic understanding.
        No code-based matching is used.
        
        Args:
            include_instructions: If True, include full skill instructions
            
        Returns:
            Formatted string describing available skills
        """
        if not self._skills:
            return ""
        
        skill_names = sorted(self._skills.keys())
        lines = ["## Available Skills\n"]
        lines.append(
            "You have access to the following **specialized workflow skills** "
            "(and ONLY these — nothing else is a skill):\n"
        )
        
        for skill in sorted(self._skills.values(), key=lambda s: s.name):
            lines.append(f"### {skill.name}")
            if skill.metadata.kind == "orchestrator":
                lines.append("**Type:** orchestrator skill")
            lines.append(f"**Description:** {skill.description}")
            if skill.metadata.when_to_use:
                lines.append(f"**When to use:** {skill.metadata.when_to_use}")
            if skill.metadata.steps:
                step_names = ", ".join(step.skill for step in skill.metadata.steps)
                lines.append(f"**Orchestrates:** {step_names}")
            
            if skill.script_names:
                lines.append(f"**Scripts:** {', '.join(skill.script_names)}")
            if skill.reference_names:
                lines.append(f"**References:** {', '.join(skill.reference_names)}")
            
            if include_instructions and skill.instructions:
                lines.append(f"\n**Instructions:**\n{skill.instructions[:500]}...")
            
            lines.append("")
        
        lines.append("---")
        lines.append(
            f"The preferred skill names are: {', '.join(skill_names)}. "
            "Do NOT invent skill names like 'browser', 'web-browser', 'research', etc.\n"
            "Browser tools (navigate, click, screenshot, fill, get_text, "
            "get_page_markdown, fetch_pdf) are regular tools — call them directly, "
            "NEVER via activate_skill."
        )
        
        return "\n".join(lines)
    
    def get_skill_summary(self, skill_name: str) -> Optional[str]:
        """Get a summary of a specific skill.
        
        Args:
            skill_name: Name of skill
            
        Returns:
            Formatted summary or None if not found
        """
        skill = self._skills.get(skill_name)
        if not skill:
            return None
        
        return f"""## {skill.name}

**Description:** {skill.description}

**Path:** {skill.path}

**Resources:**
- Scripts: {', '.join(skill.script_names) if skill.script_names else 'None'}
- References: {', '.join(skill.reference_names) if skill.reference_names else 'None'}
- Assets: {len(skill.assets)} files
"""
    
    def validate_skill(self, skill_path: Path) -> Tuple[bool, str]:
        """Validate a skill directory.
        
        Args:
            skill_path: Path to skill directory
            
        Returns:
            Tuple of (is_valid, message)
        """
        return self._loader.validate(skill_path)
    
    def to_dict(self) -> Dict[str, any]:
        """Convert registry to dictionary.
        
        Returns:
            Dictionary with skills and directories
        """
        return {
            "skills": {name: skill.to_dict() for name, skill in self._skills.items()},
            "aliases": dict(self._aliases),
            "skill_directories": [str(d) for d in self._skill_dirs],
        }

    def scan_stats(self) -> dict:
        return {
            "dirs": len(self._skill_dirs),
            "skills": len(self._skills),
            "duplicates_ignored": self._duplicates_ignored,
            "conflicts": list(self._conflicts),
        }


# Global registry instance
_global_registry: Optional[SkillRegistry] = None


def get_skill_registry() -> SkillRegistry:
    """Get the global skill registry.
    
    Returns:
        Global SkillRegistry instance
    """
    global _global_registry
    if _global_registry is None:
        _global_registry = SkillRegistry()
    return _global_registry


def _strip_number_prefix(name: str) -> str:
    """Return a mainstream skill name for legacy ``NN-name`` stage files."""
    m = re.match(r"^\d{2}-(.+)$", name)
    return m.group(1) if m else name
