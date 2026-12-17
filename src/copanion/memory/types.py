"""Memory type definitions and data classes."""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional


class MemoryType(str, Enum):
    """Types of memory in the vector store.

    Note: the "experience" tier (procedural / how-to lessons, heuristics,
    anti-patterns) is NOT a MemoryType. It lives in its own file-based
    ExperienceStore (see ``memory/experience/``) with its own types and
    Chroma collection. This enum only discriminates vector-store collections.
    """

    EPISODIC = "episodic"  # Past experiences/conversations
    SEMANTIC = "semantic"  # Learned facts and insights
    WORKING = "working"  # Current session context
    CHUNK = "chunk"  # Chunk of a longer memory (for RAG-style retrieval)
    RELATIONSHIP = "relationship"  # Facts about the user and companion relationship


class ImportanceLevel(str, Enum):
    """Importance levels for memories."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass
class MemoryEntry:
    """Base class for a memory entry."""

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    content: str = ""
    memory_type: MemoryType = MemoryType.EPISODIC
    importance: float = 0.5  # 0.0 to 1.0
    created_at: datetime = field(default_factory=datetime.now)
    last_accessed: datetime = field(default_factory=datetime.now)
    access_count: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)
    tags: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "id": self.id,
            "content": self.content,
            "memory_type": self.memory_type.value,
            "importance": self.importance,
            "created_at": self.created_at.isoformat(),
            "last_accessed": self.last_accessed.isoformat(),
            "access_count": self.access_count,
            "metadata": self.metadata,
            "tags": self.tags,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MemoryEntry":
        """Create from dictionary."""
        return cls(
            id=data.get("id", str(uuid.uuid4())),
            content=data.get("content", ""),
            memory_type=MemoryType(data.get("memory_type", "episodic")),
            importance=data.get("importance", 0.5),
            created_at=datetime.fromisoformat(data["created_at"]) if "created_at" in data else datetime.now(),
            last_accessed=datetime.fromisoformat(data["last_accessed"]) if "last_accessed" in data else datetime.now(),
            access_count=data.get("access_count", 0),
            metadata=data.get("metadata", {}),
            tags=data.get("tags", []),
        )


@dataclass
class EpisodicMemory(MemoryEntry):
    """Memory of a specific experience/episode."""

    task: str = ""
    actions: List[str] = field(default_factory=list)
    outcome: str = ""
    success: bool = True
    user_feedback: Optional[str] = None
    duration_seconds: float = 0.0
    tool_calls_count: int = 0

    def __post_init__(self):
        self.memory_type = MemoryType.EPISODIC

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        base = super().to_dict()
        base.update({
            "task": self.task,
            "actions": self.actions,
            "outcome": self.outcome,
            "success": self.success,
            "user_feedback": self.user_feedback,
            "duration_seconds": self.duration_seconds,
            "tool_calls_count": self.tool_calls_count,
        })
        return base

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EpisodicMemory":
        """Create from dictionary."""
        return cls(
            id=data.get("id", str(uuid.uuid4())),
            content=data.get("content", ""),
            importance=data.get("importance", 0.5),
            created_at=datetime.fromisoformat(data["created_at"]) if "created_at" in data else datetime.now(),
            last_accessed=datetime.fromisoformat(data["last_accessed"]) if "last_accessed" in data else datetime.now(),
            access_count=data.get("access_count", 0),
            metadata=data.get("metadata", {}),
            tags=data.get("tags", []),
            task=data.get("task", ""),
            actions=data.get("actions", []),
            outcome=data.get("outcome", ""),
            success=data.get("success", True),
            user_feedback=data.get("user_feedback"),
            duration_seconds=data.get("duration_seconds", 0.0),
            tool_calls_count=data.get("tool_calls_count", 0),
        )


@dataclass
class SemanticMemory(MemoryEntry):
    """Abstract knowledge or insight learned from experiences."""

    source_episode_ids: List[str] = field(default_factory=list)
    category: str = "general"  # e.g., "tool_usage", "user_preference", "strategy"
    confidence: float = 0.8  # How confident we are in this insight

    def __post_init__(self):
        self.memory_type = MemoryType.SEMANTIC

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        base = super().to_dict()
        base.update({
            "source_episode_ids": self.source_episode_ids,
            "category": self.category,
            "confidence": self.confidence,
        })
        return base

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SemanticMemory":
        """Create from dictionary."""
        return cls(
            id=data.get("id", str(uuid.uuid4())),
            content=data.get("content", ""),
            importance=data.get("importance", 0.5),
            created_at=datetime.fromisoformat(data["created_at"]) if "created_at" in data else datetime.now(),
            last_accessed=datetime.fromisoformat(data["last_accessed"]) if "last_accessed" in data else datetime.now(),
            access_count=data.get("access_count", 0),
            metadata=data.get("metadata", {}),
            tags=data.get("tags", []),
            source_episode_ids=data.get("source_episode_ids", []),
            category=data.get("category", "general"),
            confidence=data.get("confidence", 0.8),
        )


@dataclass
class MemoryChunk(MemoryEntry):
    """A chunk of a longer memory for fine-grained retrieval.
    
    This enables RAG-style retrieval where long outcomes are chunked
    and each chunk has its own embedding for precise semantic search.
    """

    parent_id: str = ""  # ID of the parent EpisodicMemory
    parent_task: str = ""  # The task from the parent episode
    chunk_index: int = 0  # Position of this chunk in the original content
    total_chunks: int = 1  # Total number of chunks from the parent
    parent_success: bool = True  # Whether the parent episode was successful

    def __post_init__(self):
        self.memory_type = MemoryType.CHUNK

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        base = super().to_dict()
        base.update({
            "parent_id": self.parent_id,
            "parent_task": self.parent_task,
            "chunk_index": self.chunk_index,
            "total_chunks": self.total_chunks,
            "parent_success": self.parent_success,
        })
        return base

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MemoryChunk":
        """Create from dictionary."""
        return cls(
            id=data.get("id", str(uuid.uuid4())),
            content=data.get("content", ""),
            importance=data.get("importance", 0.5),
            created_at=datetime.fromisoformat(data["created_at"]) if "created_at" in data else datetime.now(),
            last_accessed=datetime.fromisoformat(data["last_accessed"]) if "last_accessed" in data else datetime.now(),
            access_count=data.get("access_count", 0),
            metadata=data.get("metadata", {}),
            tags=data.get("tags", []),
            parent_id=data.get("parent_id", ""),
            parent_task=data.get("parent_task", ""),
            chunk_index=data.get("chunk_index", 0),
            total_chunks=data.get("total_chunks", 1),
            parent_success=data.get("parent_success", True),
        )


@dataclass
class RelationshipMemory(MemoryEntry):
    """A fact about the user or the companion relationship.

    Stored in its own ChromaDB collection and retrieved to provide
    companion-aware context alongside standard episodic memory.
    """

    # life_event | person | interest | value | emotion | milestone | observation
    category: str = ""
    # 0.0–1.0; drives retrieval priority over recency
    emotional_weight: float = 0.5
    # Sensitive facts are excluded from the compact soul summary
    is_sensitive: bool = False
    # True = user explicitly stated it; False = agent inferred it
    verified: bool = True
    # Archetype slug of the active persona when this was stored
    persona_at_time: str = ""

    def __post_init__(self):
        self.memory_type = MemoryType.RELATIONSHIP

    def to_dict(self) -> Dict[str, Any]:
        base = super().to_dict()
        base.update({
            "category": self.category,
            "emotional_weight": self.emotional_weight,
            "is_sensitive": self.is_sensitive,
            "verified": self.verified,
            "persona_at_time": self.persona_at_time,
        })
        return base

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RelationshipMemory":
        return cls(
            id=data.get("id", str(uuid.uuid4())),
            content=data.get("content", ""),
            importance=data.get("importance", 0.5),
            created_at=datetime.fromisoformat(data["created_at"]) if "created_at" in data else datetime.now(),
            last_accessed=datetime.fromisoformat(data["last_accessed"]) if "last_accessed" in data else datetime.now(),
            access_count=data.get("access_count", 0),
            metadata=data.get("metadata", {}),
            tags=data.get("tags", []),
            category=data.get("category", ""),
            emotional_weight=data.get("emotional_weight", 0.5),
            is_sensitive=data.get("is_sensitive", False),
            verified=data.get("verified", True),
            persona_at_time=data.get("persona_at_time", ""),
        )


@dataclass
class RetrievedMemory:
    """A memory entry with its retrieval score."""

    memory: MemoryEntry
    similarity_score: float
    recency_score: float
    importance_score: float
    final_score: float

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "memory": self.memory.to_dict(),
            "similarity_score": self.similarity_score,
            "recency_score": self.recency_score,
            "importance_score": self.importance_score,
            "final_score": self.final_score,
        }


@dataclass
class MemoryStats:
    """Statistics about the memory system."""

    total_episodic: int = 0
    total_semantic: int = 0
    oldest_memory: Optional[datetime] = None
    newest_memory: Optional[datetime] = None
    avg_importance: float = 0.0
    storage_size_bytes: int = 0
