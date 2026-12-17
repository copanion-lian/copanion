"""Session-bound generated widgets for research IAI steering."""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from copanion.tools.steering_shell import TEXT_FIELDS, compose_steering_shell, validate_content
from copanion.tools.base import BaseTool
from copanion.tools.progress.validation import validate_generated_widget_request

WidgetInputFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
widget_input_fn_var: ContextVar[WidgetInputFn | None] = ContextVar(
    "iai_widget_input_fn", default=None,
)


def validate_widget_return(request: dict[str, Any], result: Any) -> str | None:
    if not isinstance(result, dict) or result.get("action") not in {"submit", "dismiss"}:
        return "Widget action must be submit or dismiss."
    values = result.get("values")
    if not isinstance(values, dict):
        return "Widget values must be an object."
    if result["action"] == "dismiss":
        if values:
            return "Dismissal must not submit decision values."
    if not isinstance(result.get("freeform_note", ""), str):
        return "Widget freeform_note must be text."
    try:
        encoded = json.dumps(result, allow_nan=False)
    except (TypeError, ValueError):
        return "Widget return must contain finite JSON values."
    if len(encoded) > 50_000:
        return "Widget return exceeds the size limit."
    return None


class RenderHtmlWidgetTool(BaseTool):
    """Render L4's sandboxed UI and await an explicit structured decision."""

    @property
    def name(self) -> str:
        return "render_html_widget"

    @property
    def description(self) -> str:
        return (
            "Display an interactive research IAI structured_form or review_list. "
            "Supply only middle content in html/css/js, plus L3 display, controls and typed expected_return. "
            "The host adds the fixed shell, theme-aware styles and Submit/Dismiss. "
            "Use title/display.summary for header wording and optional text for footer wording. "
            "Initialize window.configureSteering({collectValues, validateValues}) in js; "
            "do not submit a full form, header, footer or shell CSS/JS. Waits for real input."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                **{key: {"type": "string"} for key in (
                    "widget_id", "title", "html", "css", "js",
                    "planner_id", "interaction_goal",
                )},
                "widget_type": {"type": "string", "enum": ["structured_form", "review_list"]},
                "height": {"type": "integer", "minimum": 240, "maximum": 720},
                "text": {"type": "object", "properties": {key: {"type": "string", "maxLength": 500} for key in TEXT_FIELDS}, "additionalProperties": False},
                "display": {"type": "object"},
                "controls": {"type": "array", "items": {"type": "object"}},
                "expected_return": {"type": "object"},
            },
            "required": [
                "widget_id", "widget_type", "title", "html", "css", "js",
                "planner_id", "interaction_goal", "display", "controls", "expected_return",
            ],
            "additionalProperties": False,
        }

    def validate_input(self, tool_input: dict[str, Any]) -> str | None:
        schema = self.input_schema
        if set(schema["required"]) - tool_input.keys():
            return "Missing required widget fields."
        if tool_input.keys() - schema["properties"].keys():
            return "Unexpected widget fields."
        for key in ("widget_id", "title", "html", "css", "js", "planner_id", "interaction_goal"):
            if not isinstance(tool_input[key], str):
                return f"{key} must be text."
        for key in ("widget_id", "title", "planner_id", "interaction_goal"):
            if not tool_input[key].strip() or len(tool_input[key]) > 500:
                return f"{key} must contain 1 to 500 characters."
        if tool_input["widget_type"] not in {"structured_form", "review_list"}:
            return "Unsupported steering widget type."
        height = tool_input.get("height", 420)
        if type(height) is not int or not 240 <= height <= 720:
            return "Widget height must be an integer from 240 to 720."
        if not isinstance(tool_input["display"], dict):
            return "Widget display must be an object."
        controls = tool_input["controls"]
        if not isinstance(controls, list) or not all(isinstance(item, dict) for item in controls):
            return "Widget controls must be an array of objects."
        expected = tool_input["expected_return"]
        if not isinstance(expected, dict) or not expected:
            return "Widget expected_return must declare its structured fields."
        wording = tool_input.get("text", {})
        if (not isinstance(wording, dict) or set(wording) - set(TEXT_FIELDS)
                or any(not isinstance(v, str) or not v.strip() or len(v) > 500 for v in wording.values())):
            return "text must contain supported nonempty wording fields of at most 500 characters."
        try:
            encoded = json.dumps(tool_input, allow_nan=False)
        except (TypeError, ValueError):
            return "Widget request must contain finite JSON values."
        if len(encoded) > 350_000:
            return "Widget request exceeds the size limit."
        error = validate_generated_widget_request(
            tool_input, callback_names=("window.configureSteering",),
        )
        return error or validate_content(tool_input)

    async def execute(self, **kwargs: Any) -> str:
        error = self.validate_input(kwargs)
        input_fn = widget_input_fn_var.get()
        if error:
            logger.warning("IAI widget was not presented: {}", error)
            return json.dumps({"action": "error", "message": error})
        if input_fn is None:
            error = "No interactive widget channel is bound; no widget was shown."
            logger.warning(error)
            return json.dumps({"action": "error", "message": error})
        try:
            request = compose_steering_shell(copy.deepcopy(kwargs))
        except (OSError, ValueError) as exc:
            return json.dumps({"action": "error", "message": str(exc)})
        result = await input_fn(request)
        error = validate_widget_return(request, result)
        if error:
            logger.warning("Rejected IAI widget return: {}", error)
            return json.dumps({"action": "error", "widget_id": kwargs["widget_id"], "message": error})
        return json.dumps({
            "widget_id": kwargs["widget_id"], "planner_id": kwargs["planner_id"],
            "action": result["action"], "values": result["values"],
            "freeform_note": result.get("freeform_note", ""),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }, ensure_ascii=False)
