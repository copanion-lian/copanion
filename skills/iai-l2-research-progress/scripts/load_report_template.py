"""Expose the preserved overview template to the read-only progress sidecar."""

from pathlib import Path

if __name__ == "__main__":
    print(
        (Path(__file__).resolve().parents[1] / "templates/progress-report.template.md")
        .read_text(encoding="utf-8"),
        end="",
    )
