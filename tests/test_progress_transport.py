"""Tests for model publication inputs and host-owned report metadata."""

from __future__ import annotations

import copy
import json

import pytest

from copanion.tools.progress import PublishProgressCardTool, ResolveProgressActionTool


class _Context:
    def get_action_history(self):
        return [{"tool_name": "activate_skill",
                 "tool_input": {"skill_name": "iai-l1-core-module"}, "success": True}]


class _Agent:
    context = _Context()


def _snapshot(detail=False):
    context = {
        "snapshot_id": "progress:session:T001:3", "revision": 3, "task_id": "T001",
        "current": {"milestone": {"description": "Sweep complete"}},
    }
    if detail:
        context.update(
            snapshot_id="detail:new", revision=1,
            report_kind="progress_detail_report",
            source_snapshot_id="progress:session:T001:3", source_snapshot_revision=3,
            source_report={"id": "detail:parent"},
            detail_request={"query": "  Explain the result.\n"},
            detail_actions=[{"id": "request_details", "max_length": 100}],
        )
    return context


@pytest.mark.asyncio
async def test_publish_assembles_shell_without_model_control_code():
    tool = PublishProgressCardTool(_Agent(), _snapshot())
    payload = _publication()
    payload['render_request'].update(html='<section class="report-shell shell-content-block">Finding</section>', css='', js='', overview={'headline':'Finding','completed':3,'total':14})
    result = json.loads(await tool.execute(**payload))
    assert result['published']
    widget = tool.publication['progress_card']['iai']['generated_widget']
    assert '#run-overview:hover' in widget['css']
    assert '.shell-actions:hover' in widget['css']
    assert widget['html'].count('id="shell-abort"') == 1
    assert 'window.submitProgressAction' in widget['js']
    assert '"completed": 3' in widget['js']
    assert 'overview' not in widget  # The saved GUI payload is fully assembled.


def _publication():
    return {
        "report_text": "# Findings\nFull supporting evidence.\n",
        "blocks": [{
            "order": 1, "content": "Full supporting evidence.",
            "design": {"format": ["prose"], "organization": "One column.",
                       "emphasis": "Highlight the finding."},
        }],
        "render_request": {
            "render_mode": "generated", "title": "Research progress",
            "html": "<article><textarea id='query'></textarea><button id='details'>Details</button></article>",
            "css": "article { color: CanvasText; }",
            "js": "document.getElementById('details').addEventListener('click', () => window.submitProgressAction('request_details', {query: document.getElementById('query').value}));",
            "height": 320,
        },
        "content": "Research progress updated",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [False, True])
async def test_publish_uses_blocks_and_host_owned_identity(detail):
    snapshot = _snapshot(detail)
    snapshot.update(active_stage="research-topic-init", stage_family="workflow",
                    workflow_progress={"completed": 1, "total": 14},
                    elapsed="1m", cost_usd=0.25)
    tool = PublishProgressCardTool(_Agent(), snapshot)
    payload = _publication()
    result = json.loads(await tool.execute(**payload))
    assert result["published"] is True
    card = tool.publication["progress_card"]
    assert card["id"] == snapshot["snapshot_id"]
    assert card["revision"] == snapshot["revision"]
    assert card["iai"]["report_text"] == payload["report_text"]
    assert "planner_handoff" not in card["iai"]
    display = card["iai"]["widget_contract"]["display"]
    assert display["blocks"] == payload["blocks"]
    assert not {"active_stage", "stage_family", "workflow_progress", "elapsed",
                "cost_usd"} & display.keys()
    assert not {"detail_sections", "key_milestone_achievement",
                "most_severe_barrier", "next_steps", "details_expanded"} & display.keys()
    assert card["source_snapshot_id"] == "progress:session:T001:3"
    if detail:
        assert card["source_report_id"] == "detail:parent"
    for action in card["action_contracts"]:
        assert action["task_id"] == "T001"
        assert action["snapshot_revision"] == snapshot["revision"]
    details = card["action_contracts"][-1]
    assert details["requires_text"] is True
    assert details["max_length"] == (100 if detail else 2000)
    if detail:
        assert display["query"] == snapshot["detail_request"]["query"]
    assert tool.publication["activation_trace"] == ["iai-l1-core-module"]
    assert card["iai"]["renderer"] == "iai-l4-research-progress-renderer"
    assert card["iai"]["widget_contract"]["return_to"] == "iai-l1-core-module"
    assert set(tool.input_schema["properties"]) == {
        "report_text", "blocks", "render_request", "content",
    }


