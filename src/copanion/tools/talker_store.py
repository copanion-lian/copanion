"""Talker database — a Chroma-backed store for ACE Talk speaker candidates.

This is a *standalone* collection that reuses the existing ChromaDB client and
persist directory (so it lives alongside the agent's memory without interfering
with it). It is **metadata-first**: every read/stat is a metadata ``where``
filter via ``collection.get`` and never needs query embeddings, so the Talker
DB works even when no embedding credentials are configured.

Records are deduplicated on a stable ``norm_id`` (Google Scholar id when known,
otherwise ``name@affiliation``) and written with ``upsert`` so re-discovering a
person updates the existing row instead of creating a duplicate.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from loguru import logger

try:  # chromadb is a hard dependency of the memory system; guard for safety.
    import chromadb
    from chromadb.config import Settings as ChromaSettings
except ImportError:  # pragma: no cover
    chromadb = None
    ChromaSettings = None


TALKER_COLLECTION = "talker_candidates"

# The Talker DB is metadata-first and never performs vector search, so every
# record gets the same constant (non-zero) placeholder vector. A non-zero norm
# keeps cosine-space HNSW happy and avoids any embedding-credential dependency.
_PLACEHOLDER_EMBEDDING: List[float] = [1.0]


class TalkerStatus(str, Enum):
    """Lifecycle state of a candidate. Single enum (per design decision)."""

    NEW = "new"
    SHORTLISTED = "shortlisted"
    CONTACTED_NO_REPLY = "contacted_no_reply"
    CONTACTED_DECLINED = "contacted_declined"
    ACCEPTED = "accepted"
    GAVE_TALK = "gave_talk"

    @classmethod
    def values(cls) -> List[str]:
        return [s.value for s in cls]


# Statuses that should NOT be surfaced again as fresh recommendations.
INELIGIBLE_FOR_RECOMMENDATION = {
    TalkerStatus.GAVE_TALK.value,
    TalkerStatus.ACCEPTED.value,
    TalkerStatus.CONTACTED_DECLINED.value,
    TalkerStatus.CONTACTED_NO_REPLY.value,
}


def _slug(text: str) -> str:
    text = (text or "").strip().lower()
    text = re.sub(r"https?://", "", text)
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def make_norm_id(name: str = "", affiliation: str = "", scholar_url: str = "") -> str:
    """Stable dedup key: Scholar id first, else ``name@affiliation``."""
    if scholar_url:
        m = re.search(r"user=([A-Za-z0-9_-]+)", scholar_url)
        if m:
            return f"scholar-{m.group(1)}"
        return f"scholar-{_slug(scholar_url)}"
    base = f"{_slug(name)}@{_slug(affiliation)}" if affiliation else _slug(name)
    return base or "unknown"


@dataclass
class TalkerCandidate:
    """One ACE Talk speaker candidate (historical or newly discovered)."""

    name: str = ""
    affiliation: str = ""
    university: str = ""
    country: str = ""
    region: str = ""
    research_areas: List[str] = field(default_factory=list)
    status: str = TalkerStatus.NEW.value
    talk_title: str = ""
    series: str = ""
    scholar_url: str = ""
    homepage: str = ""
    dblp: str = ""
    email: str = ""
    citations: Optional[int] = None
    h_index: Optional[int] = None
    i10_index: Optional[int] = None
    career_stage: str = ""
    ace_fit_score: Optional[float] = None
    dimension_scores: Dict[str, Any] = field(default_factory=dict)
    source: str = "discovery"
    relevance_note: str = ""
    found_at: str = ""
    updated_at: str = ""
    last_recommended_at: str = ""
    norm_id: str = ""

    def ensure_id(self) -> str:
        if not self.norm_id:
            self.norm_id = make_norm_id(self.name, self.affiliation, self.scholar_url)
        return self.norm_id

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "TalkerCandidate":
        known = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in (d or {}).items() if k in known})


class TalkerStore:
    """Metadata-first Chroma collection for ACE Talk speaker candidates."""

    def __init__(
        self,
        persist_directory: Optional[str] = None,
        client: Optional[Any] = None,
        embedder: Optional[Any] = None,
        metadata_max_length: int = 500,
    ):
        """Create or open the Talker DB.

        Args:
            persist_directory: ChromaDB persistence dir. Used to locate the
                persona file and, when ``client`` is not given, to create a
                client. Reuse the agent's ``memory_persist_directory``.
            client: An existing ``chromadb`` client to reuse (preferred — avoids
                a second SQLite handle on the same directory).
            embedder: Optional embedder (unused today; the store is
                metadata-first, kept for a future semantic upgrade).
            metadata_max_length: Truncation for long metadata string fields.
        """
        if chromadb is None:  # pragma: no cover
            raise ImportError("chromadb package is required. Install with: pip install chromadb")

        self.metadata_max_length = metadata_max_length
        self.embedder = embedder
        self.persist_directory = persist_directory or "./memory_store"

        if client is not None:
            self.client = client
        else:
            os.makedirs(self.persist_directory, exist_ok=True)
            self.client = chromadb.PersistentClient(
                path=self.persist_directory,
                settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
            )

        # Reuse the memory system's no-op embedding function so ChromaDB does
        # not try to download a default ONNX model.
        from copanion.memory.store import NoOpEmbeddingFunction

        self._collection = self.client.get_or_create_collection(
            name=TALKER_COLLECTION,
            metadata={"hnsw:space": "cosine"},
            embedding_function=NoOpEmbeddingFunction(),
        )
        logger.info(f"TalkerStore ready (collection={TALKER_COLLECTION}, dir={self.persist_directory})")

    # ── persona artifact ────────────────────────────────────────────────
    @property
    def persona_path(self) -> str:
        return os.path.join(self.persist_directory, "ace_talk", "speaker_persona.json")

    def save_persona(self, persona: Dict[str, Any]) -> str:
        os.makedirs(os.path.dirname(self.persona_path), exist_ok=True)
        with open(self.persona_path, "w", encoding="utf-8") as f:
            json.dump(persona, f, ensure_ascii=False, indent=2)
        return self.persona_path

    def load_persona(self) -> Optional[Dict[str, Any]]:
        try:
            with open(self.persona_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except Exception as e:  # pragma: no cover
            logger.warning(f"Failed to read persona: {e}")
            return None

    # ── metadata helpers ────────────────────────────────────────────────
    def _to_metadata(self, c: TalkerCandidate) -> Dict[str, Any]:
        """Flatten a candidate to ChromaDB-safe metadata (scalars only)."""
        meta: Dict[str, Any] = {
            "name": (c.name or "")[: self.metadata_max_length],
            "affiliation": (c.affiliation or "")[: self.metadata_max_length],
            "university": (c.university or "")[: self.metadata_max_length],
            "country": c.country or "",
            "region": c.region or "",
            "status": c.status or TalkerStatus.NEW.value,
            "series": c.series or "",
            "career_stage": c.career_stage or "",
            "source": c.source or "",
            "scholar_url": c.scholar_url or "",
            "homepage": c.homepage or "",
            "research_areas": json.dumps(c.research_areas or [], ensure_ascii=False),
            "found_at": c.found_at or "",
            "updated_at": c.updated_at or "",
        }
        if c.ace_fit_score is not None:
            meta["ace_fit_score"] = float(c.ace_fit_score)
        if c.citations is not None:
            meta["citations"] = int(c.citations)
        if c.h_index is not None:
            meta["h_index"] = int(c.h_index)
        if c.i10_index is not None:
            meta["i10_index"] = int(c.i10_index)
        # ChromaDB rejects None metadata values; drop any that slipped through.
        return {k: v for k, v in meta.items() if v is not None}

    @staticmethod
    def _build_where(filters: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Turn a simple ``{field: value}`` dict into a ChromaDB where clause.

        Pass-through if the caller already supplied operator syntax
        (a key starting with ``$``). ``None``/empty values are ignored.
        """
        if not filters:
            return None
        if any(str(k).startswith("$") for k in filters):
            return filters
        conds: List[Dict[str, Any]] = []
        for k, v in filters.items():
            if v is None or v == "":
                continue
            conds.append({k: v})
        if not conds:
            return None
        if len(conds) == 1:
            return conds[0]
        return {"$and": conds}

    # ── CRUD / query ────────────────────────────────────────────────────
    async def upsert(self, candidate: TalkerCandidate) -> str:
        cid = candidate.ensure_id()
        now = datetime.now(timezone.utc).isoformat()
        if not candidate.found_at:
            candidate.found_at = now
        candidate.updated_at = now
        meta = self._to_metadata(candidate)
        doc = json.dumps(candidate.to_dict(), ensure_ascii=False)
        self._collection.upsert(
            ids=[cid],
            embeddings=[_PLACEHOLDER_EMBEDDING],
            documents=[doc],
            metadatas=[meta],
        )
        return cid

    async def get(self, norm_id: str) -> Optional[TalkerCandidate]:
        res = self._collection.get(ids=[norm_id], include=["documents"])
        docs = res.get("documents") or []
        if not docs:
            return None
        try:
            return TalkerCandidate.from_dict(json.loads(docs[0]))
        except Exception:
            return None

    async def find_by_name(self, name: str) -> List[TalkerCandidate]:
        return await self.query({"name": name}, limit=10)

    async def query(
        self,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 200,
    ) -> List[TalkerCandidate]:
        where = self._build_where(filters)
        res = self._collection.get(where=where, include=["documents"], limit=limit)
        out: List[TalkerCandidate] = []
        for d in res.get("documents") or []:
            try:
                out.append(TalkerCandidate.from_dict(json.loads(d)))
            except Exception:
                continue
        return out

    async def count(self, filters: Optional[Dict[str, Any]] = None) -> int:
        where = self._build_where(filters)
        if where is None:
            return self._collection.count()
        try:
            return self._collection.count(where=where)  # type: ignore[call-arg]
        except TypeError:
            pass
        res = self._collection.get(where=where, include=["metadatas"])
        return len(res.get("ids") or [])

    async def group_count(
        self,
        field_name: str,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 5000,
    ) -> Dict[str, int]:
        """Tally records by a metadata field (for QA distributions)."""
        where = self._build_where(filters)
        res = self._collection.get(where=where, include=["metadatas"], limit=limit)
        tally: Dict[str, int] = {}
        for meta in res.get("metadatas") or []:
            key = str((meta or {}).get(field_name, "") or "Unknown")
            tally[key] = tally.get(key, 0) + 1
        return dict(sorted(tally.items(), key=lambda kv: kv[1], reverse=True))

    async def update_status(self, id_or_name: str, status: str) -> bool:
        if status not in TalkerStatus.values():
            raise ValueError(
                f"Invalid status '{status}'. Must be one of {TalkerStatus.values()}"
            )
        candidate = await self.get(id_or_name)
        if candidate is None:
            matches = await self.find_by_name(id_or_name)
            if len(matches) == 1:
                candidate = matches[0]
            elif len(matches) > 1:
                raise ValueError(
                    f"Ambiguous: {len(matches)} candidates named '{id_or_name}'. "
                    f"Pass the norm_id instead."
                )
        if candidate is None:
            return False
        candidate.status = status
        await self.upsert(candidate)
        return True

    async def all(self, limit: int = 10000) -> List[TalkerCandidate]:
        return await self.query(None, limit=limit)
