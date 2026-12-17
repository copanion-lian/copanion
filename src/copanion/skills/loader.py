"""Skill loader for parsing SKILL.md files and loading skill resources.

This module handles loading file-based skills following the Anthropic Skills
specification. Each skill is a folder with:

- SKILL.md (required): YAML frontmatter + markdown instructions
- scripts/ (optional): Executable scripts
- references/ (optional): Reference documentation
- assets/ (optional): Output resources (templates, images, etc.)
"""

import re
import yaml
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger


@dataclass
class SkillStep:
    """A step declared by an orchestrator skill.

    Steps intentionally reference ordinary skills by name. Ordering and
    optionality live in the orchestrator manifest, not in filename prefixes.
    """

    skill: str
    id: Optional[str] = None
    description: Optional[str] = None
    required: Optional[str] = None

    @classmethod
    def from_raw(cls, raw: Any) -> "SkillStep":
        if isinstance(raw, str):
            return cls(skill=raw)
        if not isinstance(raw, dict):
            raise ValueError("Skill step must be a string or mapping")
        skill = str(raw.get("skill") or "").strip()
        if not skill:
            raise ValueError("Skill step missing required field: skill")
        return cls(
            skill=skill,
            id=str(raw.get("id") or skill).strip() or skill,
            description=(
                str(raw.get("description")).strip()
                if raw.get("description") is not None else None
            ),
            required=(
                str(raw.get("required")).strip()
                if raw.get("required") is not None else None
            ),
        )

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"skill": self.skill}
        if self.required:
            data["required"] = self.required
        if self.id:
            data["id"] = self.id
        if self.description:
            data["description"] = self.description
        return data


