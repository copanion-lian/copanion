"""Data types for the Experience (Procedural Memory) system."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional


@dataclass
class ExperienceEntry:
    """Full experience record: metadata + content."""

    name: str
    description: str
    tags: List[str]
    content: str  # full .md file content
    file_path: str
    created_at: datetime = field(default_factory=datetime.utcnow)
    updated_at: datetime = field(default_factory=datetime.utcnow)
    last_used_at: Optional[datetime] = None
    use_count: int = 0
    version: int = 1
    content_hash: str = ""
    # How many times this lesson has been *re-learned* (merged in from a
    # later, similar extraction). A reinforcement signal distinct from
    # ``use_count`` (retrieval) and ``version`` (any edit). Drives the
    # experience→skill promotion gate.
    reinforcement_count: int = 0


@dataclass
class ExperienceMatch:
    """Search result: metadata + similarity score (no content loaded)."""

    name: str
    description: str
    tags: List[str]
    file_path: str
    similarity: float
    use_count: int = 0
    last_used_at: Optional[datetime] = None


@dataclass
class ExperienceMetadata:
    """Lightweight metadata-only view for listing."""

    name: str
    description: str
    tags: List[str]
    file_path: str
    created_at: datetime = field(default_factory=datetime.utcnow)
    updated_at: datetime = field(default_factory=datetime.utcnow)
    last_used_at: Optional[datetime] = None
    use_count: int = 0
    version: int = 1
    reinforcement_count: int = 0


@dataclass
class SyncReport:
    """Result of sync_from_disk()."""

    added: List[str] = field(default_factory=list)
    updated: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


@dataclass
class UpdateReport:
    """Result of an experience update run."""

    sync: SyncReport = field(default_factory=SyncReport)
    extracted: List[str] = field(default_factory=list)  # new experiences created
    merged: List[str] = field(default_factory=list)  # existing experiences updated
    logs_processed: int = 0
    logs_skipped: int = 0
    errors: List[str] = field(default_factory=list)


@dataclass
class PromotionReport:
    """Result of a SkillPromoter run (experience → candidate skill)."""

    # Experiences that passed the repeat/stable gate and were considered.
    considered: List[str] = field(default_factory=list)
    # Experiences promoted to a candidate skill this run (experience names).
    promoted: List[str] = field(default_factory=list)
    # Candidate skill slugs written to the candidates dir.
    candidate_skills: List[str] = field(default_factory=list)
    # Experiences the LLM judged not operationalizable (kept as experiences).
    rejected: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
