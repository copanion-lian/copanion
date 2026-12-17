"""Memory system for Copanion.

This module provides human-like memory capabilities including:
- Episodic Memory: Past experiences and conversations
- Semantic Memory: Learned facts and insights
- Working Memory: Recent conversation history (loaded on startup)
- Temporal Awareness: Query by time (yesterday, last week, etc.)

Procedural memory (reusable how-to lessons) lives in the separate Experience
subsystem (``copanion.memory.experience``), not in ``ChromaMemoryStore``.

Key components:
- MemoryManager: Main orchestrator for all memory operations
- ChromaMemoryStore: Vector storage with ChromaDB (SQLite persistence)
- OpenAIEmbedder: Embedding generation using OpenAI
- MemoryReflector: Converts experiences into insights
- TextChunker: Smart text chunking for long content
- TemporalQueryParser: Parse natural language time expressions
"""

from copanion.memory.chunker import TextChunker, TextChunk, summarize_for_memory
from copanion.memory.embedder import OpenAIEmbedder
from copanion.memory.manager import MemoryManager, count_tokens, truncate_to_tokens
from copanion.memory.reflection import MemoryReflector, ReflectionScheduler
from copanion.memory.store import ChromaMemoryStore
from copanion.memory.temporal import TemporalQueryParser, TimeRange, filter_by_time_range
from copanion.memory.types import (
    EpisodicMemory,
    ImportanceLevel,
    MemoryChunk,
    MemoryEntry,
    MemoryStats,
    MemoryType,
    RetrievedMemory,
    SemanticMemory,
)

__all__ = [
    # Main manager
    "MemoryManager",
    # Token counting
    "count_tokens",
    "truncate_to_tokens",
    # Components
    "ChromaMemoryStore",
    "OpenAIEmbedder",
    "MemoryReflector",
    "ReflectionScheduler",
    # Chunking
    "TextChunker",
    "TextChunk",
    "summarize_for_memory",
    # Temporal
    "TemporalQueryParser",
    "TimeRange",
    "filter_by_time_range",
    # Types
    "MemoryEntry",
    "EpisodicMemory",
    "SemanticMemory",
    "MemoryChunk",
    "RetrievedMemory",
    "MemoryType",
    "ImportanceLevel",
    "MemoryStats",
]
