"""Expose the preserved presentation template without live-workspace access."""

from pathlib import Path

if __name__ == "__main__":
    print(
        (Path(__file__).resolve().parents[1] / "templates/presentation-design.template.json")
        .read_text(encoding="utf-8"),
        end="",
    )
