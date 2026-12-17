import importlib.util
from pathlib import Path

import pytest


def _load_figure_fonts():
    pytest.importorskip("matplotlib")
    root = Path(__file__).resolve().parents[1]
    path = root / "skills" / "auto-research" / "scripts" / "figure_fonts.py"
    spec = importlib.util.spec_from_file_location("figure_fonts", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_configure_matplotlib_cjk_selects_font_or_explains_failure():
    figure_fonts = _load_figure_fonts()

    try:
        family = figure_fonts.configure_matplotlib_cjk()
    except RuntimeError as exc:
        assert "No CJK-capable font found" in str(exc)
    else:
        assert family
