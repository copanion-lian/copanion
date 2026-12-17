# Skills System

Skills are file-based instruction packages that extend the agent's capabilities for specialized tasks. This implementation follows the [Anthropic Skills specification](https://github.com/anthropics/skills) with Copanion extensions for multi-stage workflows, workspace management, and hybrid completion validation.

## Overview

A skill is a folder containing a `SKILL.md` file with structured metadata and instructions:

```text
skills/
├── auto-research/                  # Orchestrator and shared contracts
├── research-topic-init/            # First of 12 research stages
├── research-method-optimization/
│   ├── SKILL.md
│   └── scripts/ml-trainer-light/   # Embedded research tools and workflow
├── research-paper-export/          # Final research stage
├── iai-l1-core-module/             # Interaction routing
└── iai-*/                          # Scope, literature and progress helpers
```

## Quick Start

### Using Skills

```python
from pathlib import Path
from copanion.skills import SkillRegistry

# Create registry
registry = SkillRegistry(skill_dirs=[Path("./skills")])

# List available skills
for name in registry.list_skills():
    skill = registry.get(name)
    print(f"{skill.name}: {skill.description}")

# Get a skill
skill = registry.get("auto-research")

# Get full context for injection into prompt
context = skill.get_full_context(include_references=True)
```

### Creating a Skill

1. Create a folder: `skills/my-skill/`
2. Create `SKILL.md` with metadata and instructions:

```markdown
---
name: my-skill
description: Solves problem X for use case Y. Activate when the user asks to do Z.
kind: atomic
---

# My Skill

## Overview
Explain what this skill does.

## Workflow

1. First step
2. Second step
3. Third step

## Guidelines
- Guideline 1
- Guideline 2

## References

For advanced usage, see [references/advanced.md](references/advanced.md).
```

3. Optionally add sub-directories:
   - `scripts/` — Python or shell scripts
   - `references/` — Reference documentation
   - `assets/` — Output templates or resources

That's it! The skill will be auto-discovered by `SkillRegistry`.

## SKILL.md Frontmatter Reference

Every skill must have a `SKILL.md` file with YAML frontmatter:

```yaml
---
# Required fields
name: my-skill                    # lowercase, hyphens, unique identifier
description: >                    # What this skill does and when to use it
  Complete description that helps the matching engine
  and explains activation triggers.

# Optional: skill properties
kind: atomic                       # "atomic" or "orchestrator"
license: Apache-2.0               # License identifier

# Optional: execution control
max_steps: 50                      # Override agent's max_steps when active
max_reflections: 5                 # Override agent's max_reflections
max_stage_revisits: 6              # Optional orchestrator reactivation budget
max_backward_jumps_per_stage: 4    # Optional per-target rollback budget
max_backward_jumps: 12             # Optional aggregate rollback budget

# Optional: sub-skill steps (orchestrator only)
steps:
  - skill: sub-skill-1
    id: step-1
    description: "First sub-step"
    required: true
  - skill: sub-skill-2
    id: step-2

# Optional: skill variants and discovery
aliases:                           # Alternative names for matching
  - research-paper-writing
  - paper-authoring
parent_skill: auto-research        # Parent if this is a stage sub-skill

# Optional: completion validation
on_complete: validate_completion.py              # Objective validation script
completion_criteria: completion_criteria.md      # Semantic rubric for LLM judge
critical_stages_script: critical_stages.py       # Determine which stages are critical
completion_evidence:               # Files that prove this stage was visited
  - goal.md
  - paper/draft.md
  - deliverables/paper.pdf

# Optional: workspace and prerequisites
workspace_pattern: "research/*/workspace"        # Glob for workspace discovery
requires:                          # Skills that must load first
  - iai-l1-core-module

# Optional: special behaviors
requires_human_channel: false      # Only meaningful in interactive contexts
legacy_stage_name: "Stage 5"       # For migration from numbered-stage schemes
when_to_use: >                     # Detailed trigger description (alternative to description)
  Use this skill when the user explicitly asks for X or when
  you detect pattern Y in their request.
---
```

### Field Descriptions

