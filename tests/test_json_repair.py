import logging

from copanion.utils.json_repair import robust_json_parse


def test_robust_json_parse_object_ignores_trailing_prose():
    result = robust_json_parse(
        '{"goal": "Deck", "steps": [{"id": 1, "description": "Read", "status": "todo"}]}\n'
        "I will now begin.",
        expect="object",
        log_label="test",
    )

    assert result["goal"] == "Deck"
    assert result["steps"][0]["description"] == "Read"


def test_robust_json_parse_object_uses_first_complete_object():
    result = robust_json_parse(
        '{"goal": "First", "steps": [{"id": 1, "description": "A", "status": "todo"}]}\n'
        '{"goal": "Second", "steps": []}',
        expect="object",
        log_label="test",
    )

    assert result["goal"] == "First"
    assert len(result["steps"]) == 1


def test_robust_json_parse_can_suppress_expected_failure_warning(caplog):
    with caplog.at_level(logging.WARNING):
        result = robust_json_parse(
            "plain direct answer",
            expect="object",
            log_label="test.quiet",
            warn_on_failure=False,
        )

    assert result is None
    assert "JSON parse failed" not in caplog.text