@dataclass
class SkillMetadata:
    """Skill metadata from YAML frontmatter."""
    name: str
    description: str
    license: Optional[str] = None
    on_complete: Optional[str] = None  # Script to run for completion validation
    # Blocking orchestrator-owned script run once at the successful terminal
    # boundary after foreground usage has been persisted.
    on_terminal: Optional[str] = None
    # Optional script (relative to the skill's ``scripts/`` dir) that an
    # ORCHESTRATOR skill can declare to run at every child workflow-step
    # activation/deactivation. The framework invokes it as
    # ``python <script> <workspace> <event> <stage_name>`` (event is
    # ``activate``|``deactivate``), captures stdout, and surfaces it to the
    # agent as an advisory observation. Generic hook (any iterative
    # orchestrator can use it); the auto-research skill uses it to drive the
    # milestone/LSM gate checks + heartbeats. Non-blocking by contract.
    on_step_transition: Optional[str] = None
    # Filename (relative to skill dir) of a markdown document that
    # spells out the LLM-judged completion criteria for this skill.
    # When set, the executor loads its content and the agent's
    # reflection judge receives it as additional context. Use this
    # for SEMANTIC checks ("abstract is coherent", "figures are
    # referenced from the body") that scripts cannot reliably
    # express. See ``docs/skills.md`` → "Validation: hybrid
    # script + LLM-as-judge" for the full convention.
    # False explicitly disables the judge, including parent inheritance.
    completion_criteria: str | bool | None = None
    # When enabled on an orchestrator, child-stage deactivation becomes a
    # two-phase protocol: completion checks, then prose handoff and activation.
    handoff_protocol: bool = False
    max_steps: Optional[int] = None  # Override agent max_steps when this skill is active
    max_reflections: Optional[int] = None  # Override agent max_reflections
    # Explicit anti-oscillation budgets for orchestrator workflows. Hook
    # presence alone must not weaken generic loop protection.
    max_stage_revisits: Optional[int] = None
    max_backward_jumps_per_stage: Optional[int] = None
    max_backward_jumps: Optional[int] = None
    # When ``canonical``, the orchestrator's ordered workflow rows own the
    # public task-plan projection. Other workflows keep independently authored
    # plans and are never rewritten by the agent core.
    plan_projection: Optional[str] = None
    # Orchestrator-owned derived/volatile state that must not make a stage
    # revisit look like a semantic workspace edit.
    workflow_fingerprint_ignore_paths: List[str] = field(default_factory=list)
    workflow_fingerprint_ignore_json_fields: Dict[str, List[str]] = field(
        default_factory=dict
    )
    when_to_use: Optional[str] = None
    kind: str = "atomic"  # "atomic" or "orchestrator"
    steps: List[SkillStep] = field(default_factory=list)
    aliases: List[str] = field(default_factory=list)
    parent_skill: Optional[str] = None
    legacy_stage_name: Optional[str] = None
    critical_stages_script: Optional[str] = None  # Script to determine critical stages for completion
    workspace_pattern: Optional[str] = None  # Glob pattern for workspace dirs relative to FILE_BASE_PATH
    # List of workspace-relative paths (supporting glob ``*``) that
    # together count as evidence that this stage completed. A stage is
    # considered "visited" when the current workspace contains any of
    # these files. When unset, evidence grounding falls back to the
    # in-session activation set.
    completion_evidence: List[str] = field(default_factory=list)
    # When True, this skill / stage only does meaningful work when an
    # interactive human channel is bound (the ``ask_human`` tool has a
    # real consumer behind it). In non-interactive runs — daemonized
    # service workers, scheduled overnight jobs, ``BYPASS_APPROVALS``
    # enabled, or any context with no ``ask_human_input_fn_var`` and
    # no stdin TTY — the framework will NOT treat this stage as
    # critical-unvisited and will NOT block downstream stages on it.
    # The agent may still activate it explicitly; it just won't be
    # forced. Used to keep optional clarification / approval gates
    # from stalling automated pipelines.
    requires_human_channel: bool = False
    # Names of other skills that MUST be loaded before this one. The
    # executor recursively activates each prerequisite (in declared
    # order) before the dependent skill, with memoization so a skill
    # is only loaded once per session. Cycles are broken at the first
    # repeat. This is the framework-side enforcement of the
    # ``## Prerequisites`` convention documented in skill bodies
    # (see ``ml-trainer-recsys/SKILL.md``).
    requires: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "license": self.license,
            "on_complete": self.on_complete,
            "on_terminal": self.on_terminal,
            "on_step_transition": self.on_step_transition,
            "completion_criteria": self.completion_criteria,
            "handoff_protocol": self.handoff_protocol,
            "max_steps": self.max_steps,
            "max_reflections": self.max_reflections,
            "max_stage_revisits": self.max_stage_revisits,
            "max_backward_jumps_per_stage": self.max_backward_jumps_per_stage,
            "max_backward_jumps": self.max_backward_jumps,
            "plan_projection": self.plan_projection,
            "workflow_fingerprint_ignore_paths": list(
                self.workflow_fingerprint_ignore_paths
            ),
            "workflow_fingerprint_ignore_json_fields": {
                path: list(fields)
                for path, fields in self.workflow_fingerprint_ignore_json_fields.items()
            },
            "when_to_use": self.when_to_use,
            "kind": self.kind,
            "steps": [s.to_dict() for s in self.steps],
            "aliases": list(self.aliases),
            "parent_skill": self.parent_skill,
            "legacy_stage_name": self.legacy_stage_name,
            "critical_stages_script": self.critical_stages_script,
            "workspace_pattern": self.workspace_pattern,
            "completion_evidence": list(self.completion_evidence),
            "requires_human_channel": self.requires_human_channel,
            "requires": list(self.requires),
        }