| Field | Type | Purpose |
|-------|------|---------|
| `name` | string | Unique identifier; lowercase and hyphens. Use descriptive stage names and link each stage to its orchestrator through `parent_skill` (e.g., `research-topic-init` with `parent_skill: auto-research`). |
| `description` | string | Primary skill-matching trigger. Comprehensive explanation of what the skill does and **when** to activate it. |
| `kind` | string | `atomic` (single cohesive capability) or `orchestrator` (owns a multi-step workflow and final completion via `steps`). |
| `max_steps` | int | If set, overrides the agent's global `max_steps` while this skill is active. |
| `max_reflections` | int | If set, overrides the agent's global `max_reflections` while this skill is active. |
| `max_stage_revisits` | int | Orchestrator-only anti-oscillation budget for reactivating an already visited workflow stage. Defaults to 2. |
| `max_backward_jumps_per_stage` | int | Orchestrator-only rollback budget for repeatedly returning to the same target stage. Defaults to 2. |
| `max_backward_jumps` | int | Orchestrator-only aggregate rollback budget across the workflow. Defaults to 5. |
| `on_complete` | string | Filename of a Python script that validates objective completion predicates on deactivation. Script exits with 0 on success, 1 on failure. Output "HARD BLOCK: reason" to emit mandatory signal. |
| `completion_criteria` | string | Filename of markdown rubric for the LLM completion judge. Covers semantic checks (coherence, grounding, claim validity) that the kernel script can't express. |
| `completion_evidence` | list | Workspace-relative paths (glob patterns supported) that prove this stage completed. If any path exists, stage is marked visited. |
| `critical_stages_script` | string | Python script that returns a list of stage numbers that **must** complete before the master skill can deactivate. Used for defense-in-depth when `completion_evidence` alone is insufficient. |
| `requires` | list | Names of other skills that **must** be loaded before this one. Framework auto-loads them in order, with memoization. |
| `workspace_pattern` | string | Glob pattern relative to `FILE_BASE_PATH` for discovering this skill's workspaces. Example: `research/*/workspace`. |
| `requires_human_channel` | bool | If true, this stage only matters in interactive mode. Automated jobs treat it as optional. |
| `parent_skill` | string | Set automatically on stage sub-skills. Identifies the master skill. |
| `aliases` | list | Alternative names for matching. Useful for synonyms (e.g. ["paper-writing", "manuscript-authoring"]). |
| `legacy_stage_name` | string | Migration aid: old stage identifier (e.g., "Stage 5 (Literature)") for user clarity during transition. |

### Runtime Skill Roles

Copanion derives runtime roles from existing metadata; no separate helper flag
is required:

| Role | Metadata | Runtime behavior |
|------|----------|------------------|
| Root workflow | `kind: orchestrator` | Owns the workflow state, plan, workspace, and final task validation. Only one root orchestrator is live at a time. |
| Workflow stage | `parent_skill: <orchestrator>` or a skill inserted into the active `steps` list | Updates that workflow's stage state and completion gates. Only one stage is active at a time. |
| Temporary helper | Standalone `kind: atomic`, activated while an orchestrator is live | Temporarily overlays the current stage. It does not replace the root workflow, reset its plan, change its workspace, or own final task completion. |
| Prerequisite context | Listed under `requires:` | Loaded as supporting instructions only. It is not activated and does not participate in the helper stack. |

Temporary helpers may be nested. `deactivate_skill()` restores them in LIFO
order, then restores the suspended workflow stage. Activating another
orchestrator is a normal master-skill transition and replaces the current root;
activating an atomic helper never does. Pop all active helpers before switching
orchestrators.

The root orchestrator remains the final completion owner even while its active
stage is temporarily deactivated. An unfinished critical stage or blocking
validator signal disables clean fast-path completion and is presented to the
semantic completion judge as high-priority evidence. The judge remains the
final decision-maker and may override a false positive with explicit reasoning.

### Workflow And Plan Authority

The orchestrator workflow is authoritative for stage status. `plan_task` is a
human-readable execution view and mirrors matching workflow stages; it cannot
independently mark a canonical stage done or skipped. Use
`update_workflow_steps` to adapt scope, and use `mark_stages_completed` with
evidence when resuming work completed by a prior process.

