from __future__ import annotations

import importlib
from pathlib import Path

import pytest


pytest.importorskip("pexpect")
runner = importlib.import_module("tests.agent_simulations_cli.run_cli_simulation")


def _completed_result(*answers: str):
    result = runner.CLIRunResult()
    result.launched = True
    result.completed = True
    result.assistant_texts = list(answers)
    result.transcript = "\n".join(f"[assistant] {answer}\n[stats] done" for answer in answers)
    return result


def test_multi_turn_terms_are_scored_across_assistant_answers(tmp_path: Path) -> None:
    result = _completed_result(
        "NASA found a current science headline from a named source.",
        "scheduled the check-in for about 2 minutes from now.",
    )

    evalr = runner.evaluate_case(
        {
            "id": "multi",
            "turns": ["find NASA news", "schedule it"],
            "expected": {
                "required_terms": ["NASA"],
                "any_terms": ["scheduled", "2 minutes"],
                "min_required_term_hits": 3,
                "min_turns_answered": 2,
            },
        },
        result,
        str(tmp_path),
    )

    assert evalr["verdict"] == "PASS"


def test_scheduler_prompt_case_uses_live_repl() -> None:
    case = {
        "id": "reminder_joke_gym",
        "prompt": "Remind me to go to gym in 2 minutes and tell me a joke in 1 minute",
        "post_final_wait_sec": 200,
        "expected": {"requires_scheduled_delivery": True},
    }

    assert runner.case_requires_live_repl(case) is True
    assert runner.case_turns(case) == [case["prompt"]]
    assert runner.case_mode_label(case) == "interactive_single_turn"


def test_case_file_base_path_is_case_scoped_and_sanitized() -> None:
    root = "/tmp/copanion-cli-sim-suite"

    first = runner.case_file_base_path(root, "same/case", 1)
    second = runner.case_file_base_path(root, "same/case", 2)

    assert first == "/tmp/copanion-cli-sim-suite/01_same_case"
    assert second == "/tmp/copanion-cli-sim-suite/02_same_case"
    assert first != second


def test_deliverable_scan_stays_inside_current_case_root(tmp_path: Path) -> None:
    current = tmp_path / "01_current"
    previous = tmp_path / "00_previous"
    current.mkdir()
    previous.mkdir()
    (previous / "old.png").write_bytes(b"x" * 6000)

    assert runner.find_deliverable_files(str(current), image_only=True) == []

    fresh = current / "fresh.png"
    fresh.write_bytes(b"x" * 6000)

    assert runner.find_deliverable_files(str(current), image_only=True) == [
        str(fresh)
    ]


def test_main_routes_scheduler_prompt_through_live_repl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def fake_live(case, **kwargs):
        calls.append((case["id"], kwargs["env"]["FILE_BASE_PATH"]))
        result = _completed_result(
            "scheduled gym joke reminder for 1 minute and 2 minutes"
        )
        result.transcript += "\nScheduled task completed\njoke reminder gym"
        return result

    def fake_single(*_args, **_kwargs):
        raise AssertionError("scheduler delivery cases must not use --exit-after")

    monkeypatch.setattr(runner, "run_multi_turn_case", fake_live)
    monkeypatch.setattr(runner, "run_single_turn_case", fake_single)

    rc = runner.main(
        [
            "--case-id",
            "reminder_joke_gym",
            "--output-dir",
            str(tmp_path),
        ]
    )

    assert rc == 0
    assert len(calls) == 1
    case_id, file_base = calls[0]
    assert case_id == "reminder_joke_gym"
    assert file_base.endswith("/01_reminder_joke_gym")
