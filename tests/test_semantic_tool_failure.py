import json

import pytest

from copanion.core.agent import _semantic_tool_failure
from copanion.core.tool_events import ToolEvent


def test_activate_skill_stuck_loop_output_is_tool_failure():
    failed, failure_class = _semantic_tool_failure(
        "activate_skill",
        "⛔ STUCK LOOP DETECTED (attempt 3): STOP calling activate_skill and deactivate_skill.",
        {"skill_name": "research-literature-screen"},
    )

    assert failed is True
    assert failure_class is not None


def test_activate_skill_evidence_guard_is_validation_failure():
    failed, failure_class = _semantic_tool_failure(
        "activate_skill",
        "Cannot activate stage. HARD BLOCK: EVIDENCE ELIGIBILITY GUARD: stale",
        {"skill_name": "research-paper-draft"},
    )

    assert failed is True
    assert failure_class == "validation_failed"


def test_academic_search_structured_success_ignores_incidental_denial_text():
    failed, failure_class = _semantic_tool_failure(
        "academic_search",
        json.dumps({
            "schema_version": 1,
            "count": 1,
            "papers": [{"title": "Access denied patterns in network logs"}],
        }),
        {"query": "network access"},
    )

    assert failed is False
    assert failure_class is None


def test_academic_search_total_provider_outage_is_tool_failure():
    failed, failure_class = _semantic_tool_failure(
        "academic_search",
        json.dumps({
            "schema_version": 1,
            "count": 0,
            "papers": [],
            "error": "all academic providers unavailable",
        }),
        {"query": "graph learning"},
    )

    assert failed is True
    assert failure_class is not None


@pytest.mark.parametrize(
    "content",
    [
        'print("HARD BLOCK: " + message)',
        "completion validation failed: blocked: missing artifact",
        "HTTP 403 Forbidden: access denied",
    ],
)
def test_file_content_read_is_not_a_tool_failure(content):
    failed, failure_class = _semantic_tool_failure(
        "read_file",
        content,
        {"path": "validate_completion.py"},
    )

    assert failed is False
    assert failure_class is None


def test_browser_text_denial_is_tool_failure():
    failed, failure_class = _semantic_tool_failure(
        "get_text",
        "HTTP 403 Forbidden: access denied",
        {"url": "https://example.com"},
    )

    assert failed is True
    assert failure_class is not None


def test_browser_text_can_quote_workflow_markers():
    failed, failure_class = _semantic_tool_failure(
        "get_text",
        "Documentation says HARD BLOCK: completion validation failed",
        {"url": "https://example.com/docs"},
    )

    assert failed is False
    assert failure_class is None


def test_tool_error_stream_event_exposes_bounded_adaptive_guidance():
    event = ToolEvent(
        type="tool_error",
        tool_call_id="call-1",
        tool_name="execute_command",
        success=False,
        error_text="validator failed",
        guidance="[[AGENT_HINT: ADAPTIVE REPLAN CHECKPOINT]] " + "x" * 3000,
    )

    streamed = event.to_stream_dict()

    assert streamed["guidance"].startswith(
        "[[AGENT_HINT: ADAPTIVE REPLAN CHECKPOINT]]"
    )
    assert len(streamed["guidance"]) == 2003
