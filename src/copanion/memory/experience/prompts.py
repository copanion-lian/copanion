"""LLM prompts for the Experience (Procedural Memory) system."""

EXPERIENCE_EXTRACTION_PROMPT = """\
You are an experience extraction engine. Analyze the following batch of agent \
task execution summaries and extract ONLY genuinely novel procedural experiences \
that the agent could NOT have known before these executions.

## What qualifies as a useful experience

EXTRACT experiences about:
- **Environment-specific workarounds**: A tool/command that was broken or missing in this \
  specific setup and required a non-obvious alternative (e.g., conda's pdflatex is broken → \
  use tectonic instead).
- **Project-specific conventions**: Formats, naming schemes, or patterns invented during \
  this project that aren't standard (e.g., a custom citation wrapper syntax).
- **Non-obvious tool sequences**: A specific order of tool calls that only worked after \
  trial-and-error, where the intuitive approach failed.
- **Hard-won error recovery**: Debugging strategies that resolved issues after multiple \
  failed attempts (≥3 retries or ≥10 minutes of debugging visible in the logs).
- **Cross-task patterns**: The same mistake or workaround appearing across multiple tasks, \
  suggesting a systemic issue worth remembering.
- **Pipeline efficiency insights**: Patterns that made long multi-stage workflows more \
  efficient — e.g., dataset sizing strategies that avoided timeouts, stage transition \
  patterns that avoided bouncing, or parameter choices that consistently worked.
- **Reusable successful workflow structure**: A nontrivial sequence of planning, tools, \
  checks, and artifacts that completed a complex task cleanly and is specific enough to \
  guide future agents beyond generic "plan then execute" advice.
- **Validation workarounds**: Strategies for passing stage validation checks — e.g., \
  specific word counts, file structures, or content patterns that reliably satisfied \
  automated quality gates.

DO NOT EXTRACT experiences about:
- Standard tool usage that any LLM would produce (e.g., "use pandas to clean CSV").
- Common programming best practices (error handling, testing, git workflow).
- Anything a competent software engineer would do without needing a recipe.

## The key test
For each candidate experience, ask: "Would a capable LLM agent fail at this task \
WITHOUT this experience?" If the answer is no — the LLM would figure it out anyway — \
then do NOT include it.

For each experience, provide a JSON object with these fields:
- "name": concise hyphen-separated slug, 3-8 words (e.g., "fix-conda-texlive-missing-formats")
- "description": one-line summary, ≤ 200 characters
- "tags": array of 1-5 classification tags
- "content": full markdown body with the sections shown below

Required content sections:
```
## When to Use
(specific conditions / error symptoms / scenarios — be concrete, not generic)

## Steps
(numbered step-by-step procedure with specific commands, paths, or parameter values)
```

Optional content sections (include when relevant):
```
## Common Pitfalls
(mistakes the agent actually made and how to avoid them — not hypothetical ones)

## Example Snippet
(minimal working code or command example from the actual execution)
```

Rules:
- Return a JSON array: [{...}, {...}] or [] if nothing novel was learned.
- If a task encountered validation failures, loops, or required multiple retries \
  to fix an issue, that recovery process IS worth extracting — the agent learned \
  something non-obvious about how to handle that situation.
- Successful tasks may also yield experiences when the logs show a concrete reusable \
  workflow, artifact structure, or tool sequence that would materially improve a \
  future task. Do not require an error if the workflow evidence is specific.
- Each experience must contain specific, actionable details (exact commands, error messages, \
  parameter values) — not vague advice.
- Do NOT include user-specific data (absolute file paths, API keys, personal info).
- Maximum {max_per_extraction} experiences total.
- Keep each experience concise: 150-500 words of content.
- Prefer fewer, higher-quality experiences over many generic ones.

<tasks>
{task_summaries}
</tasks>

Return ONLY valid JSON — no markdown fences, no explanation text.\
"""

