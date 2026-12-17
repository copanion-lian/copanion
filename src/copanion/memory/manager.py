"""Main memory manager orchestrating all memory operations."""

import asyncio
import math
import os
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from loguru import logger

from copanion.memory.chunker import TextChunker
from copanion.memory.embedder import OpenAIEmbedder
from copanion.memory.reflection import MemoryReflector, ReflectionScheduler
from copanion.memory.store import ChromaMemoryStore
from copanion.memory.temporal import TemporalQueryParser, TimeRange, filter_by_time_range
from copanion.memory.types import (
    EpisodicMemory,
    MemoryChunk,
    MemoryEntry,
    MemoryStats,
    MemoryType,
    RelationshipMemory,
    RetrievedMemory,
    SemanticMemory,
)
from copanion.utils.config import get_settings


# ── Token counting ──────────────────────────────────────────────────────
# Use the same char/4 estimation as OpenAIClient.estimate_tokens()
# for consistency and efficiency (avoids tiktoken encode/decode overhead).

CHARS_PER_TOKEN = 4


def count_tokens(text: str) -> int:
    """Estimate token count using character-based approximation (len // 4).

    Matches the estimation used by ``OpenAIClient.estimate_tokens``.
    """
    if not text:
        return 0
    return len(text) // CHARS_PER_TOKEN


def truncate_to_tokens(text: str, max_tokens: int) -> str:
    """Truncate *text* to at most *max_tokens*, preferring a sentence boundary."""
    if count_tokens(text) <= max_tokens:
        return text
    max_chars = max_tokens * CHARS_PER_TOKEN
    truncated = text[:max_chars]
    # Try to cut at last sentence end for readability
    for sep in ("\n\n", ".\n", ". ", "\n"):
        idx = truncated.rfind(sep)
        if idx > len(truncated) // 2:
            return truncated[: idx + len(sep)].rstrip() + " …"
    return truncated.rstrip() + " …"


