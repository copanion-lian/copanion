# Memory System

The Copanion features a multi-layered memory system that enables long-term context retention and skill evolution across interactions. This document describes the memory architecture, components, and configuration options.

## Overview

The memory system includes:

- **Episodic Memory**: Past experiences and interactions
- **Semantic Memory**: Learned facts and insights extracted from episodes
- **Experience Memory**: Learned patterns and procedural knowledge that trigger future skill updates
- **Working Memory**: Recent conversation history for immediate context

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                        MemoryManager                            │
│                    (Central Orchestrator)                       │
├─────────────────────────────────────────────────────────────────┤
│                         Core Components                         │
│  ┌─────────────────┐  ┌─────────────────┐  ┌─────────────────┐  │
│  │   OpenAI        │  │  ChromaMemory   │  │    Memory       │  │
│  │   Embedder      │  │     Store       │  │   Reflector     │  │
│  │                 │  │                 │  │                 │  │
│  │ text-embedding  │  │ Vector DB with  │  │ Extracts        │  │
│  │ -3-small        │  │ SQLite persist  │  │ insights from   │  │
│  │ (1536 dims)     │  │                 │  │ episodes        │  │
│  └─────────────────┘  └─────────────────┘  └─────────────────┘  │
│                                                                 │
├─────────────────────────────────────────────────────────────────┤
│          Long-Term Memory (Persisted in ChromaDB)               │
│  ┌────────────────────────────┐ ┌──────────┐ ┌───────────────┐  │
│  │     Episodic Memory        │ │ Semantic │ │  Experience   │  │
│  │  (Past interactions)       │ │  Memory  │ │    Memory     │  │
│  │                            │ │ (Facts,  │ │  (Patterns &  │  │
│  │ ┌────────────────────────┐ │ │ insights)│ │   procedural  │  │
│  │ │ Memory Chunks          │ │ └──────────┘ │   knowledge)  │  │
│  │ │ (Fine-grained pieces   │ │              │   triggers    │  │
│  │ │  for RAG retrieval)    │ │              │   skill       │  │
│  │ └────────────────────────┘ │              │   updates     │  │
│  └────────────────────────────┘              └───────────────┘  │
├─────────────────────────────────────────────────────────────────┤
│          Short-Term Memory (Cached in RAM)                      │
│       ┌─────────────────────────────────────────────────┐       │
│       │              Working Memory                     │       │
│       │  (Recent N episodes loaded on startup for       │       │
│       │   quick access - no chunking, full episodes)    │       │
│       └─────────────────────────────────────────────────┘       │
├─────────────────────────────────────────────────────────────────┤
│                       Utility Components                        │
│       ┌───────────────────┐  ┌────────────────────────┐         │
│       │  Temporal Parser  │  │     Text Chunker       │         │
│       │ ("yesterday" →    │  │ (Splits long text into │         │
│       │   date range)     │  │  semantic chunks)      │         │
│       └───────────────────┘  └────────────────────────┘         │
└─────────────────────────────────────────────────────────────────┘
```

## Memory Types

### Episodic Memory

Stores complete interaction records including:
- **Task**: The user's request
- **Outcome**: The agent's response
- **Success**: Whether the task was completed successfully
- **Duration**: How long the task took
- **Tool Calls**: Number of tools used
- **Tags**: Auto-generated or user-provided labels

Example:
```python
{
    "id": "ep_20260126_143052_abc123",
    "task": "What is the capital of France?",
    "outcome": "The capital of France is Paris...",
    "success": True,
    "tool_calls_count": 0,
    "duration_seconds": 2.5,
    "created_at": "2026-01-26T14:30:52"
}
```

### Semantic Memory

Stores learned facts and insights extracted from episodes:
- **Content**: The insight or fact
- **Category**: Classification (user_preference, tool_insight, domain_knowledge)
- **Confidence**: How certain the insight is (0.0-1.0)
- **Source Episodes**: Which episodes this was derived from

Example:
```python
{
    "id": "sem_abc123",
    "content": "User prefers concise code explanations with examples",
    "category": "user_preference",
    "confidence": 0.85,
    "source_episode_ids": ["ep_1", "ep_2", "ep_3"]
}
```

### Experience Memory

Stores learned strategies, patterns, and procedural knowledge that the agent accumulates:
- **Strategy**: The learned approach or pattern
- **Context**: When/where this strategy applies
- **Success Rate**: Historical success rate
- **Triggers**: Conditions that trigger skill updates based on accumulated experience

Experience memory is the mechanism by which the agent self-evolves — as it encounters new patterns and validates their effectiveness, it records them for future use and may trigger updates to agent skills.

### Memory Chunks

Stores fine-grained pieces of long outcomes for precise retrieval:
- **Parent ID**: Link to the original episode
- **Chunk Index**: Position in the original content
- **Content**: The chunk text

This enables RAG-style retrieval where specific parts of long responses can be found even if the full episode is too long.

## Key Features

- **Semantic Search**: Query memories by semantic similarity using vector embeddings
- **Temporal Filtering**: Find memories within specific date ranges
- **Chunking**: Long memories are automatically split for granular retrieval
- **Persistence**: All memories are persisted to disk via ChromaDB with SQLite backend
- **Working Memory**: Recent episodes are cached in RAM for fast access
- **Reflection**: The system extracts semantic and experience insights from raw episodes

## Configuration

Memory behavior is configured in `src/copanion/memory/config.py`:

```python
MEMORY_CONFIG = {
    "embedding_model": "text-embedding-3-small",  # OpenAI embedding model
    "chroma_persistence_dir": None,  # If set, persist ChromaDB to disk
    "working_memory_size": 10,  # Number of recent episodes to keep in RAM
    "chunk_size": 2048,  # Characters per chunk for long memories
    "chunk_overlap": 200,  # Overlap between chunks for context
}
```

## Storage Paths

Under `$FILE_BASE_PATH`:
- `memory/` — ChromaDB vector store and SQLite metadata
- `experience/` — Experience memory and learned patterns

---

*Last updated: 2026-06-16*
