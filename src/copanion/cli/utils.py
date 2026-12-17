"""CLI utility helpers."""

import sys


def detect_tty() -> bool:
    """Return True when stdout is connected to an interactive terminal."""
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