class MemoryManager:
    """Main orchestrator for the memory system.

    Manages storing, retrieving, and reflecting on memories.
    """

    def __init__(
        self,
        openai_api_key: Optional[str] = None,
        persist_directory: str = "./memory_store",
        embedding_model: str = "text-embedding-3-small",
        openai_base_url: Optional[str] = None,
        api_type: Optional[str] = None,
        azure_api_version: str = "2024-12-01-preview",
        llm_client: Optional[Any] = None,
        # Retrieval settings
        max_memories_to_retrieve: int = 5,
        min_similarity_threshold: float = 0.3,
        recency_weight: float = 0.2,
        importance_weight: float = 0.2,
        similarity_weight: float = 0.6,
        # Reflection settings
        enable_reflection: bool = True,
        reflection_episodes_threshold: int = 10,
        # Chunking settings
        chunk_max_size: int = 1000,
        chunk_min_size: int = 100,
        chunk_overlap: int = 100,
        outcome_chunk_threshold: int | None = None,  # Chunk outcomes longer than this (defaults to chunk_max_size)
        metadata_max_length: int = 500,  # Max length for ChromaDB metadata fields
        # Working memory settings
        working_memory_size: int = 5,  # Number of recent episodes to keep in working memory
        working_memory_hours: int = 24,  # Time window for working memory (hours)
        # Injectable substrate seams (Phase 4). When provided, these replace
        # the default ChromaDB store / OpenAI embedder — letting an
        # auto-harness or test swap the memory backend without touching the
        # orchestration logic. ``None`` (default) preserves current behavior.
        store: Optional[Any] = None,       # MemoryStore (defaults to ChromaMemoryStore)
        embedder: Optional[Any] = None,    # EmbeddingProvider (defaults to OpenAIEmbedder)
    ):
        """Initialize the memory manager.

        Args:
            openai_api_key: OpenAI API key for embeddings (not needed for Entra ID)
            persist_directory: Directory for ChromaDB persistence
            embedding_model: OpenAI embedding model to use
            openai_base_url: API endpoint URL (works for both OpenAI and Azure)
            api_type: Authentication type - "EntraID" or "APIKey"
            azure_api_version: Azure API version (only for Azure endpoints)
            llm_client: LLM client for reflection (optional)
            max_memories_to_retrieve: Maximum memories to return per query
            min_similarity_threshold: Minimum similarity score for retrieval
            recency_weight: Weight for recency in final score (0-1)
            importance_weight: Weight for importance in final score (0-1)
            similarity_weight: Weight for similarity in final score (0-1)
            enable_reflection: Whether to enable automatic reflection
            reflection_episodes_threshold: Episodes before triggering reflection
            chunk_max_size: Maximum characters per chunk for embeddings
            chunk_min_size: Minimum characters per chunk
            chunk_overlap: Overlap between chunks for context continuity
            outcome_chunk_threshold: Chunk episode outcomes longer than this (defaults to chunk_max_size)
            metadata_max_length: Maximum length for ChromaDB metadata string fields
            working_memory_size: Number of recent episodes to keep in working memory
            working_memory_hours: Time window for working memory (hours)
            store: Optional pre-built memory store (``MemoryStore`` protocol).
                Defaults to a ``ChromaMemoryStore`` built from ``persist_directory``.
            embedder: Optional pre-built embedder (``EmbeddingProvider`` protocol).
                Defaults to an ``OpenAIEmbedder`` built from the API settings.
        """
        # Store chunking settings for use by embedder
        self.chunk_max_size = chunk_max_size
        self.chunk_min_size = chunk_min_size
        self.chunk_overlap = chunk_overlap
        # Default outcome_chunk_threshold to chunk_max_size if not specified
        self.outcome_chunk_threshold = outcome_chunk_threshold if outcome_chunk_threshold is not None else chunk_max_size
        
        # Text chunker for long outcomes
        self.text_chunker = TextChunker(
            max_chunk_size=chunk_max_size,
            min_chunk_size=chunk_min_size,
            overlap_size=chunk_overlap,
        )
        
        # Working memory settings
        self.working_memory_size = working_memory_size
        self.working_memory_hours = working_memory_hours
        self._working_memory: List[EpisodicMemory] = []  # Cached recent episodes
        self._working_memory_summary: str = ""  # Compressed summary of evicted episodes
        self._working_memory_loaded = False
        
        # Temporal query parser
        self.temporal_parser = TemporalQueryParser()
        
        # Initialize components
        # Embedder seam (Phase 4): use an injected EmbeddingProvider if given,
        # otherwise build the default OpenAI-backed embedder.
        if embedder is not None:
            self.embedder = embedder
            logger.debug("MemoryManager using injected embedder")
        else:
            self.embedder = OpenAIEmbedder(
                api_key=openai_api_key,
                model=embedding_model,
                base_url=openai_base_url,
                api_type=api_type,
                azure_api_version=azure_api_version,
                chunk_max_size=chunk_max_size,
                chunk_min_size=chunk_min_size,
                chunk_overlap=chunk_overlap,
            )

        # Store seam (Phase 4): use an injected MemoryStore if given, otherwise
        # build the default ChromaDB-backed store. Swapping the vector backend
        # (e.g. to PGVector / LanceDB / an in-memory fake) is now a constructor
        # argument rather than an edit to the orchestration logic.
        if store is not None:
            self.store = store
            logger.debug("MemoryManager using injected store")
        else:
            self.store = ChromaMemoryStore(
                persist_directory=persist_directory,
                metadata_max_length=metadata_max_length,
            )

        self.llm_client = llm_client
        self.enable_reflection = enable_reflection and llm_client is not None

        # Store temperature for reflector initialization
        settings = get_settings()
        self._reflection_temperature = getattr(llm_client, 'default_temperature', settings.agent_temperature) if llm_client else settings.agent_temperature

        if self.enable_reflection:
            self.reflector = MemoryReflector(llm_client=llm_client, reflection_temperature=self._reflection_temperature)
            self.reflection_scheduler = ReflectionScheduler(
                episodes_threshold=reflection_episodes_threshold,
            )
        else:
            self.reflector = None
            self.reflection_scheduler = None

        # Retrieval settings
        self.max_memories_to_retrieve = max_memories_to_retrieve
        self.min_similarity_threshold = min_similarity_threshold
        self.recency_weight = recency_weight
        self.importance_weight = importance_weight
        self.similarity_weight = similarity_weight

        # Track pending episodes for reflection
        self._pending_episodes: List[EpisodicMemory] = []
        self._reflection_lock = asyncio.Lock()

        # Long-term memory consolidation ("forgetting") settings. Decay is
        # computed from access recency (not persisted) and feeds dedup/prune.
        self._consolidation_enabled = bool(getattr(settings, "memory_consolidation_enabled", True))
        self._consolidation_interval = int(getattr(settings, "memory_consolidation_interval_episodes", 50) or 0)
        self._consolidation_min_interval_days = float(getattr(settings, "memory_consolidation_min_interval_days", 30.0) or 0.0)
        self._decay_monthly_factor = float(getattr(settings, "memory_decay_monthly_factor", 0.90) or 0.90)
        self._dedup_enabled = bool(getattr(settings, "memory_dedup_enabled", True))
        self._dedup_similarity = float(getattr(settings, "memory_dedup_similarity", 0.9) or 0.9)
        self._prune_enabled = bool(getattr(settings, "memory_prune_enabled", False))
        self._prune_floor = float(getattr(settings, "memory_prune_importance_floor", 0.05) or 0.0)
        self._prune_min_age_days = float(getattr(settings, "memory_prune_min_age_days", 180.0) or 0.0)
        self._episodes_since_consolidation = 0
        self._consolidation_lock = asyncio.Lock()
        self._last_consolidation_at = self._read_consolidation_marker()

        logger.info(f"MemoryManager initialized (reflection={'enabled' if self.enable_reflection else 'disabled'})")

    async def load_working_memory(self) -> List[EpisodicMemory]:
        """Load recent episodes into working memory.
        
        This should be called when the agent starts to load recent conversation
        history into context. Returns episodes from the last N hours.
        
        Returns:
            List of recent episodes in chronological order (oldest first)
        """
        cutoff_time = datetime.now() - timedelta(hours=self.working_memory_hours)
        
        # Get ALL episodes - we need to sort by time ourselves since ChromaDB
        # doesn't guarantee order. We fetch more than needed and filter.
        all_episodes = await self.store.get_all(
            memory_type=MemoryType.EPISODIC,
            limit=500,  # Get plenty to ensure we have recent ones
        )
        
        # Filter by time and sort chronologically (oldest first)
        recent_episodes = [
            ep for ep in all_episodes 
            if ep.created_at >= cutoff_time
        ]
        recent_episodes.sort(key=lambda x: x.created_at)
        
        # Keep only the most recent N
        self._working_memory = recent_episodes[-self.working_memory_size:]
        self._working_memory_loaded = True
        
        logger.info(
            f"Loaded {len(self._working_memory)} episodes into working memory "
            f"(from {len(recent_episodes)} in last {self.working_memory_hours}h)"
        )
        return self._working_memory

    async def get_working_memory(self) -> List[EpisodicMemory]:
        """Get current working memory contents.
        
        Loads working memory if not already loaded.
        
        Returns:
            List of recent episodes in chronological order
        """
        if not self._working_memory_loaded:
            await self.load_working_memory()
        return self._working_memory

    def get_working_memory_summary(self) -> str:
        """Return the compressed summary of evicted working memory episodes.

        This is the recursively maintained summary of older conversation
        turns that have been evicted from the sliding window.  Combined
        with the recent episodes in ``_working_memory``, it provides
        full conversation context without unbounded growth.

        Returns:
            Summary string, or empty string if no episodes have been evicted.
        """
        return self._working_memory_summary

    async def _compress_evicted_episodes(
        self, evicted: List[EpisodicMemory]
    ) -> None:
        """Fold evicted episodes into the running working memory summary.

        Called when the working memory window overflows.  Uses the LLM to
        merge the existing summary + the evicted episodes into an updated
        3-5 sentence summary.  If no LLM is available, falls back to a
        simple text append with hard truncation.

        Args:
            evicted: Episodes that were just evicted from the window.
        """
        # Format the evicted episodes as text
        evicted_lines = []
        for ep in evicted:
            task_short = (ep.task or "")[:200].replace("\n", " ")
            outcome_short = (ep.outcome or "")[:200].replace("\n", " ")
            evicted_lines.append(f"- User: {task_short} → Agent: {outcome_short}")
        new_text = "\n".join(evicted_lines)

        # If no LLM client, use simple append + hard truncation
        if not self.llm_client:
            self._working_memory_summary += ("\n" + new_text if self._working_memory_summary else new_text)
            if len(self._working_memory_summary) > 2000:
                self._working_memory_summary = self._working_memory_summary[-1500:]
            return

        # First eviction: seed the summary without an LLM call
        if not self._working_memory_summary:
            self._working_memory_summary = new_text
            if len(self._working_memory_summary) > 800:
                self._working_memory_summary = self._working_memory_summary[:800] + "..."
            return

        # Recursive compression: merge old summary + evicted episodes
        try:
            result = await self.llm_client.call(
                system_prompt=(
                    "You maintain a running summary of a multi-turn conversation "
                    "between a user and an AI agent. Given the EXISTING SUMMARY "
                    "and NEWLY EVICTED TURNS, produce an UPDATED SUMMARY that:\n"
                    "1. Captures the overall task/goal from the beginning\n"
                    "2. Records key decisions, artifacts produced, and issues\n"
                    "3. Highlights what the user most recently asked for\n"
                    "4. Stays within 3-5 sentences\n\n"
                    "Output ONLY the updated summary text."
                ),
                messages=[{
                    "role": "user",
                    "content": (
                        f"EXISTING SUMMARY:\n{self._working_memory_summary}\n\n"
                        f"NEWLY EVICTED TURNS:\n{new_text}\n\n"
                        f"Write the updated summary:"
                    ),
                }],
                tools=None,
                temperature=0.3,
            )
            compressed = (result.get("content") or "").strip()
            if compressed and len(compressed) > 20:
                self._working_memory_summary = compressed
                logger.debug(
                    f"Working memory summary updated ({len(compressed)} chars)"
                )
            else:
                # LLM returned garbage — append raw
                self._working_memory_summary += "\n" + new_text
        except Exception as e:
            logger.debug(f"Working memory compression failed (non-fatal): {e}")
            self._working_memory_summary += "\n" + new_text

        # Hard cap to prevent unbounded growth on repeated failures
        if len(self._working_memory_summary) > 3000:
            self._working_memory_summary = self._working_memory_summary[-2000:]

    async def get_recent_episodes(
        self,
        hours: Optional[int] = None,
        limit: int = 10,
    ) -> List[EpisodicMemory]:
        """Get recent episodes within a time window.
        
        Args:
            hours: Number of hours to look back (None = use working_memory_hours)
            limit: Maximum number of episodes to return
            
        Returns:
            List of episodes in chronological order (oldest first)
        """
        hours = hours or self.working_memory_hours
        cutoff_time = datetime.now() - timedelta(hours=hours)
        
        all_episodes = await self.store.get_all(
            memory_type=MemoryType.EPISODIC,
            limit=limit * 2,
        )
        
        recent = [ep for ep in all_episodes if ep.created_at >= cutoff_time]
        recent.sort(key=lambda x: x.created_at)
        return recent[:limit]

    async def get_episodes_in_time_range(
        self,
        time_range: TimeRange,
        limit: int = 20,
    ) -> List[EpisodicMemory]:
        """Get episodes within a specific time range.
        
        Args:
            time_range: The time range to search
            limit: Maximum number of episodes to return
            
        Returns:
            List of episodes in chronological order
        """
        # Get a larger set of episodes to search
        all_episodes = await self.store.get_all(
            memory_type=MemoryType.EPISODIC,
            limit=100,
        )
        
        # Filter by time range
        matching = filter_by_time_range(all_episodes, time_range)
        matching.sort(key=lambda x: x.created_at)
        
        return matching[:limit]

    async def store_episode(
        self,
        task: str,
        outcome: str,
        actions: List[str],
        success: bool = True,
        tool_calls_count: int = 0,
        duration_seconds: float = 0.0,
        importance: Optional[float] = None,
        user_feedback: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> str:
        """Store a new episodic memory.

        Args:
            task: The task that was performed
            outcome: The outcome/result
            actions: List of actions taken (tool names)
            success: Whether the task succeeded
            tool_calls_count: Number of tool calls made
            duration_seconds: Time taken in seconds
            importance: Optional importance score (auto-calculated if None)
            user_feedback: Optional user feedback
            tags: Optional tags for categorization

        Returns:
            Memory ID
        """
        # Auto-calculate importance if not provided
        if importance is None:
            importance = self._calculate_episode_importance(
                success=success,
                tool_calls_count=tool_calls_count,
                duration_seconds=duration_seconds,
                has_feedback=user_feedback is not None,
            )

        # Create the content for embedding (combines task and outcome)
        content = f"Task: {task}\nOutcome: {outcome}"

        # Create episodic memory
        episode = EpisodicMemory(
            content=content,
            task=task,
            outcome=outcome,
            actions=actions,
            success=success,
            tool_calls_count=tool_calls_count,
            duration_seconds=duration_seconds,
            importance=importance,
            user_feedback=user_feedback,
            tags=tags or [],
        )

        # Generate embedding for the episode
        embedding = await self.embedder.embed(content)

        # Store the main episode in vector database
        memory_id = await self.store.add(episode, embedding)

        logger.debug(f"Stored episode {memory_id}: {task[:50]}...")

        # If outcome is long, also store chunks for fine-grained retrieval
        if len(outcome) > self.outcome_chunk_threshold:
            await self._store_outcome_chunks(
                episode_id=memory_id,
                task=task,
                outcome=outcome,
                success=success,
                importance=importance,
                created_at=episode.created_at,
            )

        # Add to working memory (keep it current)
        self._working_memory.append(episode)
        # Compress evicted episodes into summary when window overflows
        if len(self._working_memory) > self.working_memory_size:
            evicted = self._working_memory[:-self.working_memory_size]
            self._working_memory = self._working_memory[-self.working_memory_size:]
            await self._compress_evicted_episodes(evicted)

        # Track for reflection
        self._pending_episodes.append(episode)

        # Check if we should trigger reflection
        if self.enable_reflection and self.reflection_scheduler:
            if self.reflection_scheduler.should_reflect(episode):
                # Run reflection in background
                asyncio.create_task(self._run_reflection())

        # Periodically consolidate long-term memory (decay / dedup / prune).
        if self._consolidation_enabled and self._consolidation_interval > 0:
            self._episodes_since_consolidation += 1
            if self._episodes_since_consolidation >= self._consolidation_interval:
                self._episodes_since_consolidation = 0
                asyncio.create_task(self.consolidate_long_term_memory())

        return memory_id

    async def _store_outcome_chunks(
        self,
        episode_id: str,
        task: str,
        outcome: str,
        success: bool,
        importance: float,
        created_at: datetime,
    ) -> List[str]:
        """Store chunks of a long outcome for fine-grained retrieval.
        
        Args:
            episode_id: ID of the parent episode
            task: The task from the parent episode
            outcome: The long outcome to chunk
            success: Whether the parent episode was successful
            importance: Importance score from parent
            created_at: Creation time from parent
            
        Returns:
            List of chunk IDs
        """
        # Chunk the outcome
        text_chunks = self.text_chunker.chunk(outcome)
        
        if len(text_chunks) <= 1:
            return []  # No need to chunk
        
        chunk_ids = []
        total_chunks = len(text_chunks)
        
        for text_chunk in text_chunks:
            # Create MemoryChunk with parent context
            chunk = MemoryChunk(
                content=text_chunk.content,
                parent_id=episode_id,
                parent_task=task,
                chunk_index=text_chunk.index,
                total_chunks=total_chunks,
                parent_success=success,
                importance=importance,
                created_at=created_at,
            )
            
            # Generate embedding for this chunk
            embedding = await self.embedder.embed(text_chunk.content)
            
            # Store the chunk
            chunk_id = await self.store.add(chunk, embedding)
            chunk_ids.append(chunk_id)
        
        logger.debug(f"Stored {len(chunk_ids)} chunks for episode {episode_id}")
        return chunk_ids

    async def store_insight(
        self,
        insight: str,
        category: str = "general",
        importance: float = 0.7,
        confidence: float = 0.8,
        tags: Optional[List[str]] = None,
        source_episode_ids: Optional[List[str]] = None,
    ) -> str:
        """Store a semantic memory (insight) directly.

        Args:
            insight: The insight content
            category: Category of the insight
            importance: Importance score (0-1)
            confidence: Confidence in the insight (0-1)
            tags: Optional tags
            source_episode_ids: Optional IDs of source episodes

        Returns:
            Memory ID
        """
        memory = SemanticMemory(
            content=insight,
            category=category,
            importance=importance,
            confidence=confidence,
            tags=tags or [],
            source_episode_ids=source_episode_ids or [],
        )

        # Generate embedding
        embedding = await self.embedder.embed(insight)

        # Store
        memory_id = await self.store.add(memory, embedding)

        logger.debug(f"Stored insight {memory_id}: {insight[:50]}...")
        return memory_id

    # ── Relationship memory (companion) ──────────────────────────────

    async def store_relationship_memory(self, memory: RelationshipMemory) -> str:
        """Store a relationship memory in the companion's dedicated collection.

        Args:
            memory: RelationshipMemory instance to persist.

        Returns:
            Memory ID.
        """
        embedding = await self.embedder.embed(memory.content)
        memory_id = await self.store.add(memory, embedding)
        logger.debug(f"Stored relationship memory {memory_id}: {memory.content[:60]}...")
        return memory_id

    async def retrieve_relationship_context(self, query: str, k: int = 8) -> str:
        """Retrieve relationship memories relevant to *query* as a formatted string.

        Scoring: 0.5 * similarity + 0.3 * emotional_weight + 0.2 * recency_score.
        Sensitive memories are included but could be filtered by callers if needed.

        Returns:
            Formatted string ready for injection, or "" if nothing found.
        """
        try:
            query_embedding = await self.embedder.embed(query)
            raw_results = await self.store.query(
                query_embedding=query_embedding,
                memory_type=MemoryType.RELATIONSHIP,
                k=k,
                min_similarity=0.2,
            )
        except Exception as e:
            logger.debug(f"Relationship memory retrieval failed (non-fatal): {e}")
            return ""

        if not raw_results:
            return ""

        scored: List[tuple] = []
        now = datetime.now()
        for mem, similarity in raw_results:
            if not isinstance(mem, RelationshipMemory):
                continue
            age_hours = (now - mem.created_at).total_seconds() / 3600
            recency = math.exp(-age_hours / (24 * 30))  # decay over 30 days
            score = 0.5 * similarity + 0.3 * mem.emotional_weight + 0.2 * recency
            scored.append((mem, score))

        scored.sort(key=lambda x: x[1], reverse=True)

        lines = []
        for mem, score in scored[:k]:
            verified_tag = "" if mem.verified else " (inferred)"
            sensitive_tag = " [sensitive]" if mem.is_sensitive else ""
            lines.append(
                f"- [{mem.category}]{sensitive_tag} {mem.content}{verified_tag}"
            )

        return "\n".join(lines)

    async def get_top_relationship_facts(
        self, k: int = 5, exclude_sensitive: bool = False
    ) -> List[RelationshipMemory]:
        """Return the *k* most emotionally significant relationship memories.

        Used to populate the compact soul summary with the most important
        facts about the user.
        """
        try:
            all_mems = await self.store.get_all(
                memory_type=MemoryType.RELATIONSHIP,
                limit=200,
            )
        except Exception as e:
            logger.debug(f"get_top_relationship_facts failed (non-fatal): {e}")
            return []

        facts: List[RelationshipMemory] = []
        for m in all_mems:
            if not isinstance(m, RelationshipMemory):
                continue
            if exclude_sensitive and m.is_sensitive:
                continue
            facts.append(m)

        facts.sort(key=lambda x: x.emotional_weight, reverse=True)
        return facts[:k]

    async def retrieve(
        self,
        query: str,
        memory_type: Optional[MemoryType] = None,
        k: Optional[int] = None,
        min_similarity: Optional[float] = None,
    ) -> List[RetrievedMemory]:
        """Retrieve relevant memories for a query.

        Args:
            query: The query text
            memory_type: Optional filter by memory type
            k: Maximum number of memories to return
            min_similarity: Minimum similarity threshold

        Returns:
            List of RetrievedMemory objects with scores
        """
        k = k or self.max_memories_to_retrieve
        min_similarity = min_similarity or self.min_similarity_threshold

        # Generate query embedding
        query_embedding = await self.embedder.embed(query)

        # Query the store
        results = await self.store.query(
            query_embedding=query_embedding,
            memory_type=memory_type,
            k=k * 2,  # Get more than needed for re-ranking
            min_similarity=min_similarity,
        )

        # Calculate final scores with recency and importance weighting
        retrieved_memories = []
        now = datetime.now()

        for memory, similarity in results:
            # Calculate recency score (exponential decay)
            age_hours = (now - memory.created_at).total_seconds() / 3600
            recency_score = math.exp(-age_hours / (24 * 7))  # Week decay constant

            # Get importance score
            importance_score = memory.importance

            # Calculate final weighted score
            final_score = (
                self.similarity_weight * similarity +
                self.recency_weight * recency_score +
                self.importance_weight * importance_score
            )

            retrieved_memories.append(RetrievedMemory(
                memory=memory,
                similarity_score=similarity,
                recency_score=recency_score,
                importance_score=importance_score,
                final_score=final_score,
            ))

            # Update access count
            memory.access_count += 1
            memory.last_accessed = now
            await self.store.update(memory)

        # Sort by final score and return top k
        retrieved_memories.sort(key=lambda x: x.final_score, reverse=True)
        return retrieved_memories[:k]

    async def retrieve_chunks(
        self,
        query: str,
        k: int = 5,
        min_similarity: float = 0.3,
    ) -> List[RetrievedMemory]:
        """Retrieve relevant memory chunks for fine-grained search.
        
        This searches the chunk collection for specific pieces of information
        from long episode outcomes.
        
        Args:
            query: The query text
            k: Maximum number of chunks to return
            min_similarity: Minimum similarity threshold
            
        Returns:
            List of RetrievedMemory objects containing MemoryChunk entries
        """
        # Generate query embedding
        query_embedding = await self.embedder.embed(query)
        
        # Query the chunk collection
        results = await self.store.query(
            query_embedding=query_embedding,
            memory_type=MemoryType.CHUNK,
            k=k,
            min_similarity=min_similarity,
        )
        
        # Convert to RetrievedMemory format
        retrieved_chunks = []
        now = datetime.now()
        
        for chunk, similarity in results:
            age_hours = (now - chunk.created_at).total_seconds() / 3600
            recency_score = math.exp(-age_hours / (24 * 7))
            
            final_score = (
                self.similarity_weight * similarity +
                self.recency_weight * recency_score +
                self.importance_weight * chunk.importance
            )
            
            retrieved_chunks.append(RetrievedMemory(
                memory=chunk,
                similarity_score=similarity,
                recency_score=recency_score,
                importance_score=chunk.importance,
                final_score=final_score,
            ))
        
        retrieved_chunks.sort(key=lambda x: x.final_score, reverse=True)
        return retrieved_chunks

    async def retrieve_for_context(
        self,
        task: str,
        max_tokens: int = 4000,
        section_weights_override: Optional[Dict[str, float]] = None,
        min_similarity_override: Optional[float] = None,
        skill_hint: str = "",
    ) -> str:
        """Retrieve memories formatted for injection into LLM context.

        Uses a hybrid approach combining:
        1. Working memory (recent conversation history)
        2. Temporal retrieval (if query mentions time like "yesterday")
        3. Semantic retrieval (similarity-based search)
        4. Chunk retrieval (RAG-style fine-grained passages)

        **Budget allocation** (per-section, tokens):

        ==========  ===========  ==================================
        Section     % of budget  Content
        ==========  ===========  ==================================
        Header        5 %        Instructions / guardrails
        Chunks       20 %        RAG-style relevant excerpts
        Working      20 %        Recent conversation history
        Experience   20 %        Procedural memory / learned tips
        Temporal     15 %        Time-range episodes (if any)
        Semantic      5 %        Learned knowledge / insights
        Similar      15 %        Semantically similar past tasks
        ==========  ===========  ==================================

        Within each section, individual episode outcomes that exceed their
        fair share are naively truncated.  Relevant details are already
        surfaced via chunk-level retrieval, so simple truncation is
        sufficient for episode-level sections.

        Token counting uses a character-based estimation (len // 4),
        consistent with ``OpenAIClient.estimate_tokens``.

        Args:
            task: The current task
            max_tokens: Maximum tokens for the complete memory context
            section_weights_override: Optional dict to override default budget
                allocation weights.  Keys are section names (header, chunks,
                working, experience, temporal, semantic, similar).  Only
                specified keys are overridden; unspecified keys keep defaults.
            min_similarity_override: Optional minimum similarity threshold for
                experience search and chunk retrieval.  Higher values filter
                out less-relevant results.  Default is 0.4.

        Returns:
            Formatted string ready for system prompt injection
        """
        # ── 1. Retrieve raw data from all sources ────────────────────
        working_memory = await self.get_working_memory()

        time_range = self.temporal_parser.parse(task)
        temporal_episodes: List[EpisodicMemory] = []
        if time_range:
            temporal_episodes = await self.get_episodes_in_time_range(time_range)
            logger.debug(
                f"Temporal query detected: {time_range.description}, "
                f"found {len(temporal_episodes)} episodes"
            )

        semantic_memories = await self.retrieve(
            query=task, memory_type=MemoryType.SEMANTIC, k=3,
        )
        similar_episodes = await self.retrieve(
            query=task, memory_type=MemoryType.EPISODIC, k=3,
        )
        relevant_chunks = await self.retrieve_chunks(
            query=task, k=5,
            min_similarity=min_similarity_override or 0.4,
        )

        # ── 1b. Retrieve relevant experiences (if store is available) ──
        experience_matches = []
        experience_store = getattr(self, "_experience_store", None)
        if experience_store is not None:
            try:
                similarity_threshold = min_similarity_override or getattr(
                    self, "_experience_similarity_threshold", 0.4
                )
                # Augment query with skill hint so that operational
                # experiences (e.g. tagged "auto-research") match even
                # when the task text is about a specific research topic.
                exp_query = task
                if skill_hint:
                    exp_query = f"{skill_hint} workflow: {task}"
                experience_matches = await experience_store.search(
                    query=exp_query, k=5, min_similarity=similarity_threshold,
                )
                # Also do a tag-based search if skill_hint is set,
                # to catch experiences the semantic search missed.
                if skill_hint and len(experience_matches) < 5:
                    tag_matches = await experience_store.search(
                        query=skill_hint, k=5,
                        min_similarity=max(0.25, similarity_threshold - 0.15),
                    )
                    seen = {m.name for m in experience_matches}
                    for m in tag_matches:
                        if m.name not in seen:
                            experience_matches.append(m)
                            seen.add(m.name)
                    # Re-sort by similarity descending
                    experience_matches.sort(
                        key=lambda m: m.similarity, reverse=True
                    )
                    experience_matches = experience_matches[:5]
            except Exception as e:
                logger.debug(f"Experience search failed (non-fatal): {e}")

        # ── 1c. Retrieve relationship context (if companion is active) ──
        companion_relationship_text = ""
        soul_manager = getattr(self, "_soul_manager", None)
        if soul_manager is not None and soul_manager.is_user_understanding_active():
            try:
                companion_relationship_text = await self.retrieve_relationship_context(
                    query=task, k=8,
                )
            except Exception as e:
                logger.debug(f"Relationship memory retrieval failed (non-fatal): {e}")

        # Nothing at all → return empty
        if (
            not working_memory
            and not temporal_episodes
            and not semantic_memories
            and not similar_episodes
            and not relevant_chunks
            and not experience_matches
            and not companion_relationship_text
        ):
            return ""

        # ── 2. Deduplicate IDs ───────────────────────────────────────
        working_ids = {ep.id for ep in working_memory}
        temporal_ids = {ep.id for ep in temporal_episodes}
        unique_temporal = [
            ep for ep in temporal_episodes if ep.id not in working_ids
        ]
        unique_similar = [
            rm for rm in similar_episodes
            if rm.memory.id not in working_ids and rm.memory.id not in temporal_ids
        ]

        # ── 3. Budget allocation (tokens) ────────────────────────────
        # Adaptive: if a section is empty its share is redistributed.
        # When companion is active, 15% is allocated to relationship context
        # (pulled equally from experience, temporal, and similar).
        _companion_active = bool(companion_relationship_text)
        section_weights = {
            "header":      0.05,
            "chunks":      0.20,
            "working":     0.20,
            "experience":  0.15 if _companion_active else 0.20,
            "temporal":    0.10 if _companion_active else 0.15,
            "semantic":    0.05,
            "similar":     0.10 if _companion_active else 0.15,
            "companion":   0.15 if _companion_active else 0.00,
        }
        # Apply caller overrides (e.g., continuation retrieval allocates
        # 50% to experience because procedural tips are most valuable
        # when the agent is stuck).
        if section_weights_override:
            for k, v in section_weights_override.items():
                if k in section_weights:
                    section_weights[k] = v
        # Zero out empty sections
        if not relevant_chunks:
            section_weights["chunks"] = 0
        if not working_memory:
            section_weights["working"] = 0
        if not experience_matches:
            section_weights["experience"] = 0
        if not unique_temporal:
            section_weights["temporal"] = 0
        if not semantic_memories:
            section_weights["semantic"] = 0
        if not unique_similar:
            section_weights["similar"] = 0
        if not companion_relationship_text:
            section_weights["companion"] = 0

        total_weight = sum(section_weights.values()) or 1
        budgets = {
            k: int(max_tokens * w / total_weight)
            for k, w in section_weights.items()
        }

        # ── 4. Build each section within its budget ──────────────────

        # Header
        header_lines = [
            "# Your Memory (IMPORTANT: Only reference information that is EXPLICITLY written below)",
            "**CRITICAL**: If the user asks about previous conversations, ONLY use information from this memory section.",
            "Do NOT make up or hallucinate any names, facts, or details that are not explicitly listed here.",
            "",
            "⚠️ **RE-EXECUTION RULE**: Memory shows what you did BEFORE, but does NOT mean the task is already done NOW.",
            "Before relying on past completions, CHECK if expected outputs still exist (e.g., files, folders).",
            "If outputs are missing/deleted, or the user explicitly wants fresh results, you MUST re-execute the task.",
            "",
        ]
        header_text = "\n".join(header_lines)
        header_text = truncate_to_tokens(header_text, budgets["header"])

        # Chunks section
        chunks_text = self._format_chunks_section(relevant_chunks, budgets["chunks"])

        # Working memory section
        working_text = self._format_episodes_section(
            episodes=working_memory,
            budget_tokens=budgets["working"],
            title="## Recent Conversation History",
            subtitle="These are the most recent interactions with this user:",
            outcome_label="Your response summary",
        )

        # Temporal section
        temporal_text = ""
        if unique_temporal and time_range:
            temporal_text = self._format_episodes_section(
                episodes=unique_temporal,
                budget_tokens=budgets["temporal"],
                title=f"## What happened {time_range.description}",
                subtitle=(
                    f"Episodes from {time_range.start.strftime('%Y-%m-%d %H:%M')} "
                    f"to {time_range.end.strftime('%Y-%m-%d %H:%M')}:"
                ),
                outcome_label="Your response",
            )

        # Semantic section
        semantic_text = self._format_semantic_section(
            semantic_memories, budgets["semantic"],
        )

        # Similar episodes section
        similar_text = self._format_similar_section(
            unique_similar, budgets["similar"],
        )

        # Experience section (procedural memory)
        # Auto-loads full content of the top match so the agent has the
        # complete recipe without needing an extra load_experience tool call.
        experience_text = ""
        if experience_matches and budgets.get("experience", 0) > 0:
            exp_lines = [
                "## Relevant Experiences (Procedural Memory)",
                "The following learned experiences may help with the current task.",
            ]

            # Load full content of the top match (most relevant)
            top = experience_matches[0]
            try:
                full_content = await experience_store.load_content(top.name)
            except Exception:
                full_content = None

            if full_content:
                # Strip frontmatter for cleaner injection
                if full_content.startswith("---"):
                    end_fm = full_content.find("\n---", 3)
                    if end_fm != -1:
                        full_content = full_content[end_fm + 4:].strip()
                exp_lines.append(f"\n### {top.name} (similarity: {top.similarity:.0%})")
                exp_lines.append(full_content)
            else:
                # Fallback to description only
                exp_lines.append(
                    f"- **{top.name}** (similarity: {top.similarity:.0%}): {top.description}"
                )

            # Show remaining matches as descriptions only
            if len(experience_matches) > 1:
                exp_lines.append("\n**Other relevant experiences** (use `load_experience('<name>')` for details):")
                for m in experience_matches[1:]:
                    exp_lines.append(f"- **{m.name}** ({m.similarity:.0%}): {m.description}")

            experience_text = "\n".join(exp_lines)
            experience_text = truncate_to_tokens(experience_text, budgets["experience"])

        # Companion relationship context section
        companion_text = ""
        if companion_relationship_text and budgets.get("companion", 0) > 0:
            companion_lines = [
                "## Relationship Context",
                "Facts you know about this user from your relationship history:",
                "",
                companion_relationship_text,
            ]
            companion_text = "\n".join(companion_lines)
            companion_text = truncate_to_tokens(companion_text, budgets["companion"])

        # ── 5. Assemble & final safety truncation ────────────────────
        sections = [
            header_text,
            chunks_text,
            working_text,
            experience_text,
            temporal_text,
            semantic_text,
            similar_text,
            companion_text,
        ]
        context = "\n".join(s for s in sections if s)

        # Final safety net (should rarely trigger with proper budgets)
        if count_tokens(context) > max_tokens:
            context = truncate_to_tokens(context, max_tokens)

        return context

    # ── Section formatters (private) ─────────────────────────────────

    def _format_chunks_section(
        self,
        chunks: List[RetrievedMemory],
        budget_tokens: int,
    ) -> str:
        """Format the relevant-chunks section within *budget_tokens*."""
        if not chunks or budget_tokens <= 0:
            return ""
        lines = [
            "## Most Relevant Information (from previous conversations)",
            "These are the most semantically relevant excerpts from your past responses:",
            "",
        ]
        per_chunk_budget = max(
            50, (budget_tokens - count_tokens("\n".join(lines))) // max(len(chunks), 1)
        )
        for i, rm in enumerate(chunks, 1):
            if not isinstance(rm.memory, MemoryChunk):
                continue
            chunk = rm.memory
            entry = (
                f"{i}. **From task**: \"{chunk.parent_task}\"\n"
                f"   **Relevant excerpt** (similarity: {rm.similarity_score:.2f}):\n"
                f"   > {chunk.content}\n"
            )
            entry = truncate_to_tokens(entry, per_chunk_budget)
            lines.append(entry)
        text = "\n".join(lines)
        return truncate_to_tokens(text, budget_tokens)

    def _format_episodes_section(
        self,
        episodes: List[EpisodicMemory],
        budget_tokens: int,
        title: str,
        subtitle: str,
        outcome_label: str,
    ) -> str:
        """Format a list of episodes within *budget_tokens*.

        Each episode's outcome is naively truncated to fit its fair share
        of the budget.  Relevant details are already available via
        chunk-level retrieval, so simple truncation is sufficient here.
        """
        if not episodes or budget_tokens <= 0:
            return ""
        lines = [title, subtitle, ""]
        overhead_tokens = count_tokens("\n".join(lines))
        remaining = budget_tokens - overhead_tokens
        per_ep_budget = max(50, remaining // max(len(episodes), 1))

        for i, ep in enumerate(episodes, 1):
            time_str = ep.created_at.strftime("%Y-%m-%d %H:%M")
            status = "✓" if ep.success else "✗"
            meta_line = f"{i}. [{time_str}] [{status}] **User asked**: \"{ep.task}\""
            meta_tokens = count_tokens(meta_line) + 5  # +5 for label overhead
            outcome_budget = max(30, per_ep_budget - meta_tokens)

            outcome = truncate_to_tokens(ep.outcome or "", outcome_budget)
            if outcome:
                lines.append(meta_line)
                lines.append(f"   **{outcome_label}**: {outcome}")
                lines.append("")
            else:
                lines.append(meta_line)
                lines.append("")

        text = "\n".join(lines)
        return truncate_to_tokens(text, budget_tokens)

    def _format_semantic_section(
        self,
        memories: List[RetrievedMemory],
        budget_tokens: int,
    ) -> str:
        """Format the semantic-insights section within *budget_tokens*."""
        if not memories or budget_tokens <= 0:
            return ""
        lines = ["## Learned Knowledge"]
        for rm in memories:
            lines.append(f"- {rm.memory.content}")
        lines.append("")
        text = "\n".join(lines)
        return truncate_to_tokens(text, budget_tokens)

    def _format_similar_section(
        self,
        similar: List[RetrievedMemory],
        budget_tokens: int,
    ) -> str:
        """Format the similar-episodes section within *budget_tokens*."""
        if not similar or budget_tokens <= 0:
            return ""
        lines = ["## Related Past Experiences (semantically similar)", ""]
        overhead_tokens = count_tokens("\n".join(lines))
        remaining = budget_tokens - overhead_tokens
        per_ep_budget = max(50, remaining // max(len(similar), 1))

        for rm in similar:
            if not isinstance(rm.memory, EpisodicMemory):
                continue
            ep = rm.memory
            time_str = ep.created_at.strftime("%Y-%m-%d %H:%M")
            status = "✓" if ep.success else "✗"
            meta_line = (
                f"- [{time_str}] [{status}] **User asked**: \"{ep.task}\""
            )
            meta_tokens = count_tokens(meta_line) + 10
            outcome_budget = max(30, per_ep_budget - meta_tokens)

            outcome = truncate_to_tokens(ep.outcome or "", outcome_budget)
            lines.append(meta_line)
            if outcome:
                lines.append(f"  **Your response**: {outcome}")
            lines.append(f"  (Similarity: {rm.similarity_score:.2f})")
            lines.append("")

        text = "\n".join(lines)
        return truncate_to_tokens(text, budget_tokens)

    async def _run_reflection(self) -> None:
        """Run reflection on pending episodes.

        Failed episodes get individual trajectory-focused analysis via
        ``reflect_on_failure``.  The remaining (successful) episodes are
        batched into the normal ``reflect`` call.
        """
        async with self._reflection_lock:
            if not self._pending_episodes or not self.reflector:
                return

            # Get episodes to reflect on
            episodes = self._pending_episodes.copy()
            self._pending_episodes.clear()

            all_insights: list = []

            try:
                # ── Single-failure analysis (trajectory-focused) ────
                failed = [ep for ep in episodes if not ep.success]
                succeeded = [ep for ep in episodes if ep.success]

                for ep in failed:
                    try:
                        insight = await self.reflector.reflect_on_failure(ep)
                        if insight is not None:
                            all_insights.append(insight)
                    except Exception as e:
                        logger.error(f"Single-failure reflection failed for episode {ep.id}: {e}")

                # ── Batch reflection on successful episodes ─────────
                if succeeded:
                    batch_insights = await self.reflector.reflect(succeeded)
                    all_insights.extend(batch_insights)

                # Store every insight
                for insight in all_insights:
                    embedding = await self.embedder.embed(insight.content)
                    await self.store.add(insight, embedding)

                # Mark reflection complete
                if self.reflection_scheduler:
                    self.reflection_scheduler.mark_reflection_complete()

                # Always emit a one-line structured summary so an empty
                # ``insights=0`` outcome is debuggable without enabling
                # debug logs. Surfaces both inputs (failed/succeeded
                # episode counts) and the categorized output, which is
                # the minimum needed to tell "the LLM returned nothing"
                # apart from "we had nothing to reflect on".
                logger.info(
                    "Reflection complete: insights={total} "
                    "(from failed={failed_in}, succeeded={succeeded_in}; "
                    "min_episodes_for_reflection={min_ep})",
                    total=len(all_insights),
                    failed_in=len(failed),
                    succeeded_in=len(succeeded),
                    min_ep=getattr(self.reflector, "min_episodes_for_reflection", "n/a"),
                )

            except Exception as e:
                logger.error(f"Reflection failed: {e}")
                # Put episodes back for next reflection
                self._pending_episodes.extend(episodes)

    def _calculate_episode_importance(
        self,
        success: bool,
        tool_calls_count: int,
        duration_seconds: float,
        has_feedback: bool,
    ) -> float:
        """Calculate importance score for an episode."""
        # Base importance
        importance = 0.5

        # Failures are more important to remember
        if not success:
            importance += 0.2

        # Complex tasks (more tool calls) are more important
        if tool_calls_count > 5:
            importance += 0.1
        if tool_calls_count > 10:
            importance += 0.1

        # Long tasks might be more significant
        if duration_seconds > 60:
            importance += 0.05
        if duration_seconds > 300:
            importance += 0.05

        # User feedback makes it more important
        if has_feedback:
            importance += 0.15

        return min(importance, 1.0)

    async def archive_full_history(
        self,
        log_entry: Dict[str, Any],
        *,
        archive_id: Optional[str] = None,
    ) -> Optional[str]:
        """Archive a full task transcript for future study (NOT retrievable).

        The transcript is written to a dedicated ChromaDB collection that is
        excluded from all similarity retrieval, so it never re-enters the
        agent's working context. The store keeps the complete ``log_entry``
        (including every message) as the document; metadata stays flat for
        ChromaDB. Best-effort and non-fatal.

        Args:
            log_entry: The task log entry produced by
                ``Context.build_task_log_entry`` (task, outcome, messages, …).
            archive_id: Optional explicit id; a unique one is minted otherwise.

        Returns:
            The archive id on success, or ``None`` if archiving is unavailable
            or fails.
        """
        archive = getattr(self.store, "archive_full_history", None)
        if not callable(archive):
            return None
        try:
            import json as _json
            import uuid as _uuid

            document = _json.dumps(log_entry, ensure_ascii=False, default=str)
            max_len = int(getattr(self.store, "metadata_max_length", 500) or 500)
            metadata = {
                "kind": "full_history_archive",
                "task": str(log_entry.get("task") or "")[:max_len],
                "success": bool(log_entry.get("success", False)),
                "steps": int(log_entry.get("steps") or 0),
                "tool_calls": int(log_entry.get("tool_calls") or 0),
                "total_messages": int(log_entry.get("total_messages") or 0),
                "timestamp_end": str(log_entry.get("timestamp_end") or ""),
            }
            aid = archive_id or f"archive-{_uuid.uuid4().hex}"
            return await archive(archive_id=aid, document=document, metadata=metadata)
        except Exception as e:
            logger.debug(f"archive_full_history failed: {e}")
            return None

    # ── Long-term memory consolidation ("forgetting") ────────────────────────

    async def consolidate_long_term_memory(self, *, force: bool = False) -> Dict[str, int]:
        """Decay, de-duplicate, and (optionally) prune long-term memory.

        Forgetting here is a *relevance* function, not a storage one: it keeps
        the autobiographical store salient so retrieval precision and token cost
        stay healthy as it grows. Importance decay is computed from access
        recency (not persisted) and feeds the dedup/prune decisions. Only the
        EPISODIC and SEMANTIC stores are touched; RELATIONSHIP facts and the
        append-only full-history archive / audit logs are never modified.

        The pass is **throttled** to run at most once per
        ``memory_consolidation_min_interval_days`` (default ~monthly) because the
        dedup step is O(n²) over semantic memories; pass ``force=True`` to bypass
        the throttle. Returns a summary dict ``{"scanned", "deduped", "pruned"}``.
        Best-effort and non-fatal; concurrent passes are skipped via a lock.
        """
        summary = {"scanned": 0, "deduped": 0, "pruned": 0}
        if not self._consolidation_enabled or self._consolidation_lock.locked():
            return summary
        now_ts = time.time()
        if not force and self._consolidation_throttled(now_ts):
            return summary
        async with self._consolidation_lock:
            # Re-check inside the lock so two near-simultaneous triggers can't
            # both run a full pass.
            if not force and self._consolidation_throttled(now_ts):
                return summary
            try:
                for mem_type in (MemoryType.SEMANTIC, MemoryType.EPISODIC):
                    memories = await self.store.get_all(mem_type, limit=10000)
                    summary["scanned"] += len(memories)
                    # De-duplicate only semantic memories: reflection can emit
                    # near-identical insights. Episodes are unique events.
                    if self._dedup_enabled and mem_type == MemoryType.SEMANTIC:
                        summary["deduped"] += await self._dedup_memories(memories, mem_type)
                        memories = await self.store.get_all(mem_type, limit=10000)
                    if self._prune_enabled:
                        summary["pruned"] += await self._prune_memories(memories, mem_type)
                if summary["deduped"] or summary["pruned"]:
                    logger.info(
                        f"Memory consolidation: scanned={summary['scanned']} "
                        f"deduped={summary['deduped']} pruned={summary['pruned']}"
                    )
            except Exception as e:
                logger.warning(f"Memory consolidation failed: {e}")
            finally:
                # Stamp completion even on error so a failure can't cause a
                # retry storm; the next pass waits a full interval.
                self._last_consolidation_at = time.time()
                self._write_consolidation_marker(self._last_consolidation_at)
        return summary

    def _consolidation_throttled(self, now_ts: float) -> bool:
        """True when the last pass was too recent (< min interval)."""
        if self._consolidation_min_interval_days <= 0:
            return False
        last = self._last_consolidation_at
        return (
            last is not None
            and (now_ts - last) < self._consolidation_min_interval_days * 86400.0
        )

    def _consolidation_marker_path(self) -> Optional[str]:
        base = getattr(self.store, "persist_directory", None)
        return os.path.join(base, ".last_consolidation") if base else None

    def _read_consolidation_marker(self) -> Optional[float]:
        path = self._consolidation_marker_path()
        if not path:
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                return float(f.read().strip())
        except Exception:
            return None

    def _write_consolidation_marker(self, ts: float) -> None:
        path = self._consolidation_marker_path()
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(str(ts))
        except Exception:  # pragma: no cover - disk best-effort
            pass

    def _decayed_importance(self, memory: Any) -> float:
        """Importance discounted by access recency (recent access = less decay).

        Uses ``last_accessed`` (falling back to ``created_at``). The retained
        fraction is ``memory_decay_monthly_factor`` per 30 days of no access
        (default 0.90), so a memory keeps ~90% of its weight after a month and
        ~half after ~6.6 months. Computed on the fly and never written back,
        so repeated passes cannot compound.
        """
        base = float(getattr(memory, "importance", 0.5) or 0.0)
        factor = self._decay_monthly_factor
        if factor >= 1.0 or factor <= 0.0:
            return base
        ref = getattr(memory, "last_accessed", None) or getattr(memory, "created_at", None)
        if ref is None:
            return base
        age_days = max(0.0, (datetime.now() - ref).total_seconds() / 86400.0)
        return base * (factor ** (age_days / 30.0))

    async def _dedup_memories(self, memories: List[Any], mem_type: "MemoryType") -> int:
        """Remove near-duplicate memories, keeping the most valuable per group."""
        removed = 0
        # Process the strongest candidate first so it becomes the kept "keeper".
        ordered = sorted(
            memories,
            key=lambda m: (
                self._decayed_importance(m),
                int(getattr(m, "access_count", 0) or 0),
                getattr(m, "created_at", datetime.min),
            ),
            reverse=True,
        )
        keepers: List[set] = []
        for mem in ordered:
            tokens = self._content_tokens(mem)
            if not tokens:
                continue
            if any(self._jaccard(tokens, kept) >= self._dedup_similarity for kept in keepers):
                if await self.store.delete(mem.id, mem_type):
                    removed += 1
            else:
                keepers.append(tokens)
        return removed

    async def _prune_memories(self, memories: List[Any], mem_type: "MemoryType") -> int:
        """Delete old, never-accessed memories whose decayed importance is tiny."""
        removed = 0
        now = datetime.now()
        for mem in memories:
            created = getattr(mem, "created_at", None)
            if created is None:
                continue
            age_days = (now - created).total_seconds() / 86400.0
            if age_days < self._prune_min_age_days:
                continue
            if int(getattr(mem, "access_count", 0) or 0) > 0:
                continue
            if self._decayed_importance(mem) >= self._prune_floor:
                continue
            if await self.store.delete(mem.id, mem_type):
                removed += 1
        return removed

    @staticmethod
    def _content_tokens(memory: Any) -> set:
        import re

        text = str(getattr(memory, "content", "") or "").lower()
        return set(re.findall(r"[a-z0-9]+", text))

    @staticmethod
    def _jaccard(a: set, b: set) -> float:
        if not a or not b:
            return 0.0
        union = len(a | b)
        return (len(a & b) / union) if union else 0.0

    async def get_stats(self) -> MemoryStats:
        """Get memory system statistics."""
        store_stats = self.store.get_stats()

        return MemoryStats(
            total_episodic=store_stats["collections"].get("episodic", {}).get("count", 0),
            total_semantic=store_stats["collections"].get("semantic", {}).get("count", 0),
        )

    async def clear_all(self) -> None:
        """Clear all memories."""
        await self.store.clear()
        self._pending_episodes.clear()
        # ``clear_cache`` is an optional embedder optimization (an in-memory
        # LRU); not part of the EmbeddingProvider contract. Guard the call so
        # an injected embedder without it (e.g. a stateless API client) works.
        clear_cache = getattr(self.embedder, "clear_cache", None)
        if callable(clear_cache):
            clear_cache()
        logger.info("All memories cleared")

    async def force_reflection(self) -> int:
        """Force an immediate reflection on pending episodes.

        Failed episodes receive individual trajectory-focused analysis;
        successful episodes are batched together.

        Returns:
            Number of insights generated
        """
        if not self.reflector or not self._pending_episodes:
            return 0

        episodes = self._pending_episodes.copy()
        self._pending_episodes.clear()

        all_insights: list = []

        # Single-failure analysis
        failed = [ep for ep in episodes if not ep.success]
        succeeded = [ep for ep in episodes if ep.success]

        for ep in failed:
            try:
                insight = await self.reflector.reflect_on_failure(ep)
                if insight is not None:
                    all_insights.append(insight)
            except Exception as e:
                logger.error(f"Single-failure reflection failed for episode {ep.id}: {e}")

        # Batch reflection on successful episodes
        if succeeded:
            all_insights.extend(await self.reflector.reflect(succeeded))

        for insight in all_insights:
            embedding = await self.embedder.embed(insight.content)
            await self.store.add(insight, embedding)

        if self.reflection_scheduler:
            self.reflection_scheduler.mark_reflection_complete()

        return len(all_insights)

    def set_llm_client(self, llm_client: Any) -> None:
        """Set or update the LLM client for reflection.

        Args:
            llm_client: The LLM client to use
        """
        self.llm_client = llm_client
        if llm_client and not self.reflector:
            self._reflection_temperature = getattr(llm_client, 'default_temperature', get_settings().agent_temperature)
            self.reflector = MemoryReflector(llm_client=llm_client, reflection_temperature=self._reflection_temperature)
            self.reflection_scheduler = ReflectionScheduler()
            self.enable_reflection = True
            logger.info("Reflection enabled with new LLM client")
