"""Tests for auto-research skill files — validates parsing, structure, and content."""

import re
from pathlib import Path

import pytest

from copanion.skills.loader import SkillLoader, parse_skill_md

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

SKILLS_ROOT = Path(__file__).resolve().parent.parent / "skills"
SKILLS_DIR = SKILLS_ROOT / "auto-research"

STAGE_FILES = [
    "01-topic-init.md",
    "02-problem-decompose.md",
    "03-literature-search.md",
    "04-literature-screen.md",
    "05-novelty-check.md",
    "06-method-design.md",
    "07-experiment-design.md",
    "08-code-generation.md",
    "09-experiment-run.md",
    "10-result-analysis.md",
    "11-paper-draft.md",
    "12-review-verification.md",
    "13-latex-export.md",
    "14-presentation-review.md",
]

RESEARCH_SKILL_DIRS = [
    "research-topic-init",
    "research-problem-decompose",
    "research-literature-search",
    "research-literature-screen",
    "research-novelty-check",
    "research-method-design",
    "research-experiment-design",
    "research-code-generation",
    "research-experiment-run",
    "research-result-analysis",
    "research-paper-draft",
    "research-review-verification",
    "research-latex-export",
    "research-presentation-review",
]


def _skill_md(skill_dir: str) -> Path:
    return SKILLS_ROOT / skill_dir / "SKILL.md"


def _stage_content(stage_file: str) -> str:
    index = STAGE_FILES.index(stage_file)
    return _skill_md(RESEARCH_SKILL_DIRS[index]).read_text(encoding="utf-8")


@pytest.fixture
def loader():
    return SkillLoader(lazy_load_resources=False)


# ---------------------------------------------------------------------------
# Master skill tests
# ---------------------------------------------------------------------------