Publication appendices follow the same separation of concerns: an appendix
policy determines whether one is optional, required, or forbidden, while its
section titles and scientific contents remain free-form. Extended methods,
theory, proofs, experiments, and diagnostics may remain in the scientific
paper's appendix. Claim grounding, operational commands, environment details,
workspace-relative artifact references, and file-level provenance belong in
the separate `reproducibility/` report; claim-evidence ledgers and relocation
manifests do not define the appendix outline.

## Skill Structure

### SKILL.md Body (Markdown Instructions)

The body is the prose that gets injected into the agent's context when the skill is active. Best practices:

```markdown
# Skill Name

## Overview
1–3 sentences on what this skill enables.

## Prerequisites

Load these before continuing:
1. `prerequisite-skill-1` — why it's needed
2. `prerequisite-skill-2` — why it's needed

(Only needed if skill has a parent or chains multiple sub-skills. If the
YAML `requires:` field is set, the framework auto-loads; this section
documents for the LLM.)

## Core Workflow

### Phase 1: Setup
- Step 1.1
- Step 1.2

### Phase 2: Execution
- Step 2.1
- Step 2.2

## Variations

### Option A: Fast Track
Abbreviated workflow for simple cases.

### Option B: Full Deep Dive
Extended workflow for complex scenarios.

## Hard Rules & Constraints

### R1. Always do X
Why this matters.

### R2. Never do Y
Consequences of violation.

## References

- [Script: process.py](scripts/process.py)
- [Guide: advanced.md](references/advanced.md)
```

### scripts/ (Optional)

Executable Python or Bash scripts:

```
scripts/
├── validate_completion.py    # Objective completion gate (required for many skills)
├── setup.py
└── utils.sh
```

The `validate_completion.py` script is invoked by the framework on skill deactivation:

```python
#!/usr/bin/env python3
"""Validation script for skill completion.

The framework invokes this on deactivation:
    python scripts/validate_completion.py \
        --workspace /path/to/workspace \
        --stage 1 \
        --skill my-skill

Must exit with:
  - 0 on success (skill completed)
  - 1 on failure
  - Outputs "HARD BLOCK: reason" for mandatory validation failures
"""
import sys
import json
from pathlib import Path

workspace = Path(sys.argv[1])  # or parse --workspace

# Check required files exist
required = ["goal.md", "results.json", "paper.pdf"]
missing = [f for f in required if not (workspace / f).exists()]
if missing:
    print(f"HARD BLOCK: Missing required files: {', '.join(missing)}", file=sys.stderr)
    sys.exit(1)

# Check file quality
results = json.loads((workspace / "results.json").read_text())
if results.get("score", 0) < 0.5:
    print(f"HARD BLOCK: Score too low: {results['score']}", file=sys.stderr)
    sys.exit(1)

# All checks passed
print("Validation passed")
sys.exit(0)
```

### references/ (Optional)

Reference documentation:

```
references/
├── api_reference.md      # API / tool specifications
├── examples.md           # Usage examples
├── troubleshooting.md    # Common issues and fixes
└── advanced.md           # Complex scenarios
```

### assets/ (Optional)

Output resources (not loaded into context):

```
assets/
├── template.docx         # Word template
├── latex_header.tex      # LaTeX preamble
└── logo.png              # Brand image
```

### Sub-Skills (Orchestrator Skills Only)

Stages are separate folders with descriptive names and explicit parent metadata.
Their directory names need not repeat the orchestrator name:

```yaml
---
name: research-topic-init
parent_skill: auto-research
auto_activate: false
---
```

The orchestrator's `steps` list declares the supported stage sequence. For this
branch, [auto-research](../../skills/auto-research/SKILL.md) lists all 12 stages;
the task's `workflow_plan.json` selects the stages it actually needs. IAI helpers
are standalone atomic skills, not additional workflow stages.

### Stage Transitions

Only one workflow stage is active at a time. To advance:

1. Complete current stage's work
2. `deactivate_skill()` — triggers validation
3. `activate_skill("parent-skill-name-next-stage")` — load next sub-skill
4. Framework validates completion via `on_complete` + `completion_criteria`
5. Run next stage's workflow

