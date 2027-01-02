"""Where frontend/, skills/, companions/ and scripts/demo/ are.

They stand beside src/ in a source checkout, and in _assets/ once installed
from a package (see the force-include table in pyproject.toml).
"""
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent
_BUNDLED = _PACKAGE / "_assets"
ASSETS = _BUNDLED if _BUNDLED.is_dir() else _PACKAGE.parents[1]
