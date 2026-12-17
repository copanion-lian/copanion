from copanion.core.completion.artifact_audit import (
    completion_artifact_quality_notes,
    task_mentions_explicit_deliverable,
    task_mentions_explicit_output_constraints,
)


def test_task_mentions_explicit_deliverable_for_saved_report():
    assert task_mentions_explicit_deliverable(
        "Produce a saved markdown report in deliverables/report.md."
    )


def test_task_mentions_output_constraints_for_terminal_checklist():
    assert task_mentions_explicit_output_constraints(
        "Write a post that must end with a 5-bullet checklist."
    )


def test_artifact_quality_notes_flag_placeholder_deliverable(tmp_path):
    deliverables = tmp_path / "deliverables"
    deliverables.mkdir()
    (deliverables / "laptop_comparison.md").write_text(
        "Laptop comparison report generated in chat.",
        encoding="utf-8",
    )

    notes = completion_artifact_quality_notes(
        task="Produce a comparison report.",
        response="Done.",
        workspace=tmp_path,
    )

    assert "Potential weak deliverable" in notes
    assert "laptop_comparison.md" in notes


def test_artifact_quality_notes_surface_end_with_constraint():
    notes = completion_artifact_quality_notes(
        task="Write a post that must end with a checklist.",
        response="# Post\n\n## Checklist\n- one\n\n## References\n- ref",
        workspace=None,
    )

    assert "end with" in notes
    assert "content after a Checklist section" in notes

