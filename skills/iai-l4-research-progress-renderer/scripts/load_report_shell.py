"""Print shell design references and the body example; Python owns final assembly."""
import json
from pathlib import Path


if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    sources = {ext: (root / f"report-shell.{ext}").read_text(encoding="utf-8")
               for ext in ("html", "css", "js")}
    sources["content_block_example"] = (root / "content-block.example.html").read_text(encoding="utf-8")
    print(json.dumps(sources, ensure_ascii=False, separators=(",", ":")))