The master skill remains active throughout. The agent can activate sub-skills in any order but typically follows the `steps:` list defined in the parent.

A standalone atomic skill can be activated temporarily while a stage is active.
This suspends the stage without completing it. Deactivating the helper restores
the exact suspended stage and leaves the workflow plan, workspace, and stage
statuses unchanged. Final task validation still targets the root orchestrator,
even if a helper is currently active.

For publication workflows, export is transactional: a rebuild compiles in an
isolated directory and promotes `paper.pdf` only after a clean compiler exit and
freshness checks. Failed rebuilds invalidate stale published PDF copies. The
presentation-review stage prepares digest-bound page images with PyMuPDF before
visual inspection; browser PDF navigation and external `pdftoppm` availability
are not required.

## Completion Validation: Hybrid Approach

Skills that produce deliverables use a **two-layer hybrid** validation:

| Layer | Mechanism | Examples | Outcome |
|-------|-----------|----------|---------|
| **Kernel script** (`on_complete`) | `scripts/validate_completion.py` — objective predicates evaluated by exit code | File existence, JSON schema validity, LaTeX compilation success, line counts | `HARD BLOCK` on failure; stage transition remains fail-closed |
| **Criteria document** (`completion_criteria`) | Markdown rubric injected into the LLM reflection judge's prompt after hard gates pass | Claim grounding, citation coherence, source diversity, prose quality, coherence | Judge's subjective assessment of semantically complete artifacts |

### Example: Research Paper Skill

**Kernel script** checks:
```python
# 01. Workspace exists
# 02. goal.md exists (Stage 1 proof)
# 03. paper/draft.md exists (Stage 11 proof)
# 04. deliverables/paper.pdf is not empty
# 05. references.bib contains ≥10 valid BibTeX entries
# 06. LaTeX compilation succeeded (run pdflatex, capture exit code)
```

