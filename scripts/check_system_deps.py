#!/usr/bin/env python3
"""Backward-compatible wrapper for the installed dependency checker."""

from copanion.system_deps import main

if __name__ == "__main__":
    raise SystemExit(main())