@pytest.mark.asyncio
async def test_publication_context_and_payload_are_copied():
    snapshot = _snapshot(True)
    tool = PublishProgressCardTool(_Agent(), snapshot)
    snapshot["snapshot_id"] = "tampered"
    payload = _publication()
    expected = copy.deepcopy(payload["blocks"])
    assert json.loads(await tool.execute(**payload))["published"]
    payload["blocks"][0]["content"] = "tampered"
    card = tool.publication["progress_card"]
    assert card["id"] == "detail:new"
    assert card["iai"]["widget_contract"]["display"]["blocks"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["progress_card", "widget_contract", "planner_handoff",
                                   "snapshot_id", "actions"])
async def test_model_cannot_supply_host_metadata(field):
    payload = _publication()
    payload[field] = {}
    tool = PublishProgressCardTool(_Agent(), _snapshot())
    assert not json.loads(await tool.execute(**payload))["published"]
    assert tool.publication is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["height", "title", "html", "css", "js", "render_mode"])
@pytest.mark.parametrize("duplicate", [False, True])
async def test_misplaced_render_fields_explain_location_and_allow_retry(field, duplicate):
    payload = _publication()
    payload[field] = payload["render_request"][field]
    if not duplicate:
        del payload["render_request"][field]
    tool = PublishProgressCardTool(_Agent(), _snapshot())
    result = json.loads(await tool.execute(**payload))
    assert result["published"] is False
    assert f"render_request.{field}" in result["error"]
    assert "field-location error, not a value error" in result["error"]
    assert tool.publication is None
    payload["render_request"][field] = payload.pop(field)
    assert json.loads(await tool.execute(**payload))["published"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("mutate", [
    lambda p: p.update(blocks=[]),
    lambda p: p.update(report_text=" "),
    lambda p: p["blocks"][0].update(order=2),
    lambda p: p["blocks"][0].update(content=""),
    lambda p: p["blocks"][0]["design"].pop("format"),
    lambda p: p["blocks"][0]["design"].update(format=[]),
    lambda p: p["render_request"].update(height=100),
    lambda p: p["render_request"].update(html=7),
    lambda p: p["render_request"].update(extra=True),
    lambda p: p["render_request"].update(css="@import url(https://example.com/a.css);"),
])
async def test_invalid_content_or_unsafe_rendering_is_rejected(mutate):
    payload = _publication()
    mutate(payload)
    tool = PublishProgressCardTool(_Agent(), _snapshot())
    result = json.loads(await tool.execute(**payload))
    assert not result["published"]
    assert tool.publication is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("snapshot_id", ""), ("revision", True), ("task_id", ""),
    ("source_snapshot_id", None), ("source_snapshot_revision", 0),
    ("report_kind", "metric_dashboard"),
])
async def test_invalid_host_identity_is_rejected(field, value):
    snapshot = _snapshot(True)
    snapshot[field] = value
    tool = PublishProgressCardTool(_Agent(), snapshot)
    assert not json.loads(await tool.execute(**_publication()))["published"]


@pytest.mark.asyncio
async def test_resolve_progress_action_transports_skill_authored_host_action():
    tool = ResolveProgressActionTool(_Agent())

    result = json.loads(
        await tool.execute(
            planner_handoff={
                "host_action": {"action": "suggest", "text": "Broaden the audit"}
            },
        )
    )

    assert result == {"resolved": True, "action": "suggest"}
    assert tool.resolution["host_action"]["text"] == "Broaden the audit"
    assert tool.resolution["host_action"]["message"] == "Broaden the audit"
    assert tool.validate_input({"planner_handoff": {"host_action": {"action": "suggest"}}}) is None
    assert "core_handoff" not in tool.input_schema["properties"]
    assert "core_handoff" not in tool.resolution


def test_resolve_progress_action_rejects_missing_planner_handoff():
    tool = ResolveProgressActionTool(_Agent())

    error = tool.validate_input({})

    assert error == "planner_handoff must be a non-empty object"


@pytest.mark.asyncio
async def test_resolve_progress_action_normalizes_equivalent_payload_shapes():
    suggest = ResolveProgressActionTool(_Agent())
    details = ResolveProgressActionTool(_Agent())

    suggest_result = json.loads(await suggest.execute(
        planner_handoff={
            "host_action": {
                "type": "suggest",
                "message": "Preserve the current scope",
            }
        },
    ))
    details_result = json.loads(await details.execute(
        planner_handoff={
            "host_action": {
                "action": "request_details",
                "values": {"focus": "stage_detail"},
            }
        },
    ))

    assert suggest_result == {"resolved": True, "action": "suggest"}
    assert suggest.resolution["host_action"]["message"] == "Preserve the current scope"
    assert details_result == {"resolved": True, "action": "request_details"}
    assert details.resolution["host_action"]["focus"] == "stage_detail"


