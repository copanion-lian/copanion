"""Print the content-free steering shell for L4 rendering."""
import json
from pathlib import Path


def load_template():
    root = Path(__file__).resolve().parents[1] / "templates"
    sources = {ext: (root / f"steering-shell.{ext}").read_text(encoding="utf-8")
               for ext in ("html", "css", "js")}
    report_css = root.parents[1] / "iai-l4-research-progress-renderer/scripts/report-shell.css"
    sources["css"] = report_css.read_text(encoding="utf-8") + "\n" + sources["css"]
    sources["js"] += "\n" + (root / "paper-review.js").read_text(encoding="utf-8")
    sources["js"] += "\n" + (root / "form-controls.js").read_text(encoding="utf-8")
    return sources


if __name__ == "__main__":
    print(json.dumps(load_template(), ensure_ascii=False))
