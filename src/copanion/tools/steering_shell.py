"""Host-owned shell for model-authored steering content."""
from html.parser import HTMLParser
import json
from pathlib import Path
import re

TEXT_FIELDS = (
    "content_title", "feedback_title", "feedback_label", "feedback_placeholder",
    "submit_label", "dismiss_label",
)


class _ContentParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if (tag in {"html", "head", "body", "form", "footer", "style", "script"}
                or attrs.get("id", "").startswith("iai-steering-")):
            raise ValueError("Submit only middle content; the host supplies the steering form, header and footer.")
        if "style" in attrs:
            raise ValueError("Put content styles in css, not inline style attributes.")
        if tag == "button" and attrs.get("type", "submit") != "button":
            raise ValueError("Content buttons must use type=button; the host supplies Submit.")
        if tag not in {"input", "br", "hr", "img", "wbr", "source", "area", "col", "embed", "param", "track"}:
            self.depth += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in {"input", "br", "hr", "img", "wbr", "source", "area", "col", "embed", "param", "track"}:
            self.depth -= 1

    def handle_endtag(self, tag):
        self.depth -= 1
        if self.depth < 0:
            raise ValueError("Content HTML must not close the host's wrapper.")


def validate_content(request):
    try:
        parser = _ContentParser()
        parser.feed(request["html"])
        if parser.depth:
            return "Content HTML must have balanced tags."
    except ValueError as exc:
        return str(exc)
    # Keep generated CSS inside the host's @scope. Strings/comments may contain braces.
    css = re.sub(r'/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', "", request["css"], flags=re.S)
    depth = 0
    for char in css:
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                return "Content CSS must not close the host scope."
    if depth:
        return "Content CSS must have balanced braces."
    if re.search(r"@(?:import|namespace|property|font-face|page|keyframes|layer)\b", css, re.I):
        return "Global CSS directives are not supported in steering content."
    return None


def load_shell():
    skills = Path(__file__).resolve().parents[3] / "skills"
    root = skills / "iai-l4-auto-research-steering-renderer/templates"
    return {
        "html": (root / "steering-shell.html").read_text(encoding="utf-8"),
        "css": (skills / "iai-l4-research-progress-renderer/scripts/report-shell.css").read_text(encoding="utf-8")
        + "\n" + (root / "steering-shell.css").read_text(encoding="utf-8"),
        "js": (root / "steering-shell.js").read_text(encoding="utf-8")
        + "\n" + (root / "paper-review.js").read_text(encoding="utf-8")
        + "\n" + (root / "form-controls.js").read_text(encoding="utf-8"),
    }


def compose_steering_shell(request):
    error = validate_content(request)
    if error:
        raise ValueError(error)
    shell = load_shell()
    text = json.dumps(request.get("text", {}), ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return {
        **request,
        "render_mode": "generated",
        "height": request.get("height", 420),
        "html": shell["html"].replace(
            "<!-- Replace this comment with task-specific field groups or paper rows. -->",
            request["html"], 1,
        ),
        "css": shell["css"] + "\n@scope (#iai-steering-fields) {\n" + request["css"] + "\n}",
        "js": "window.steeringText = " + text + ";\n" + shell["js"]
        + "\n;(() => {\n" + request["js"] + "\n})();",
    }