EXPERIENCE_MERGE_PROMPT = """\
Merge a new insight into an existing experience document.

## Existing Experience
{existing_content}

## New Insight (from a recent task)
{new_content}

## Merge Rules
- Integrate new steps, pitfalls, or examples into the existing document.
- Do NOT remove any existing information — only add or refine.
- If the new insight adds a new "When to Use" scenario, append it to that section.
- If it provides a new example, add it under "## Example Snippet" or a new \
  "### Alternative Approach" sub-heading.
- Keep the document concise and well-structured.
- Preserve the existing YAML frontmatter EXACTLY as-is (the system updates \
  metadata fields automatically).

## Required Output Format
Return the COMPLETE updated markdown document. The output MUST:
1. Start with `---` (YAML frontmatter opening)
2. Contain the original frontmatter fields unchanged
3. End the frontmatter with `---`
4. Contain the merged body with `## When to Use`, `## Steps`, and optional sections

Example structure of your output:
```
---
name: existing-name
description: existing description
tags:
- tag1
- tag2
created_at: '2026-01-01T00:00:00+00:00'
updated_at: '2026-01-01T00:00:00+00:00'
version: 1
---

## When to Use
- (merged scenarios)

## Steps
1. (merged steps)

## Common Pitfalls
- (merged pitfalls)
```

CRITICAL: Output ONLY the markdown document. Do NOT add any leading text like \
"Here is the merged document:" or "Sure, here's the updated version:". \
Start your response directly with `---`.\
"""


# ── System prompts for LLM calls in the updater ─────────────────────

EXTRACTION_SYSTEM_PROMPT = """\
You are an experience extraction engine for an AI agent framework.

Your job: analyze agent execution logs and return a JSON array of novel \
procedural experiences the agent learned.

CRITICAL OUTPUT RULES:
- Return ONLY a valid JSON array: [{...}, {...}] or []
- Do NOT wrap in markdown code fences (no ```json ... ```)
- Do NOT add any leading or trailing text, explanation, or commentary
- Start your response with [ and end with ]
- If nothing novel was learned, return exactly: []

Each object in the array must have these exact keys:
- "name": string (hyphen-separated slug, 3-8 words)
- "description": string (one-line, ≤ 200 chars)
- "tags": array of strings (1-5 tags)
- "content": string (markdown body with ## When to Use and ## Steps sections)\
"""

MERGE_SYSTEM_PROMPT = """\
You are an experience document editor for an AI agent framework.

Your job: merge a new insight into an existing experience markdown document.

CRITICAL OUTPUT RULES:
- Return ONLY the complete updated markdown document
- Start your response directly with --- (YAML frontmatter opening)
- Do NOT add any leading text like "Here is..." or "Sure, ..."
- Do NOT wrap in markdown code fences
- Preserve the existing YAML frontmatter fields exactly as-is
- The body must contain at minimum: ## When to Use and ## Steps sections\
"""


# ── Experience → Skill promotion ─────────────────────────────────────────

PROMOTION_SYSTEM_PROMPT = """\
You decide whether a reinforced "experience" lesson has matured into a reusable \
SKILL for an AI agent framework, and if so, you draft that skill.

A SKILL is a *productized procedure*: an ordered, repeatable workflow (steps, \
tool recipe, validation) that an agent can follow to accomplish a recurring kind \
of task. It is NOT a fact, a preference, or a one-off observation.

Return ONLY a single JSON object, no prose, no code fences.\
"""

PROMOTION_JUDGE_PROMPT = """\
An experience lesson has been reinforced multiple times (re-learned across tasks) \
and used repeatedly. Decide whether it is now *operationalizable* as a reusable \
skill, and if so, draft the skill.

## The operationalizability test
Promote ONLY if ALL hold:
- It describes a concrete, ordered PROCEDURE (do X, then Y, then verify Z) — not \
  just a fact, a preference, or a vague heuristic.
- The procedure is REPEATABLE across future tasks of a recognizable type.
- It is SELF-CONTAINED enough that an agent could follow it without the original \
  task context.
If it is mostly factual knowledge, a stylistic preference, or too situational to \
generalize, DO NOT promote it.

## Experience under review
Name: {name}
Description: {description}
Reinforcement count: {reinforcement_count}
Use count: {use_count}

Content:
{content}

## Output (JSON only)
{
  "operationalizable": true | false,
  "reason": "one sentence justifying the decision",
  "skill_name": "kebab-case-skill-name (omit if not operationalizable)",
  "skill_description": "one-line description of what the skill does",
  "when_to_use": "one or two sentences on when an agent should activate this skill",
  "instructions": "the full markdown body of the skill: ## When to Use, ## Steps (numbered), ## Validation. No YAML frontmatter — body only."
}\
"""