@dataclass
class Skill:
    """A loaded skill with its content and resources.
    
    Attributes:
        path: Path to the skill directory
        metadata: Parsed YAML frontmatter
        instructions: Markdown body of SKILL.md
        scripts: Dictionary of script name -> content
        references: Dictionary of reference name -> content
        assets: List of asset file paths
    """
    path: Path
    metadata: SkillMetadata
    instructions: str
    scripts: Dict[str, str] = field(default_factory=dict)
    references: Dict[str, str] = field(default_factory=dict)
    assets: List[Path] = field(default_factory=list)
    # Discovery-time filenames are independent of whether bodies are loaded.
    # Keep this snapshot stable until the skill is explicitly rediscovered.
    script_names: Optional[tuple[str, ...]] = None
    reference_names: Optional[tuple[str, ...]] = None

    def __post_init__(self) -> None:
        for field_name, directory, extensions, loaded in (
            ("script_names", "scripts", SkillLoader.SCRIPT_EXTENSIONS, self.scripts),
            ("reference_names", "references", SkillLoader.REFERENCE_EXTENSIONS, self.references),
        ):
            names = getattr(self, field_name)
            if names is None:
                names = set(loaded)
                resource_dir = self.path / directory
                if resource_dir.is_dir():
                    names.update(
                        path.name for path in resource_dir.iterdir()
                        if path.is_file() and path.suffix in extensions
                    )
            setattr(self, field_name, tuple(sorted(set(names))))
    
    @property
    def name(self) -> str:
        """Skill name from metadata."""
        return self.metadata.name
    
    @property
    def description(self) -> str:
        """Skill description from metadata."""
        return self.metadata.description
    
    def get_script(self, name: str) -> Optional[str]:
        """Get a script's content by name.
        
        Args:
            name: Script filename (with or without extension)
            
        Returns:
            Script content or None if not found
        """
        # Try exact match first
        if name in self.scripts:
            return self.scripts[name]
        
        # Try with common extensions
        for ext in ['.py', '.sh', '.bash']:
            if f"{name}{ext}" in self.scripts:
                return self.scripts[f"{name}{ext}"]
        
        return None
    
    def get_reference(self, name: str) -> Optional[str]:
        """Get a reference document's content by name.
        
        Args:
            name: Reference filename (with or without extension)
            
        Returns:
            Reference content or None if not found
        """
        # Try exact match first
        if name in self.references:
            return self.references[name]
        
        # Try with common extensions
        for ext in [".md", ".json", ".txt", ".yaml", ".yml"]:
            if f"{name}{ext}" in self.references:
                return self.references[f"{name}{ext}"]
        
        return None
    
    def get_asset_path(self, name: str) -> Optional[Path]:
        """Get an asset's full path by name.
        
        Args:
            name: Asset filename
            
        Returns:
            Full path to asset or None if not found
        """
        for asset in self.assets:
            if asset.name == name:
                return asset
        return None
    
    def get_full_context(self, include_references: bool = False) -> str:
        """Get the full skill context for injection into prompt.

        Args:
            include_references: Whether to include all reference bodies.
                Otherwise render a compact index for on-demand reads.

        Returns:
            Formatted skill context string

        Notes:
            The instructions body is rendered with the literal token
            ``{SKILL_DIR}`` substituted with the skill's absolute path on
            disk. This lets skill authors keep their SKILL.md portable
            across machines (Linux dev box vs. Windows dep box) — they
            write ``python {SKILL_DIR}/scripts/foo.py`` in the markdown
            and the LLM sees the real, runnable absolute path at runtime.
            Plain ``$SKILL_DIR`` and ``${SKILL_DIR}`` are also accepted
            for shell-style ergonomics.
        """
        skill_dir = str(self.path)
        rendered_instructions = (
            self.instructions
            .replace("{SKILL_DIR}", skill_dir)
            .replace("${SKILL_DIR}", skill_dir)
            .replace("$SKILL_DIR", skill_dir)
        )

        parts = [
            f"# Skill: {self.name}",
            f"\n**Skill directory (absolute path):** `{self.path}`\n",
            f"\n{rendered_instructions}",
        ]

        if self.references:
            if include_references:
                parts.append("\n## Reference Documents\n")
                for name, content in self.references.items():
                    parts.append(f"### {name}\n{content}\n")
            else:
                parts.append("\n## References (read on demand)\n")
                parts.append(
                    "Reference bodies are not included here. Read the documents "
                    "needed for the current step, including any required by the "
                    "skill instructions; do not read every reference by default. "
                    "Use get_skill_reference(reference_name=\"<filename>\") for "
                    "the currently active skill, or read_file(path=\"<absolute "
                    "path>\") for any listed document.\n"
                )
                for name in sorted(self.references):
                    parts.append(f"- `{name}`: `{self.path / 'references' / name}`")

        if self.scripts:
            parts.append("\n## Available Scripts\n")
            parts.append(
                "The following scripts are available in this skill. "
                "Use the absolute path verbatim — these are pre-resolved "
                "for the current OS:\n"
            )
            for name in self.scripts.keys():
                abs_path = self.path / "scripts" / name
                parts.append(f"- `{abs_path}`")

        if self.assets:
            parts.append("\n## Available Assets\n")
            parts.append("The following assets are available:\n")
            for asset in self.assets:
                parts.append(f"- `{asset}`")

        return "\n".join(parts)
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert skill to dictionary representation."""
        return {
            "name": self.name,
            "description": self.description,
            "path": str(self.path),
            "kind": self.metadata.kind,
            "aliases": list(self.metadata.aliases),
            "parent_skill": self.metadata.parent_skill,
            "has_scripts": bool(self.scripts),
            "has_references": bool(self.references),
            "has_assets": bool(self.assets),
            "scripts": list(self.scripts.keys()),
            "references": list(self.references.keys()),
            "assets": [a.name for a in self.assets],
        }


def parse_skill_md(content: str) -> tuple[SkillMetadata, str]:
    """Parse a SKILL.md file into metadata and instructions.
    
    Args:
        content: Full content of SKILL.md file
        
    Returns:
        Tuple of (SkillMetadata, instructions_body)
        
    Raises:
        ValueError: If frontmatter is missing or invalid
    """
    # Check for frontmatter
    if not content.startswith('---'):
        raise ValueError("SKILL.md must start with YAML frontmatter (---)")
    
    # Extract frontmatter
    match = re.match(r'^---\n(.*?)\n---\n?(.*)', content, re.DOTALL)
    if not match:
        raise ValueError("Invalid frontmatter format in SKILL.md")
    
    frontmatter_text = match.group(1)
    instructions = match.group(2).strip()
    
    # Parse YAML frontmatter
    try:
        frontmatter = yaml.safe_load(frontmatter_text)
        if not isinstance(frontmatter, dict):
            raise ValueError("Frontmatter must be a YAML dictionary")
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML in frontmatter: {e}")
    
    # Validate required fields
    if 'name' not in frontmatter:
        raise ValueError("Frontmatter missing required field: name")
    if 'description' not in frontmatter:
        raise ValueError("Frontmatter missing required field: description")

    extension_metadata = frontmatter.get("metadata") or {}
    if not isinstance(extension_metadata, dict):
        raise ValueError("Frontmatter field 'metadata' must be a dictionary")

    def extension_field(name: str, default: Any = None) -> Any:
        """Read a Copanion extension from either supported location.

        Top-level keys remain supported for existing skills. New skills may
        place extensions under the standard ``metadata`` frontmatter key.
        """
        if name in frontmatter:
            return frontmatter[name]
        return extension_metadata.get(name, default)
    
    raw_steps = frontmatter.get("steps") or []
    if raw_steps and not isinstance(raw_steps, list):
        raise ValueError("Frontmatter field 'steps' must be a list")

    raw_aliases = frontmatter.get("aliases") or []
    if isinstance(raw_aliases, str):
        aliases = [raw_aliases]
    else:
        aliases = [str(a) for a in raw_aliases]

    plan_projection = frontmatter.get("plan_projection")
    if plan_projection is not None:
        plan_projection = str(plan_projection).strip().lower()
        if plan_projection != "canonical":
            raise ValueError(
                "Frontmatter field 'plan_projection' must be 'canonical'"
            )

    handoff_protocol = frontmatter.get("handoff_protocol", False)
    if not isinstance(handoff_protocol, bool):
        raise ValueError("Frontmatter field 'handoff_protocol' must be a boolean")

    raw_ignore_paths = frontmatter.get("workflow_fingerprint_ignore_paths") or []
    if not isinstance(raw_ignore_paths, list):
        raise ValueError(
            "Frontmatter field 'workflow_fingerprint_ignore_paths' must be a list"
        )
    raw_ignore_json = (
        frontmatter.get("workflow_fingerprint_ignore_json_fields") or {}
    )
    if not isinstance(raw_ignore_json, dict) or any(
        not isinstance(fields, list) for fields in raw_ignore_json.values()
    ):
        raise ValueError(
            "Frontmatter field 'workflow_fingerprint_ignore_json_fields' "
            "must map paths to field lists"
        )

    metadata = SkillMetadata(
        name=frontmatter['name'],
        description=frontmatter['description'],
        license=frontmatter.get('license'),
        on_complete=frontmatter.get('on_complete'),
        on_terminal=frontmatter.get('on_terminal'),
        on_step_transition=frontmatter.get('on_step_transition'),
        completion_criteria=extension_field('completion_criteria'),
        handoff_protocol=handoff_protocol,
        max_steps=frontmatter.get('max_steps'),
        max_reflections=frontmatter.get('max_reflections'),
        max_stage_revisits=frontmatter.get('max_stage_revisits'),
        max_backward_jumps_per_stage=frontmatter.get('max_backward_jumps_per_stage'),
        max_backward_jumps=frontmatter.get('max_backward_jumps'),
        plan_projection=plan_projection,
        workflow_fingerprint_ignore_paths=[
            str(path) for path in raw_ignore_paths
        ],
        workflow_fingerprint_ignore_json_fields={
            str(path): [str(field) for field in fields]
            for path, fields in raw_ignore_json.items()
        },
        when_to_use=frontmatter.get('when_to_use'),
        kind=frontmatter.get('kind', 'atomic'),
        steps=[SkillStep.from_raw(step) for step in raw_steps],
        aliases=aliases,
        parent_skill=extension_field('parent_skill'),
        legacy_stage_name=frontmatter.get('legacy_stage_name'),
        critical_stages_script=frontmatter.get('critical_stages_script'),
        workspace_pattern=frontmatter.get('workspace_pattern'),
        completion_evidence=list(extension_field('completion_evidence') or []),
        requires_human_channel=bool(frontmatter.get('requires_human_channel', False)),
        requires=list(frontmatter.get('requires') or []),
    )
    
    return metadata, instructions


class SkillLoader:
    """Loads skills from directories.
    
    Handles parsing SKILL.md files and loading associated resources
    (scripts, references, assets).
    """
    
    # File extensions to load as text for scripts
    SCRIPT_EXTENSIONS = {'.py', '.sh', '.bash', '.js', '.ts'}
    
    # File extensions to load as text for references
    REFERENCE_EXTENSIONS = {'.md', '.txt', '.rst', '.json', '.yaml', '.yml'}
    
    def __init__(self, lazy_load_resources: bool = True):
        """Initialize skill loader.
        
        Args:
            lazy_load_resources: If True, only load resources when requested
        """
        self.lazy_load_resources = lazy_load_resources
    
    def load(self, skill_path: Path) -> Skill:
        """Load a skill from a directory.
        
        Args:
            skill_path: Path to skill directory
            
        Returns:
            Loaded Skill object
            
        Raises:
            FileNotFoundError: If SKILL.md not found
            ValueError: If SKILL.md is invalid
        """
        skill_path = Path(skill_path).resolve()
        
        if not skill_path.exists():
            raise FileNotFoundError(f"Skill directory not found: {skill_path}")
        
        if not skill_path.is_dir():
            raise ValueError(f"Skill path must be a directory: {skill_path}")
        
        # Load SKILL.md
        skill_md_path = skill_path / "SKILL.md"
        if not skill_md_path.exists():
            raise FileNotFoundError(f"SKILL.md not found in {skill_path}")
        
        content = skill_md_path.read_text(encoding='utf-8')
        metadata, instructions = parse_skill_md(content)
        
        # Validate skill name matches directory name
        if metadata.name != skill_path.name:
            logger.warning(
                f"Skill name '{metadata.name}' doesn't match directory name '{skill_path.name}'"
            )
        
        # Load resources
        scripts = {}
        references = {}
        assets = []
        
        if not self.lazy_load_resources:
            scripts = self._load_scripts(skill_path)
            references = self._load_references(skill_path)
        
        assets = self._list_assets(skill_path)
        
        skill = Skill(
            path=skill_path,
            metadata=metadata,
            instructions=instructions,
            scripts=scripts,
            references=references,
            assets=assets,
        )
        
        logger.debug(f"Loaded skill: {skill.name} from {skill_path}")
        return skill
    
    def load_skill_resources(self, skill: Skill) -> None:
        """Load all resources for a skill (if lazy loading was enabled).
        
        Args:
            skill: Skill to load resources for
        """
        if not skill.scripts:
            skill.scripts = self._load_scripts(skill.path)
        if not skill.references:
            skill.references = self._load_references(skill.path)
    
    def _load_scripts(self, skill_path: Path) -> Dict[str, str]:
        """Load all scripts from skill's scripts/ directory."""
        scripts_dir = skill_path / "scripts"
        scripts = {}
        
        if scripts_dir.exists() and scripts_dir.is_dir():
            for file_path in scripts_dir.iterdir():
                if file_path.is_file() and file_path.suffix in self.SCRIPT_EXTENSIONS:
                    try:
                        scripts[file_path.name] = file_path.read_text(encoding='utf-8')
                    except Exception as e:
                        logger.warning(f"Failed to read script {file_path}: {e}")
        
        return scripts
    
    def _load_references(self, skill_path: Path) -> Dict[str, str]:
        """Load all references from skill's references/ directory."""
        refs_dir = skill_path / "references"
        references = {}
        
        if refs_dir.exists() and refs_dir.is_dir():
            for file_path in refs_dir.iterdir():
                if file_path.is_file() and file_path.suffix in self.REFERENCE_EXTENSIONS:
                    try:
                        references[file_path.name] = file_path.read_text(encoding='utf-8')
                    except Exception as e:
                        logger.warning(f"Failed to read reference {file_path}: {e}")
        
        return references
    
    def _list_assets(self, skill_path: Path) -> List[Path]:
        """List all assets in skill's assets/ directory."""
        assets_dir = skill_path / "assets"
        assets = []
        
        if assets_dir.exists() and assets_dir.is_dir():
            for file_path in assets_dir.rglob("*"):
                if file_path.is_file():
                    assets.append(file_path)
        
        return assets
    
    def validate(self, skill_path: Path) -> tuple[bool, str]:
        """Validate a skill directory.
        
        Args:
            skill_path: Path to skill directory
            
        Returns:
            Tuple of (is_valid, message)
        """
        skill_path = Path(skill_path)
        
        # Check directory exists
        if not skill_path.exists():
            return False, f"Directory not found: {skill_path}"
        
        if not skill_path.is_dir():
            return False, f"Path is not a directory: {skill_path}"
        
        # Check SKILL.md exists
        skill_md = skill_path / "SKILL.md"
        if not skill_md.exists():
            return False, "SKILL.md not found"
        
        # Validate SKILL.md content
        try:
            content = skill_md.read_text(encoding='utf-8')
            metadata, _ = parse_skill_md(content)
        except ValueError as e:
            return False, str(e)
        except Exception as e:
            return False, f"Error reading SKILL.md: {e}"
        
        # Validate name format (lowercase, hyphens)
        if not re.match(r'^[a-z0-9][a-z0-9-]*[a-z0-9]$|^[a-z0-9]$', metadata.name):
            return False, f"Invalid skill name format: {metadata.name}. Use lowercase letters, numbers, and hyphens."
        
        # Check description is meaningful
        if len(metadata.description) < 20:
            return False, "Description too short. Provide a complete description of what the skill does."
        
        return True, "Skill is valid"