@pytest.mark.asyncio
async def test_resolve_progress_action_does_not_invent_detail_focus():
    details = ResolveProgressActionTool(_Agent())

    await details.execute(
        planner_handoff={
            "host_action": {"action": "request_details"},
        },
    )

    assert details.resolution["host_action"]["focus"] == ""


@pytest.mark.asyncio
async def test_resolve_progress_action_accepts_validated_action_fallback():
    tool = ResolveProgressActionTool(_Agent())

    result = json.loads(await tool.execute(
        planner_handoff={
            "planner_decision": "action_validated",
            "validated_action": {
                "type": "suggest",
                "message": "Continue metadata-only evidence repair",
            },
        },
    ))

    assert result == {"resolved": True, "action": "suggest"}
    assert tool.resolution["host_action"] == {
        "type": "suggest",
        "action": "suggest",
        "message": "Continue metadata-only evidence repair",
    }


@pytest.mark.asyncio
async def test_resolve_progress_action_preserves_validated_detail_focus():
    tool = ResolveProgressActionTool(_Agent())

    result = json.loads(await tool.execute(
        planner_handoff={
            "planner_decision": "action_validated",
            "validated_action": {
                "type": "request_details",
                "detail_focus": "stage_detail",
            },
        },
    ))

    assert result == {"resolved": True, "action": "request_details"}
    assert tool.resolution["host_action"]["focus"] == "stage_detail"


@pytest.mark.asyncio
async def test_published_report_roundtrips_into_historical_details(monkeypatch):
    from types import SimpleNamespace
    from copanion.tools.progress import ProgressPublicationManager, ResearchProgressSnapshotBuilder

    snapshot = _snapshot()
    tool = PublishProgressCardTool(_Agent(), snapshot)
    payload = _publication()
    await tool.execute(**payload)
    # Simulate saving and reloading the published card.
    card = json.loads(json.dumps(tool.publication["progress_card"]))
    frozen = {**snapshot, "current": {"milestone": {"description": "Original evidence"}}}
    monkeypatch.setattr(ResearchProgressSnapshotBuilder, "load_snapshot",
                        lambda self, source_id: copy.deepcopy(frozen)
                        if source_id == snapshot["snapshot_id"] else None)
    emitted, captured = [], []
    parent = SimpleNamespace(_exec_ctx=SimpleNamespace(on_tool_event=emitted.append))
    manager = ProgressPublicationManager(parent, lambda text, path, **kw: {"content": text, **kw})

    async def publish(context):
        captured.append(copy.deepcopy(context))
        renderer = PublishProgressCardTool(_Agent(), context)
        answer = _publication()
        answer["report_text"] = "# Detail answer"
        await renderer.execute(**answer)
        return renderer.publication

    manager.sidecar.publish = publish
    question = "  Why this result?\n"
    for _ in range(2):
        resolution = await manager.resolve_action(card, {
            "action": "request_details", "values": {"query": question},
        })
        assert resolution["host_action"]["query"] == question
        report_id = manager.schedule_details(
            resolution["host_action"], card=card,
            progress_id=card["id"], revision=card["revision"],
        )
        assert report_id
        import asyncio
        await asyncio.gather(*manager._background_tasks)
        assert captured[-1]["source_report"]["report_text"] == card["iai"]["report_text"]
        assert captured[-1]["current"] == frozen["current"]
        card = json.loads(json.dumps(emitted[-1]["progress_card"]))
        assert card["source_snapshot_id"] == snapshot["snapshot_id"]
        assert card["iai"]["widget_contract"]["display"]["query"] == question
        assert card["iai"]["report_text"] == "# Detail answer"
        assert card["iai"]["widget_contract"]["display"]["blocks"] == payload["blocks"]


@pytest.mark.asyncio
async def test_missing_snapshot_is_not_reconstructed_from_card():
    from types import SimpleNamespace
    from copanion.tools.progress import ProgressPublicationManager
    tool = PublishProgressCardTool(_Agent(), _snapshot())
    await tool.execute(**_publication())
    card = tool.publication["progress_card"]
    parent = SimpleNamespace(_exec_ctx=SimpleNamespace(on_tool_event=lambda event: None))
    manager = ProgressPublicationManager(parent, lambda text, path, **kw: kw)
    assert manager.schedule_details(
        {"action": "request_details", "query": "Explain", "focus": "all"},
        card=card, progress_id=card["id"], revision=card["revision"],
    ) is None
    assert not manager._background_tasks
