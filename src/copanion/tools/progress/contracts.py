"""Schemas for model-authored report content, design, and rendering code."""

from __future__ import annotations

from typing import Any, Dict, Optional

from copanion.tools.progress.validation import validate_generated_widget_request


def publication_schema() -> Dict[str, Any]:
    text = {"type": "string"}
    design = {
        "type": "object",
        "properties": {
            "format": {"type": "array", "items": text, "minItems": 1},
            "organization": text,
            "emphasis": text,
        },
        "required": ["format", "organization", "emphasis"],
        "additionalProperties": False,
    }
    block = {
        "type": "object",
        "properties": {
            "order": {"type": "integer", "minimum": 1},
            "content": text,
            "design": design,
        },
        "required": ["order", "content", "design"],
        "additionalProperties": False,
    }
    render = {
        "type": "object",
        "properties": {
            "render_mode": {"type": "string", "enum": ["generated"]},
            "title": text,
            "html": text,
            "css": text,
            "js": text,
            "height": {"type": "integer", "minimum": 240, "maximum": 720},
            "overview": {
                "type": "object",
                "description": "Optional opening overview transcribed only from L3. Omit when absent.",
                "properties": {
                    **{key: text for key in ('headline', 'activeStage', 'elapsed', 'cost', 'reportedStage')},
                    "completed": {"type": "integer", "minimum": 0},
                    "total": {"type": "integer", "minimum": 1},
                },
                "additionalProperties": False,
            },
        },
        "required": ["render_mode", "title", "html", "css", "js", "height"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "report_text": text,
            "blocks": {"type": "array", "items": block, "minItems": 1},
            "render_request": render,
            "content": text,
        },
        "required": ["report_text", "blocks", "render_request", "content"],
        "additionalProperties": False,
    }


def _validate_schema(value: Any, schema: Dict[str, Any], path: str = "") -> Optional[str]:
    expected_type = schema.get("type")
    type_matches = {
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "boolean": lambda item: isinstance(item, bool),
    }
    if expected_type in type_matches and not type_matches[expected_type](value):
        return f"Publication schema validation failed at {path or '<root>'}: expected {expected_type}."
    if "enum" in schema and value not in schema["enum"]:
        return f"Publication schema validation failed at {path or '<root>'}: unsupported value."

    if expected_type == "object":
        required = set(schema.get("required") or [])
        missing = sorted(required.difference(value))
        if missing:
            return (
                f"Publication schema validation failed at {path or '<root>'}: missing "
                + ", ".join(missing)
                + "."
            )
        properties = schema.get("properties") or {}
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value).difference(properties))
            if extra:
                return (
                    f"Publication schema validation failed at {path or '<root>'}: unsupported "
                    + ", ".join(extra)
                    + "."
                )
        for key, child_schema in properties.items():
            if key in value:
                child_path = f"{path}.{key}" if path else key
                error = _validate_schema(value[key], child_schema, child_path)
                if error:
                    return error

    if expected_type == "array":
        if len(value) < int(schema.get("minItems") or 0):
            return f"Publication schema validation failed at {path}: too few items."
        max_items = schema.get("maxItems")
        if max_items is not None and len(value) > int(max_items):
            return f"Publication schema validation failed at {path}: too many items."
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                error = _validate_schema(item, item_schema, f"{path}.{index}")
                if error:
                    return error

    if expected_type == "integer":
        if "minimum" in schema and value < schema["minimum"]:
            return f"Publication schema validation failed at {path}: below minimum."
        if "maximum" in schema and value > schema["maximum"]:
            return f"Publication schema validation failed at {path}: above maximum."
    return None


def validate_progress_publication(payload: Dict[str, Any]) -> Optional[str]:
    schema = publication_schema()
    render_fields = schema["properties"]["render_request"]["properties"]
    misplaced = sorted(set(payload).intersection(render_fields))
    if misplaced:
        return (
            "Publication schema validation failed at <root>: misplaced rendering fields: "
            + ", ".join(misplaced)
            + ". Move these fields inside render_request ("
            + ", ".join(f"render_request.{field}" for field in misplaced)
            + ") and remove the top-level copies. Only report_text, blocks, "
            "render_request, and content are allowed at the top level. "
            "This is a field-location error, not a value error; "
            "render_request.height must be an integer from 240 to 720."
        )
    error = _validate_schema(payload, schema)
    if error:
        return error
    if not payload["report_text"].strip():
        return "report_text must contain the complete L2 report."
    for order, block in enumerate(payload["blocks"], 1):
        if block["order"] != order:
            return "blocks must be ordered consecutively from 1."
        if not block["content"].strip():
            return "Every block must contain report content."
    return validate_generated_widget_request(
        payload["render_request"],
        callback_names=(),
    )
