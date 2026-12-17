"""Best-effort, incremental transcripts for stage reviews."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger


class ReviewLog:
    """One JSONL per review; close each append so readers see it immediately."""

    def __init__(self, *, workspace: str | None, stage: str, enabled: bool,
                 log_dir: str | None = None):
        self.review_id = uuid4().hex
        self.path: Path | None = None
        if not enabled:
            return
        base = Path(log_dir or os.environ.get("COPANION_LOG_DIR", "/tmp"))
        stage_slug = re.sub(r"[^\w.-]+", "_", stage)[:80] or "stage"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        try:
            directory = base / "agent-logs" / "reviews"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{stamp}_{stage_slug}_{self.review_id}.jsonl"
            # Review transcripts may contain private workspace contents.
            with path.open("x", encoding="utf-8"):
                path.chmod(0o600)
            self.path = path
            self.write("review_started", stage=stage, workspace=workspace)
            logger.info(f"Stage review log: {path}")
        except Exception as exc:
            logger.warning(f"Cannot create stage review log: {exc}")

    def write(self, event: str, **payload: Any) -> None:
        if self.path is None:
            return
        try:
            record = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "review_id": self.review_id,
                "event": event,
                **payload,
            }
            line = json.dumps(record, ensure_ascii=False, default=str)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
        except Exception as exc:
            logger.warning(f"Cannot append stage review log {self.path}: {exc}")
            self.path = None