class TestMasterSkill:
    """Tests for skills/auto-research/SKILL.md"""

    def test_skill_directory_exists(self):
        assert SKILLS_DIR.is_dir(), f"Missing: {SKILLS_DIR}"

    def test_skill_md_exists(self):
        assert (SKILLS_DIR / "SKILL.md").is_file()

    def test_validate_passes(self, loader):
        valid, msg = loader.validate(SKILLS_DIR)
        assert valid, f"Validation failed: {msg}"

    def test_load_succeeds(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert skill is not None

    def test_metadata_name(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert skill.metadata.name == "auto-research"

    def test_metadata_description_not_empty(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert len(skill.metadata.description) >= 20

    def test_metadata_declares_explicit_workflow_retry_budgets(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert skill.metadata.max_stage_revisits == 12
        assert skill.metadata.max_backward_jumps_per_stage == 10
        assert skill.metadata.max_backward_jumps == 20

    def test_instructions_contain_stage_table(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert "research-topic-init" in skill.instructions
        assert "research-latex-export" in skill.instructions

    def test_instructions_contain_workspace_layout(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert "Workspace Layout" in skill.instructions

    def test_instructions_contain_partial_execution(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert "Partial Execution" in skill.instructions

    def test_instructions_contain_hitl_gates(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert "ask_human" in skill.instructions

    def test_instructions_contain_stage_transitions(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert "Skill Activation Protocol" in skill.instructions
        assert "deactivate_skill" in skill.instructions

    def test_m1_uses_bounded_parallel_candidate_portfolio(self, loader):
        instructions = loader.load(SKILLS_DIR).instructions
        normalized = " ".join(instructions.split())
        assert "exactly three meaningfully different topic files" in normalized
        assert "all three `spawn_subagent` calls in one tool-call batch" in normalized
        assert "at most three total passes" in normalized
        assert "m1_portfolio.py select" in normalized
        assert "pass `--m1-only`" in normalized
        assert "Do not call `skip_stages`" in normalized
        assert "mark_stages_completed" in normalized
        assert "Candidate agents never enter Stage 6" in normalized
        assert "One-revision rule" not in normalized
        assert "LSM/m1_branches/" in normalized
        assert "verify-selection" in normalized
        assert "comparison-inputs" in normalized
        assert "prepare-selection" in normalized
        assert "check-m1" in normalized
        assert "candidate_dossier_template.md" in normalized
        assert "Pairwise Dominance" in normalized
        assert "Do not delegate file discovery" in normalized
        assert "Do not inspect helper source" in normalized
        assert "Do not create a duplicate `variants.json`" in normalized

    def test_instructions_contain_safety_rules(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert "validate_experiment_code" in skill.instructions

    def test_instructions_contain_lessons_section(self, loader):
        skill = loader.load(SKILLS_DIR)
        assert "Common Pitfalls" in skill.instructions

    def test_all_14_stages_referenced(self, loader):
        skill = loader.load(SKILLS_DIR)
        for name in RESEARCH_SKILL_DIRS:
            assert name in skill.instructions, f"{name} not found in master skill"


# ---------------------------------------------------------------------------
# Stage sub-skill tests
# ---------------------------------------------------------------------------


class TestStageSubSkills:
    """Tests for former auto-research steps now promoted to root skills."""

    def test_stages_directory_exists(self):
        assert not (SKILLS_DIR / "stages").exists()

    def test_all_14_stage_files_exist(self):
        for dirname in RESEARCH_SKILL_DIRS:
            path = _skill_md(dirname)
            assert path.is_file(), f"Missing research skill: {dirname}"

    @pytest.mark.parametrize("stage_file", STAGE_FILES)
    def test_frontmatter_parses(self, stage_file):
        content = _stage_content(stage_file)
        metadata, instructions = parse_skill_md(content)
        assert metadata.name is not None
        assert metadata.description is not None

    @pytest.mark.parametrize("stage_file", STAGE_FILES)
    def test_name_matches_filename(self, stage_file):
        content = _stage_content(stage_file)
        metadata, _ = parse_skill_md(content)
        expected_name = RESEARCH_SKILL_DIRS[STAGE_FILES.index(stage_file)]
        assert metadata.name == expected_name, (
            f"Name mismatch: frontmatter has '{metadata.name}', expected '{expected_name}'"
        )
        assert metadata.legacy_stage_name is None
        assert metadata.name.startswith("research-")
        assert not re.match(r"^\d{2}-", metadata.name)

    @pytest.mark.parametrize("stage_file", STAGE_FILES)
    def test_description_minimum_length(self, stage_file):
        content = _stage_content(stage_file)
        metadata, _ = parse_skill_md(content)
        assert len(metadata.description) >= 20, (
            f"Description too short in {stage_file}: '{metadata.description}'"
        )

    @pytest.mark.parametrize("stage_file", STAGE_FILES)
    def test_has_goal_section(self, stage_file):
        content = _stage_content(stage_file)
        _, instructions = parse_skill_md(content)
        assert "## Goal" in instructions, f"Missing ## Goal in {stage_file}"

    @pytest.mark.parametrize("stage_file", STAGE_FILES)
    def test_has_procedure_section(self, stage_file):
        content = _stage_content(stage_file)
        _, instructions = parse_skill_md(content)
        assert "## Procedure" in instructions, f"Missing ## Procedure in {stage_file}"

    @pytest.mark.parametrize("stage_file", STAGE_FILES)
    def test_has_quality_checks(self, stage_file):
        content = _stage_content(stage_file)
        _, instructions = parse_skill_md(content)
        assert "## Quality Checks" in instructions, f"Missing ## Quality Checks in {stage_file}"

    @pytest.mark.parametrize("stage_file", STAGE_FILES)
    def test_has_when_done_section(self, stage_file):
        content = _stage_content(stage_file)
        _, instructions = parse_skill_md(content)
        assert "## When Done" in instructions or "## When done" in instructions, (
            f"Missing ## When Done in {stage_file}"
        )

    @pytest.mark.parametrize("stage_file", STAGE_FILES)
    def test_auto_activate_is_false(self, stage_file):
        content = _stage_content(stage_file)
        assert "auto_activate: false" in content, (
            f"auto_activate should be false in {stage_file}"
        )

    @pytest.mark.parametrize("stage_file", STAGE_FILES)
    def test_parent_skill_is_auto_research(self, stage_file):
        content = _stage_content(stage_file)
        metadata, _ = parse_skill_md(content)
        assert metadata.parent_skill == "auto-research"

    def test_stage_ordering_is_sequential(self):
        """Promoted skills are ordered by orchestrator steps, not legacy names."""
        for fname in STAGE_FILES:
            content = _stage_content(fname)
            metadata, _ = parse_skill_md(content)
            assert metadata.name.startswith("research-")
            assert metadata.legacy_stage_name is None

    def test_latex_export_uses_sibling_skill_converter_lookup(self):
        content = _skill_md("research-latex-export").read_text(encoding="utf-8")
        assert "find /home" not in content
        assert "{SKILL_DIR}" in content
        assert "root.glob('*/scripts/build_paper_tex.py')" in content
        assert "auto-research' / 'scripts' / 'build_paper_tex.py" not in content

    def test_topic_init_uses_repo_local_env_finder_lookup(self):
        content = _skill_md("research-topic-init").read_text(encoding="utf-8")
        assert "find /home" not in content
        assert "{SKILL_DIR}" in content
        assert "root.glob('*/scripts/find_or_create_env.py')" in content
        assert "auto-research' / 'scripts' / 'find_or_create_env.py" not in content
        assert "--manager auto --workspace ." in content
        assert "ENV_RESULT_JSON:" in content
        assert "manager: MANAGER" in content
        assert "install_cmd: EXACT_INSTALL_CMD_FROM_RESULT" in content
        assert "python_argv: JSON_ARRAY_FROM_RESULT" in content
        assert "install_argv: JSON_ARRAY_FROM_RESULT" in content
        assert "timeout=3600" in content

    def test_experiment_skills_use_manager_neutral_environment_commands(self):
        code_generation = _skill_md("research-code-generation").read_text(
            encoding="utf-8"
        )
        experiment_run = _skill_md("research-experiment-run").read_text(
            encoding="utf-8"
        )
        for content in (code_generation, experiment_run):
            assert "<PYTHON_CMD>" in content
            assert "<INSTALL_CMD>" in content
            assert "conda run -n ENV_NAME" not in content
        assert "never split `python_cmd` on whitespace" in code_generation
        assert "run_python()" in experiment_run
        assert "PY='<PYTHON_CMD>" not in experiment_run

    def test_evidence_helpers_use_framework_not_experiment_interpreter(self):
        for skill_name in (
            "auto-research",
            "research-code-generation",
            "research-experiment-run",
        ):
            content = _skill_md(skill_name).read_text(encoding="utf-8")
            normalized = " ".join(content.split())
            assert "framework" in normalized.lower()
            assert "not the isolated experiment interpreter" in normalized
            assert "--force" in normalized

    def test_topic_init_mentions_validator_required_topic_artifact(self):
        content = _skill_md("research-topic-init").read_text(encoding="utf-8")
        assert "topic.md" in content
        assert "workspace/topic.md" not in content
        assert "required by the completion validator" in content

    def test_auto_research_uses_current_workspace_fallback_and_one_control_graph(self):
        content = _skill_md("auto-research").read_text(encoding="utf-8")
        metadata, _ = parse_skill_md(content)
        assert metadata.workspace_pattern == "sessions/*/workspaces/T*"
        assert "## Milestone Control Graph" in content
        assert "## Stage Dependency Graph" not in content
        assert "cheap_probe ≤20m" not in content
        assert "auto_research/" not in content

    def test_result_analysis_routes_repairs_to_owning_stage(self):
        content = _skill_md("research-result-analysis").read_text(
            encoding="utf-8"
        )
        for stage in (
            "research-method-design",
            "research-experiment-design",
            "research-code-generation",
            "research-experiment-run",
            "research-novelty-check",
        ):
            assert stage in content
        assert "## Next Attempt Handoff" in content
        assert "Next stage:" in content
        assert "Handoff brief:" in content

    def test_method_design_consumes_stage10_handoff_as_advice(self):
        content = _skill_md("research-method-design").read_text(encoding="utf-8")
        assert "analysis.md" in content
        assert "## Next Attempt Handoff" in content
        assert "LSM/lessons.md" in content
        assert "not an immutable" in content

    def test_paper_skills_forbid_visible_contribution_status_tags(self):
        draft = _skill_md("research-paper-draft").read_text(encoding="utf-8")
        experiment = _skill_md("research-experiment-design").read_text(
            encoding="utf-8"
        )
        assert "Do not print internal labels" in draft
        assert "never as visible labels" in experiment

    def test_empirical_skills_preserve_scientific_sample_conventions(self):
        master = _skill_md("auto-research").read_text(encoding="utf-8")
        design = _skill_md("research-experiment-design").read_text(
            encoding="utf-8"
        )
        code = _skill_md("research-code-generation").read_text(encoding="utf-8")
        run = _skill_md("research-experiment-run").read_text(encoding="utf-8")
        analysis = _skill_md("research-result-analysis").read_text(
            encoding="utf-8"
        )
        master, design, code, run, analysis = (
            " ".join(content.split())
            for content in (master, design, code, run, analysis)
        )

        assert "Scientific sample-size convention" in master
        assert "unique independent units" in master
        assert "DEFINE THE INDEPENDENT UNIT" in design
        assert "Running one benchmark" in design
        assert "not `n=2`" in design
        assert "stable identifier of the independent observational unit" in code
        assert "Audit independent units before accepting the run" in run
        assert "Scale cheap pilots intelligently" in run
        assert "Scientific sample-size audit" in analysis
        assert "Do not infer sample size from row count" in analysis

    def test_sample_guidance_stays_prose_only(self):
        root = Path(__file__).resolve().parents[1]
        assert not (root / "skills" / "auto-research" / "scripts" /
                    "sample_size_validator.py").exists()
        master_validator = (
            root / "skills" / "auto-research" / "scripts" /
            "validate_completion.py"
        ).read_text(encoding="utf-8")
        run_validator = (
            root / "skills" / "research-experiment-run" / "scripts" /
            "validate_completion.py"
        ).read_text(encoding="utf-8")
        assert "sample_size_contract" not in master_validator
        assert "sample_size_contract" not in run_validator

    def test_problem_decompose_mentions_validator_required_problem_artifact(self):
        content = _skill_md("research-problem-decompose").read_text(encoding="utf-8")
        normalized = re.sub(r"\s+", " ", content)
        assert "topic.md" in content
        assert "problem.md" in content
        assert "workspace/" not in content
        assert "required by the completion validator" in normalized

    def test_literature_screen_mentions_validator_required_artifacts(self):
        content = _skill_md("research-literature-screen").read_text(encoding="utf-8")
        normalized = re.sub(r"\s+", " ", content)
        assert "selected.md" in content
        assert "paper/references.bib" in content
        assert "workspace/" not in content
        assert "required by the completion validator" in normalized

    def test_novelty_check_mentions_validator_required_artifact(self):
        content = _skill_md("research-novelty-check").read_text(encoding="utf-8")
        normalized = re.sub(r"\s+", " ", content)
        assert "novelty.md" in content
        assert "freeze-goal" in content
        assert "LSM/goal_contract.json" in content
        assert "LSM/milestone_1_gate.md" in content
        assert "workspace/" not in content
        assert "required by the completion validator" in normalized

    def test_m1_candidate_stage_five_routes_without_freezing_parent_goal(self):
        topic = _skill_md("research-topic-init").read_text(encoding="utf-8")
        novelty = _skill_md("research-novelty-check").read_text(encoding="utf-8")
        criteria = (
            SKILLS_ROOT / "research-novelty-check" / "completion_criteria.md"
        ).read_text(encoding="utf-8")

        assert "tmp/m1/shared_context.md" in topic
        assert "Never start another portfolio" in topic
        assert "ACCEPT_CANDIDATE" in novelty
        assert "REVISE_CANDIDATE" in novelty
        assert "DROP_CANDIDATE" in novelty
        assert "activate exactly the recorded `next_stage`" in novelty
        assert "do not freeze a goal" in novelty.lower()
        assert "three-round branch limit" in criteria
        assert "Strongest Rejection Case" in novelty
        assert "Evidence-Gap Delegation" in novelty
        assert "forced revision is not" in novelty

    def test_literature_screen_uses_deterministic_bibtex_extractor(self):
        content = _skill_md("research-literature-screen").read_text(encoding="utf-8")
        assert "scripts/extract_bibtex.py" in content
        assert "--minimum-coverage 0.95" in content
        assert "Do not generate a Python dictionary" in content

    def test_method_design_mentions_validator_required_artifact(self):
        content = _skill_md("research-method-design").read_text(encoding="utf-8")
        normalized = re.sub(r"\s+", " ", content)
        assert "method.md" in content
        assert "workspace/" not in content
        assert "required by the completion validator" in normalized

    def test_experiment_design_mentions_validator_required_artifact(self):
        content = _skill_md("research-experiment-design").read_text(encoding="utf-8")
        normalized = re.sub(r"\s+", " ", content)
        assert "experiment_plan.md" in content
        assert "workspace/" not in content
        assert "required by the completion validator" in normalized

    def test_latex_export_does_not_mutate_repo_skill_files(self):
        content = _skill_md("research-latex-export").read_text(encoding="utf-8")
        assert 'read_file("skills/auto-research/SKILL.md")' not in content
        assert "skills/auto-research/SKILL.md" not in content
        assert "Do not edit repository skill files during a task run" in content
        assert "lessons_learned.md" in content
        assert "workspace/" not in content

    def test_research_stage_skills_use_workspace_relative_paths_without_prefix(self):
        for skill_dir in RESEARCH_SKILL_DIRS:
            content = _skill_md(skill_dir).read_text(encoding="utf-8")
            assert "workspace/" not in content, skill_dir

    def test_stage_transitions_chain(self):
        """Each stage (except 10 and 13) should reference the next stage."""
        for i in range(1, 13):
            fname = STAGE_FILES[i - 1]
            content = _stage_content(fname)
            _, instructions = parse_skill_md(content)

            if i == 10:
                # Stage 10 has multiple transitions (PROCEED/REFINE/PIVOT)
                assert "research-paper-draft" in instructions
                assert "research-experiment-run" in instructions
                assert "research-novelty-check" in instructions
                continue

            next_name = RESEARCH_SKILL_DIRS[i]
            assert next_name in instructions, (
                f"Stage {i:02d} should reference next stage '{next_name}'"
            )


# ---------------------------------------------------------------------------
# Stage-specific content tests
# ---------------------------------------------------------------------------


class TestStageSpecificContent:
    """Verify domain-specific content in key stages."""

    def test_stage03_mentions_academic_search(self):
        content = _stage_content("03-literature-search.md")
        assert "academic_search" in content

    def test_experiment_stages_inherit_configured_provider_authentication(self):
        design = _skill_md("research-experiment-design").read_text(encoding="utf-8")
        code = _skill_md("research-code-generation").read_text(encoding="utf-8")
        run = _skill_md("research-experiment-run").read_text(encoding="utf-8")
        design = re.sub(r"\s+", " ", design)
        code = re.sub(r"\s+", " ", code)
        run = re.sub(r"\s+", " ", run)

        assert "API_TYPE" in design
        assert "OPENAI_API_KEY" in design and "Entra ID" in design
        assert "azure-entraid-api" in code
        assert "hard-code" in code and "public OpenAI endpoint" in code
        assert "same provider/authentication path" in run
        assert "OPENAI_API_KEY" in run and "API_TYPE=EntraID" in run

    def test_stage03_mentions_grounding_rule(self):
        content = _stage_content("03-literature-search.md")
        assert "Grounding Rule" in content

    def test_stage05_mentions_hitl_gate(self):
        content = _stage_content("05-novelty-check.md")
        assert "ask_human" in content

    def test_stage06_mentions_hitl_gate(self):
        content = _stage_content("06-method-design.md")
        assert "ask_human" in content

    def test_stage08_mentions_validate_code(self):
        content = _stage_content("08-code-generation.md")
        assert "validate_experiment_code" in content

    def test_stage10_mentions_decision_options(self):
        content = _stage_content("10-result-analysis.md")
        assert "PROCEED" in content
        assert "REFINE" in content
        assert "PIVOT" in content

    def test_stage11_has_anti_fabrication_rules(self):
        content = _stage_content("11-paper-draft.md")
        assert "Anti-Fabrication" in content
        assert "[source:" in content

    def test_stage11_has_source_tagging(self):
        content = _stage_content("11-paper-draft.md")
        assert "Source-Tagging Protocol" in content

    def test_stage12_has_three_verification_layers(self):
        content = _stage_content("12-review-verification.md")
        assert "Layer 1" in content
        assert "Layer 2" in content
        assert "Layer 3" in content
        assert "Programmatic Verification" in content
        assert "Multi-Model Review" in content
        assert "Citation Audit" in content

    def test_stage12_mentions_verify_draft_py(self):
        content = _stage_content("12-review-verification.md")
        assert "verify_draft.py" in content

    def test_latex_export_mentions_bibtex(self):
        content = _stage_content("13-latex-export.md")
        assert "BibTeX" in content or "bibtex" in content or "references.bib" in content

    def test_latex_export_mentions_pdflatex(self):
        content = _stage_content("13-latex-export.md")
        assert "pdflatex" in content

    def test_completion_criteria_owns_experiment_quality_checks(self):
        content = (SKILLS_DIR / "completion_criteria.md").read_text(encoding="utf-8")
        assert "progress.json" in content
        assert "done < total" in content
        assert "zero-example rows" in content
        assert "smoke/placeholder evidence" in content
        assert "exactly identical numeric traces" in content

    def test_completion_criteria_owns_latex_log_quality_checks(self):
        content = (SKILLS_DIR / "completion_criteria.md").read_text(encoding="utf-8")
        assert "paper.log" in content
        assert "paper.blg" in content
        assert "undefined citation" in content
        assert "Misplaced alignment tab character" in content


# ---------------------------------------------------------------------------
# Template tests
# ---------------------------------------------------------------------------


class TestLaTeXTemplates:
    """Tests for skills/research-paper-draft/templates/paper/ venue subfolders."""

    # (subfolder, template_filename) pairs
    TEMPLATES = [
        ("NeurIPS", "neurips.tex"),
        ("ICML", "icml.tex"),
        ("ICLR", "iclr2027_conference.tex"),
        ("ACL", "acl.tex"),
        ("generic", "generic.tex"),
    ]

    def test_templates_directory_exists(self):
        assert (SKILLS_ROOT / "research-paper-draft" / "templates" / "paper").is_dir()

    @pytest.mark.parametrize("subfolder,template", TEMPLATES)
    def test_template_exists(self, subfolder, template):
        path = SKILLS_ROOT / "research-paper-draft" / "templates" / "paper" / subfolder / template
        assert path.is_file(), f"Missing template: {subfolder}/{template}"

    @pytest.mark.parametrize("subfolder,template", TEMPLATES)
    def test_template_has_documentclass(self, subfolder, template):
        content = (
            SKILLS_ROOT / "research-paper-draft" / "templates" / "paper" / subfolder / template
        ).read_text()
        assert "\\documentclass" in content

    @pytest.mark.parametrize("subfolder,template", TEMPLATES)
    def test_template_has_placeholders(self, subfolder, template):
        content = (
            SKILLS_ROOT / "research-paper-draft" / "templates" / "paper" / subfolder / template
        ).read_text()
        assert "TITLE PLACEHOLDER" in content.replace("_", " ")
        assert "ABSTRACT PLACEHOLDER" in content.replace("_", " ")

    @pytest.mark.parametrize("subfolder,template", TEMPLATES)
    def test_template_has_bibliography(self, subfolder, template):
        content = (
            SKILLS_ROOT / "research-paper-draft" / "templates" / "paper" / subfolder / template
        ).read_text()
        assert "bibliography" in content.lower()

    @pytest.mark.parametrize("subfolder,template", TEMPLATES)
    def test_template_has_standard_sections(self, subfolder, template):
        content = (
            SKILLS_ROOT / "research-paper-draft" / "templates" / "paper" / subfolder / template
        ).read_text()
        assert "Introduction" in content
        assert "Related Work" in content
        assert "Method" in content
        assert "Conclusion" in content