**Criteria document** checks (via LLM judge):
```markdown
## Paper Completeness
- Does every **Method** section claim have a `[source: file#line]` tag?
- Do all inline citations resolve to bibtex entries in `references.bib`?
- Are cited papers real? (Judge calls `read_file_for_judge` to verify)
- Does the **Results** section cite metrics that appear in `experiment/results.md`?
- Are there ≥3 distinct source domains (papers, textbooks, industry reports)?
```

### Decision Tree: Where Does My Check Belong?

```
Is the check a pure boolean predicate?
(os.path.isfile, json schema, regex match, line count, exit code)
    │
    ├─ YES → scripts/validate_completion.py
    │        Exit 1 with "HARD BLOCK: reason" on failure.
    │
    └─ NO (prose reading, coherence, cross-reference checking,
           calibration, taste-based judgments, etc.)
             → completion_criteria.md as prose for the LLM judge.
```

Examples for **kernel script**:
- `workspace/goal.md` exists and is non-empty
- `references.bib` is valid BibTeX (parse and check)
- `experiment/results.json` contains keys `["accuracy", "f1", "loss"]`
- PDF file is > 100 KB (rule out empty stubs)
- LaTeX compilation exited 0 (no errors)

Examples for **criteria document**:
- "Every factual claim in Results must be cited to experiment/results.md."
- "Method section must be logically coherent and match the Implementation."
- "Citations must be from peer-reviewed venues (not Wikipedia, blogs)."
- "Cite ≥3 datasets and compare on ≥2 of them."

### Authoring `completion_criteria.md`

```markdown
# Completion Criteria for [Skill Name]

This document describes the semantic quality rubric for the LLM completion
judge. You have access to `read_file_for_judge(path)` — use it to verify
any claim that depends on file content.

## Workspace Layout

The expected directory structure is:

```
workspace/
├── goal.md
├── method/
│   └── design.md
├── experiment/
│   ├── code.py
│   └── results.json
├── paper/
│   ├── draft.md
│   └── references.bib
└── deliverables/
    └── paper.pdf
```

## Per-Stage Rubric

### Stage 1: Topic Initialization ✓ Complete if:
- `goal.md` exists and contains a SMART research goal
- `hardware.md` documents available compute resources

### Stage 11: Paper Drafting ✓ Complete if:
- `paper/draft.md` exists and is ≥ word count target
- Every factual claim has a `[source: file#line]` tag
- All `[citation]...[/citation]` tags reference actual BibTeX entries

### Stage 12: Quality Review ✓ Complete if:
- `paper/quality_report.md` documents measured word counts
- All HARD BLOCKs from the kernel script passed
- Reflection count ≥ 1 (paper was refined, not just submitted as-is)

## Quick-Reject Patterns

❌ **Always incomplete if:**
- `deliverables/paper.pdf` does not exist
- `references.bib` is empty or contains only `[Anonymous]` entries
- Claims in **Results** do NOT correspond to metrics in `experiment/results.json`
- Prose contains obvious hallucinations (e.g., citing papers that don't exist)

## Hard-Gate Guidance

Do not override a stage `HARD BLOCK:` semantically. If a validator is wrong for
an accepted alternative artifact, fix the validator or its declared contract so
the deterministic gate passes for that artifact class.
```

## Best Practices

### Writing Compelling Descriptions

Description is the primary skill-matching signal:

```yaml
# ❌ Bad — too vague
description: ML training

# ✅ Good — specific, trigger-aware
description: Automated end-to-end machine learning model training.
  Given a dataset folder and task description, explores data,
  preprocesses it, implements models (target + baselines), trains with
  GPU support, evaluates on held-out test sets, and produces a detailed
  comparison report. Supports classification, regression, ranking, NLP,
  and recommendation tasks. Activate when the user asks to train, build,
  benchmark, or reproduce ML models from data.
```

### Workspace Convention

Skills with multi-step execution, intermediate artifacts, or human-AI interaction should use the workspace pattern:

```
{FILE_BASE_PATH}/{skill-area}/{topic-slug}/workspace/
  ├── intermediate artifacts (todo.md, plan.md, etc.)
  └── deliverables/
      ├── report.md
      ├── paper.pdf
      └── results.json
```

Add to YAML frontmatter:

```yaml
---
workspace_pattern: "my-area/*/workspace"
---
```

The framework uses this to discover, resume, and continue workspaces across sessions.

See [development conventions](../design/conventions.md) for the full workspace protocol.

### Prerequisite Skills

When a skill depends on another, declare it:

```yaml
---
requires:
  - iai-l1-core-module  # Shared interaction contracts
  - data-validation   # Data quality checks
---
```

The framework auto-loads prerequisites in order (memoized to prevent duplicates).
Prerequisites are context-only: unlike a dynamically activated atomic helper,
they do not suspend the current skill and do not need to be deactivated. Also
document them in the SKILL.md body:

```markdown
## Prerequisites — Load These Before Continuing

1. `iai-l1-core-module` — shared research interaction contracts

If you have **already loaded** each prerequisite in the current session, skip
re-reading. The framework tracks loaded skills via `is_skill_loaded(name)`.
```

### Organizing Instructions

```markdown
# [Skill Name]

## Overview
1–2 sentences on what this skill enables.

## Core Workflow

### Phase 1: Intake
- Understand user request
- Validate preconditions

### Phase 2: Execution
- Implement solution
- Validate results

## Advanced Variations

For complex scenarios, see [references/advanced.md](references/advanced.md).

## Hard Rules

Numbered list of non-negotiable constraints.

## Troubleshooting

Common issues and how to fix them.
```

## Skill Registry API

### SkillRegistry

```python
from copanion.skills import SkillRegistry, SkillLoader
from pathlib import Path

# Create registry
registry = SkillRegistry(skill_dirs=[
    Path("./skills"),
    Path("./custom-skills")
])

# List all skills
all_skills = registry.list_skills()
for name in all_skills:
    skill = registry.get(name)
    print(f"{skill.name}: {skill.description}")

# Get a skill by name
skill = registry.get("auto-research")

# Find matching skills by description
matches = registry.find_matching_skills(
    "train models on my dataset",
    min_score=0.3,
    max_results=5
)
for skill, score in matches:
    print(f"{skill.name} (match: {score:.2f})")

# Validate a skill folder
is_valid, message = registry.validate_skill(Path("./skills/my-skill"))
```

### Skill Object

```python
skill = registry.get("auto-research")

# Metadata
skill.name                          # "auto-research"
skill.description                   # Full description
skill.path                          # Path to skill folder
skill.metadata.kind                 # "atomic" or "orchestrator"
skill.metadata.on_complete          # "validate_completion.py"
skill.metadata.requires             # [] for auto-research
skill.metadata.completion_evidence  # ["goal.md", "paper.pdf"]

# Content
skill.instructions                  # Markdown body of SKILL.md
skill.scripts                       # Dict of {filename: content}
skill.references                    # Dict of {filename: content}
skill.assets                        # List of asset Paths

# Rendering
context = skill.get_full_context(include_references=True)
# Returns formatted context for injection into LLM prompt
# Substitutes {SKILL_DIR} with absolute path for portability

# Access resources
validation_script = skill.get_script("validate_completion.py")
guide = skill.get_reference("advanced.md")
template_path = skill.get_asset_path("template.tex")
```

## Bundled Skills on the Research Branch

This branch ships 23 top-level skills: the Auto Research orchestrator, its 12
stages, and 10 IAI helpers. The framework still accepts custom skill directories.

| Group | Included skills |
| --- | --- |
| Orchestrator | `auto-research` |
| M1 | `research-topic-init`, `research-problem-formulation`, `research-solution-survey`, `research-readiness-check` |
| M2 | `research-evaluation-setup`, `research-method-optimization`, `research-analysis-experiment`, `research-experimental-review` |
| M3 | `research-paper-plan`, `research-paper-draft`, `research-paper-review`, `research-paper-export` |
| IAI routing and planning | `iai-l1-core-module`, `iai-l2-research-topic-scope`, `iai-l2-research-literature-evidence`, `iai-l2-research-progress` |
| IAI realization | `iai-l3-scope-contract-form`, `iai-l3-evidence-shortlist-review`, `iai-l3-presentation-design`, `iai-l3-research-steering-execution` |
| IAI rendering | `iai-l4-auto-research-steering-renderer`, `iai-l4-research-progress-renderer` |

[ml-trainer-light](../../skills/research-method-optimization/scripts/ml-trainer-light/SKILL.md)
remains embedded under method optimization. Its evidence binding, Memory,
Pareto/UCT, independent Search-stop review, workflow documents and scripts are
preserved. The top-level registry does not discover it as a separate skill.

The [live research viewer](live-research-viewer.md) observes existing experiment
records independently of skill discovery. Search, browser, file, shell and
other general tools remain available through the runtime.

## Troubleshooting

### Skill Not Discovered

```python
registry = SkillRegistry(skill_dirs=[Path("./skills")])

# Check explicitly
is_valid, msg = registry.validate_skill(Path("./skills/my-skill"))
if not is_valid:
    print(f"Validation failed: {msg}")
```

Common issues:
- `SKILL.md` not present in skill folder
- YAML frontmatter syntax error (missing `---`, invalid indentation)
- Missing required `name` or `description` fields

### Skill Matching Not Working

Improve the `description` field:

```yaml
# ❌ Too generic
description: Helper for tasks

# ✅ Specific
description: Train recommendation models on user-item interaction
  data. Supports SASRec, BERT4Rec, ItemPop, LightGCN, and other
  sequential recommenders. Activate when the user asks to train,
  evaluate, or benchmark recommendation models on a dataset.
```

### Validation Script Not Running

Ensure `on_complete` is set in frontmatter and script exists:

```yaml
on_complete: validate_completion.py
```

Script must be executable and return exit code 0/1:

```python
#!/usr/bin/env python3
import sys

# ... validation logic ...

if success:
    print("Validation passed")
    sys.exit(0)
else:
    print("HARD BLOCK: Validation failed", file=sys.stderr)
    sys.exit(1)
```

### Sub-Skill Not Activating

Ensure sub-skill names and metadata follow the convention:

```
❌ skills/my-skill-topic-init/SKILL.md
   (missing parent_skill field)

❌ name: different-stage          (doesn't match the parent's steps entry)

✅ skills/research-topic-init/SKILL.md
   name: research-topic-init
   parent_skill: auto-research
   auto_activate: false
```

Also verify the parent skill lists this sub-skill in its `steps:` field.

---

*Last updated: 2026-11-25*
