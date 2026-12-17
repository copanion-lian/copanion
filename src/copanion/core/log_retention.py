"""Retention policy for task history logs.

Each completed task writes a ``<base>/agent-logs/<YYYY-MM-DD>/task_*.json``
via ``Context.save_full_history_to_log``. Without pruning, a busy host
accumulates tens of gigabytes of JSON per month. This module deletes
date directories older than a configurable age (default 30 days) on
agent startup, gated by a daily marker so repeated bootstraps in the
same day don't re-scan.

Deletion is whole-directory (one day at a time). Partial-day pruning
is intentionally out of scope — the directory structure makes per-day
a natural boundary.
"""

from __future__ import annotations

import os
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from loguru import logger


_MARKER_FILENAME = ".retention_last_run"


def prune_agent_logs(
    base_dir: Path | str,
    retain_days: int = 30,
    *,
    today: Optional[date] = None,
) -> int:
    """Delete ``agent-logs/<YYYY-MM-DD>/`` directories older than
    ``retain_days`` days.

    Args:
        base_dir: ``FILE_BASE_PATH`` — the parent of ``agent-logs/``.
        retain_days: Keep directories whose date is within the last
            ``retain_days`` days (inclusive of today). Default 30.
        today: Override of "now" for deterministic testing. Defaults
            to ``date.today()``.

    Returns:
        Number of date directories actually deleted. ``0`` when the
        marker says we already ran today, when the logs dir doesn't
        exist, or when everything on disk is within the window.
    """
    base = Path(base_dir)
    agent_logs = base / "agent-logs"
    if not agent_logs.is_dir():
        return 0

    today = today or date.today()
    marker = agent_logs / _MARKER_FILENAME
    if _already_ran_today(marker, today):
        return 0

    cutoff = today - timedelta(days=retain_days)
    deleted = 0
    for entry in agent_logs.iterdir():
        if not entry.is_dir():
            continue
        entry_date = _parse_date_dir(entry.name)
        if entry_date is None:
            continue
        if entry_date < cutoff:
            try:
                shutil.rmtree(entry)
                deleted += 1
            except OSError as e:
                logger.warning(f"Failed to prune {entry}: {e}")

    if deleted:
        logger.info(
            f"Pruned {deleted} agent-logs date directory/ies older than "
            f"{retain_days} days (cutoff={cutoff.isoformat()})"
        )

    # Touch the marker so we skip the scan on the next bootstrap in the
    # same day. This is cheap but important for hosts that spawn
    # agent processes many times per minute.
    try:
        marker.write_text(today.isoformat(), encoding="utf-8")
    except OSError:
        pass

    return deleted


def _parse_date_dir(name: str) -> Optional[date]:
    """Return the date encoded in ``YYYY-MM-DD`` directory names,
    or ``None`` for anything else (so non-conforming directories and
    the ``.retention_last_run`` marker are safely ignored)."""
    try:
        return datetime.strptime(name, "%Y-%m-%d").date()
    except ValueError:
        return None


def _already_ran_today(marker: Path, today: date) -> bool:
    if not marker.is_file():
        return False
    try:
        return marker.read_text(encoding="utf-8").strip() == today.isoformat()
    except OSError:
        return False
