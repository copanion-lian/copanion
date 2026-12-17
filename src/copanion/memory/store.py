"""ChromaDB-based vector store for memory persistence."""

import asyncio
import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from copanion.memory.types import (
    EpisodicMemory,
    MemoryChunk,
    MemoryEntry,
    MemoryType,
    RelationshipMemory,
    RetrievedMemory,
    SemanticMemory,
)

try:
    import chromadb
    from chromadb.config import Settings as ChromaSettings
    from chromadb.api.types import EmbeddingFunction, Documents, Embeddings
except ImportError:
    chromadb = None
    ChromaSettings = None
    EmbeddingFunction = None
    Documents = list
    Embeddings = list


class NoOpEmbeddingFunction:
    """Dummy embedding function to prevent ChromaDB from using default ONNX model.
    
    We provide embeddings externally via OpenAI. This function returns empty
    embeddings for operations that don't need them (like metadata-only updates).
    """
    
    @staticmethod
    def name() -> str:
        """Return embedding function name (required by ChromaDB 1.4+)."""
        return "noop"
    
    def __call__(self, input: Documents) -> Embeddings:
        """Return empty embeddings - we provide them externally for add/query.
        
        For update operations that only change metadata, ChromaDB may still
        call this function. We return empty list to avoid errors.
        """
        # Return empty embeddings - this allows metadata-only updates to work
        # For actual embedding needs, we provide embeddings externally
        return []


class ChromaMemoryStore:
    """Vector store using ChromaDB with SQLite persistence."""

    # Collection names for different memory types
    EPISODIC_COLLECTION = "episodic_memories"
    SEMANTIC_COLLECTION = "semantic_memories"
    CHUNK_COLLECTION = "memory_chunks"  # For fine-grained retrieval
    RELATIONSHIP_COLLECTION = "relationship_memories"  # Companion relationship facts
    # Archive-only: full task transcripts persisted for future study/audit.
    # This collection is NEVER included in similarity retrieval (it is absent
    # from ``_get_collection`` and from ``query``'s collection list), so
    # archived transcripts can never leak back into the agent's working memory.
    ARCHIVE_COLLECTION = "full_history_archive"

    # Archive entries are never queried by vector; a fixed 1-d placeholder
    # embedding is stored only to satisfy ChromaDB's ``add()`` contract.
    _ARCHIVE_DUMMY_EMBEDDING = [0.0]

    def __init__(
        self,
        persist_directory: str = "./memory_store",
        embedding_function: Optional[Any] = None,
        metadata_max_length: int = 500,
    ):
        """Initialize ChromaDB store.

        Args:
            persist_directory: Directory for SQLite persistence
            embedding_function: Optional custom embedding function
            metadata_max_length: Maximum length for metadata string fields
        """
        self.metadata_max_length = metadata_max_length
        if chromadb is None:
            raise ImportError("chromadb package is required. Install with: pip install chromadb")

        self.persist_directory = persist_directory

        # Ensure directory exists
        os.makedirs(persist_directory, exist_ok=True)

        # Initialize ChromaDB with persistence
        self.client = chromadb.PersistentClient(
            path=persist_directory,
            settings=ChromaSettings(
                anonymized_telemetry=False,
                allow_reset=True,
            ),
        )

        # We'll provide embeddings externally (from OpenAI)
        # Use NoOpEmbeddingFunction to prevent ChromaDB from downloading default ONNX model
        self._embedding_function = NoOpEmbeddingFunction()
        self._collections: Dict[str, Any] = {}

        logger.info(f"ChromaDB store initialized at: {persist_directory}")

        # Register an idempotent close so SIGKILL/SIGTERM/atexit release
        # the underlying SQLite write lock. Without this a crashed agent
        # can block the next startup with "database is locked" errors.
        try:
            from copanion.core import cleanup as _cleanup_mod
            _cleanup_mod.register(
                f"chromadb-{persist_directory}",
                self.close,
            )
        except Exception:
            pass

    def close(self) -> None:
        """Release the ChromaDB client. Idempotent and non-raising."""
        client = getattr(self, "client", None)
        if client is None:
            return
        self.client = None  # type: ignore[assignment]
        self._collections = {}
        # ChromaDB 0.4+ exposes an internal ``_system`` component stack
        # that owns the SQLite connection; calling stop() flushes and
        # releases the lock. Older versions just rely on GC — try the
        # explicit path but tolerate its absence.
        system = getattr(client, "_system", None)
        if system is not None and hasattr(system, "stop"):
            try:
                system.stop()
            except Exception:
                logger.debug("ChromaDB system.stop() raised", exc_info=True)

    def _get_collection(self, memory_type: MemoryType) -> Any:
        """Get or create a collection for the given memory type."""
        collection_name = {
            MemoryType.EPISODIC: self.EPISODIC_COLLECTION,
            MemoryType.SEMANTIC: self.SEMANTIC_COLLECTION,
            MemoryType.CHUNK: self.CHUNK_COLLECTION,
            MemoryType.RELATIONSHIP: self.RELATIONSHIP_COLLECTION,
        }.get(memory_type, self.EPISODIC_COLLECTION)

        if collection_name not in self._collections:
            self._collections[collection_name] = self.client.get_or_create_collection(
                name=collection_name,
                metadata={"hnsw:space": "cosine"},  # Use cosine similarity
                embedding_function=self._embedding_function,  # Prevent default ONNX model
            )

        return self._collections[collection_name]

    def _get_archive_collection(self) -> Any:
        """Get/create the archive-only collection (excluded from retrieval).

        Kept separate from ``_get_collection`` on purpose: nothing in the
        retrieval path resolves this collection, so archived full-history
        transcripts are never returned by similarity search.
        """
        if self.ARCHIVE_COLLECTION not in self._collections:
            self._collections[self.ARCHIVE_COLLECTION] = self.client.get_or_create_collection(
                name=self.ARCHIVE_COLLECTION,
                embedding_function=self._embedding_function,
            )
        return self._collections[self.ARCHIVE_COLLECTION]

    async def archive_full_history(
        self,
        *,
        archive_id: str,
        document: str,
        metadata: Dict[str, Any],
    ) -> Optional[str]:
        """Persist a full task transcript into the archive-only collection.

        Write-only provenance storage: the archive collection is never included
        in similarity retrieval, so archived transcripts never re-enter the
        agent's working-memory context. Best-effort and non-fatal — returns the
        archive id on success, or ``None`` on failure.
        """
        return await asyncio.to_thread(
            self._archive_full_history_sync,
            archive_id=archive_id,
            document=document,
            metadata=metadata,
        )

    def _archive_full_history_sync(
        self,
        *,
        archive_id: str,
        document: str,
        metadata: Dict[str, Any],
    ) -> Optional[str]:
        try:
            collection = self._get_archive_collection()
            collection.add(
                ids=[archive_id],
                embeddings=[list(self._ARCHIVE_DUMMY_EMBEDDING)],
                documents=[document],
                metadatas=[metadata],
            )
            logger.debug(
                f"Archived full history {archive_id} to {self.ARCHIVE_COLLECTION}"
            )
            return archive_id
        except Exception as e:
            logger.warning(f"Failed to archive full history {archive_id}: {e}")
            return None

    @staticmethod
    def _is_empty_index_error(exc: Exception) -> bool:
        """True for Chroma/HNSW errors caused by an empty or unbuilt index.

        Chroma can emit low-level "Nothing found on disk" messages for
        collections that are valid but have no HNSW segment yet. For
        retrieval, that is semantically just "no memories", so callers
        should not see a warning or recovery loop.
        """
        text = str(exc).lower()
        return (
            "nothing found on disk" in text
            or ("hnsw" in text and ("segment" in text or "reader" in text))
        )

    async def add(
        self,
        memory: MemoryEntry,
        embedding: List[float],
    ) -> str:
        """Add a memory entry to the store.

        Args:
            memory: Memory entry to store
            embedding: Pre-computed embedding vector

        Returns:
            Memory ID
        """
        return await asyncio.to_thread(self._add_sync, memory, embedding)

    def _add_sync(
        self,
        memory: MemoryEntry,
        embedding: List[float],
    ) -> str:
        collection = self._get_collection(memory.memory_type)

        # Prepare metadata (ChromaDB only supports simple types)
        metadata = {
            "memory_type": memory.memory_type.value,
            "importance": memory.importance,
            "created_at": memory.created_at.isoformat(),
            "last_accessed": memory.last_accessed.isoformat(),
            "access_count": memory.access_count,
            "tags": json.dumps(memory.tags),
        }

        # Add type-specific metadata
        if isinstance(memory, EpisodicMemory):
            metadata.update({
                "task": memory.task[:self.metadata_max_length],  # Truncate for metadata limits
                "success": memory.success,
                "tool_calls_count": memory.tool_calls_count,
                "duration_seconds": memory.duration_seconds,
            })
        elif isinstance(memory, SemanticMemory):
            metadata.update({
                "category": memory.category,
                "confidence": memory.confidence,
                "source_episode_ids": json.dumps(memory.source_episode_ids),
            })
        elif isinstance(memory, MemoryChunk):
            metadata.update({
                "parent_id": memory.parent_id,
                "parent_task": memory.parent_task[:self.metadata_max_length],  # Truncate for metadata limits
                "chunk_index": memory.chunk_index,
                "total_chunks": memory.total_chunks,
                "parent_success": memory.parent_success,
            })
        elif isinstance(memory, RelationshipMemory):
            metadata.update({
                "category": memory.category,
                "emotional_weight": memory.emotional_weight,
                "is_sensitive": memory.is_sensitive,
                "verified": memory.verified,
                "persona_at_time": memory.persona_at_time,
            })

        # Store full memory data as document
        document = json.dumps(memory.to_dict())

        collection.add(
            ids=[memory.id],
            embeddings=[embedding],
            documents=[document],
            metadatas=[metadata],
        )

        logger.debug(f"Added memory {memory.id} to {memory.memory_type.value} collection")
        return memory.id

    async def query(
        self,
        query_embedding: List[float],
        memory_type: Optional[MemoryType] = None,
        k: int = 5,
        min_similarity: float = 0.0,
        filter_metadata: Optional[Dict[str, Any]] = None,
    ) -> List[Tuple[MemoryEntry, float]]:
        """Query memories by similarity.

        Args:
            query_embedding: Query embedding vector
            memory_type: Optional filter by memory type
            k: Number of results to return
            min_similarity: Minimum similarity threshold (0-1)
            filter_metadata: Optional metadata filters

        Returns:
            List of (memory, similarity_score) tuples
        """
        return await asyncio.to_thread(
            self._query_sync,
            query_embedding,
            memory_type,
            k,
            min_similarity,
            filter_metadata,
        )

    def _query_sync(
        self,
        query_embedding: List[float],
        memory_type: Optional[MemoryType] = None,
        k: int = 5,
        min_similarity: float = 0.0,
        filter_metadata: Optional[Dict[str, Any]] = None,
    ) -> List[Tuple[MemoryEntry, float]]:
        results: List[Tuple[MemoryEntry, float]] = []

        # Determine which collections to query
        if memory_type:
            collections_to_query = [(memory_type, self._get_collection(memory_type))]
        else:
            # No type specified — query all standard collections
            collections_to_query = [
                (MemoryType.EPISODIC, self._get_collection(MemoryType.EPISODIC)),
                (MemoryType.SEMANTIC, self._get_collection(MemoryType.SEMANTIC)),
                (MemoryType.CHUNK, self._get_collection(MemoryType.CHUNK)),
            ]

        for mem_type, collection in collections_to_query:
            try:
                try:
                    if collection.count() == 0:
                        continue
                except Exception as e:
                    if self._is_empty_index_error(e):
                        logger.debug(
                            f"Memory collection {mem_type.value} has no queryable index yet"
                        )
                        continue
                    raise

                # Build where filter
                where_filter = None
                if filter_metadata:
                    where_filter = filter_metadata

                query_result = collection.query(
                    query_embeddings=[query_embedding],
                    n_results=k,
                    where=where_filter,
                    include=["documents", "metadatas", "distances"],
                )

                # Process results
                if query_result and query_result.get("ids") and query_result["ids"][0]:
                    for i, doc in enumerate(query_result["documents"][0]):
                        # ChromaDB returns distances, convert to similarity
                        # For cosine distance: similarity = 1 - distance
                        distance = query_result["distances"][0][i]
                        similarity = 1 - distance

                        if similarity >= min_similarity:
                            # Parse memory from document
                            memory_data = json.loads(doc)

                            # Reconstruct appropriate memory type
                            if mem_type == MemoryType.EPISODIC:
                                memory = EpisodicMemory.from_dict(memory_data)
                            elif mem_type == MemoryType.SEMANTIC:
                                memory = SemanticMemory.from_dict(memory_data)
                            elif mem_type == MemoryType.CHUNK:
                                memory = MemoryChunk.from_dict(memory_data)
                            elif mem_type == MemoryType.RELATIONSHIP:
                                memory = RelationshipMemory.from_dict(memory_data)
                            else:
                                memory = MemoryEntry.from_dict(memory_data)

                            results.append((memory, similarity))

            except Exception as e:
                if self._is_empty_index_error(e):
                    logger.debug(
                        f"Query skipped for empty/unbuilt memory collection {mem_type.value}: {e}"
                    )
                else:
                    logger.warning(f"Query failed for collection {mem_type.value}: {e}")

        # Sort by similarity and return top k
        results.sort(key=lambda x: x[1], reverse=True)
        return results[:k]

    async def get(self, memory_id: str, memory_type: MemoryType) -> Optional[MemoryEntry]:
        """Get a specific memory by ID.

        Args:
            memory_id: Memory ID
            memory_type: Memory type (to select collection)

        Returns:
            Memory entry or None
        """
        return await asyncio.to_thread(self._get_sync, memory_id, memory_type)

    def _get_sync(
        self,
        memory_id: str,
        memory_type: MemoryType,
    ) -> Optional[MemoryEntry]:
        collection = self._get_collection(memory_type)

        try:
            result = collection.get(
                ids=[memory_id],
                include=["documents"],
            )

            if result and result.get("documents") and result["documents"]:
                memory_data = json.loads(result["documents"][0])
                if memory_type == MemoryType.EPISODIC:
                    return EpisodicMemory.from_dict(memory_data)
                elif memory_type == MemoryType.SEMANTIC:
                    return SemanticMemory.from_dict(memory_data)
                else:
                    return MemoryEntry.from_dict(memory_data)

        except Exception as e:
            logger.error(f"Failed to get memory {memory_id}: {e}")

        return None

    async def update(
        self,
        memory: MemoryEntry,
        embedding: Optional[List[float]] = None,
    ) -> bool:
        """Update an existing memory.

        Args:
            memory: Updated memory entry
            embedding: Optional new embedding (required if updating document content)

        Returns:
            True if successful
        """
        return await asyncio.to_thread(self._update_sync, memory, embedding)

    def _update_sync(
        self,
        memory: MemoryEntry,
        embedding: Optional[List[float]] = None,
    ) -> bool:
        collection = self._get_collection(memory.memory_type)

        try:
            # ChromaDB requires consistent lengths for IDs/embeddings/documents
            # If no embedding provided, only update metadata (for access tracking)
            if embedding:
                # Full update with new embedding
                collection.update(
                    ids=[memory.id],
                    embeddings=[embedding],
                    documents=[json.dumps(memory.to_dict())],
                    metadatas=[{
                        "memory_type": memory.memory_type.value,
                        "importance": memory.importance,
                        "last_accessed": memory.last_accessed.isoformat(),
                        "access_count": memory.access_count,
                    }],
                )
            else:
                # Metadata-only update (for access count tracking)
                collection.update(
                    ids=[memory.id],
                    metadatas=[{
                        "memory_type": memory.memory_type.value,
                        "importance": memory.importance,
                        "last_accessed": memory.last_accessed.isoformat(),
                        "access_count": memory.access_count,
                    }],
                )

            logger.debug(f"Updated memory {memory.id}")
            return True

        except Exception as e:
            logger.error(f"Failed to update memory {memory.id}: {e}")
            return False

    async def delete(self, memory_id: str, memory_type: MemoryType) -> bool:
        """Delete a memory.

        Args:
            memory_id: Memory ID to delete
            memory_type: Memory type

        Returns:
            True if successful
        """
        return await asyncio.to_thread(self._delete_sync, memory_id, memory_type)

    def _delete_sync(self, memory_id: str, memory_type: MemoryType) -> bool:
        collection = self._get_collection(memory_type)

        try:
            collection.delete(ids=[memory_id])
            logger.debug(f"Deleted memory {memory_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to delete memory {memory_id}: {e}")
            return False

    async def get_all(
        self,
        memory_type: MemoryType,
        limit: int = 100,
        offset: int = 0,
    ) -> List[MemoryEntry]:
        """Get all memories of a type.

        Args:
            memory_type: Memory type to retrieve
            limit: Maximum number to return
            offset: Offset for pagination

        Returns:
            List of memories
        """
        return await asyncio.to_thread(
            self._get_all_sync,
            memory_type,
            limit,
            offset,
        )

    def _get_all_sync(
        self,
        memory_type: MemoryType,
        limit: int = 100,
        offset: int = 0,
    ) -> List[MemoryEntry]:
        collection = self._get_collection(memory_type)

        try:
            # ChromaDB doesn't have direct pagination, we get all and slice
            result = collection.get(
                include=["documents"],
                limit=limit,
                offset=offset,
            )

            memories = []
            if result and result.get("documents"):
                for doc in result["documents"]:
                    memory_data = json.loads(doc)
                    if memory_type == MemoryType.EPISODIC:
                        memories.append(EpisodicMemory.from_dict(memory_data))
                    elif memory_type == MemoryType.SEMANTIC:
                        memories.append(SemanticMemory.from_dict(memory_data))
                    elif memory_type == MemoryType.RELATIONSHIP:
                        memories.append(RelationshipMemory.from_dict(memory_data))
                    else:
                        memories.append(MemoryEntry.from_dict(memory_data))

            return memories

        except Exception as e:
            logger.error(f"Failed to get all memories: {e}")
            return []

    async def count(self, memory_type: Optional[MemoryType] = None) -> int:
        """Count memories.

        Args:
            memory_type: Optional filter by type

        Returns:
            Number of memories
        """
        return await asyncio.to_thread(self._count_sync, memory_type)

    def _count_sync(self, memory_type: Optional[MemoryType] = None) -> int:
        total = 0

        if memory_type:
            collection = self._get_collection(memory_type)
            total = collection.count()
        else:
            for mt in [MemoryType.EPISODIC, MemoryType.SEMANTIC]:
                try:
                    collection = self._get_collection(mt)
                    total += collection.count()
                except Exception:
                    pass

        return total

    async def clear(self, memory_type: Optional[MemoryType] = None) -> None:
        """Clear memories.

        Args:
            memory_type: Optional filter by type (None = clear all)
        """
        await asyncio.to_thread(self._clear_sync, memory_type)

    def _clear_sync(self, memory_type: Optional[MemoryType] = None) -> None:
        if memory_type:
            collection_name = {
                MemoryType.EPISODIC: self.EPISODIC_COLLECTION,
                MemoryType.SEMANTIC: self.SEMANTIC_COLLECTION,
            }.get(memory_type)

            if collection_name:
                try:
                    self.client.delete_collection(collection_name)
                    if collection_name in self._collections:
                        del self._collections[collection_name]
                    logger.info(f"Cleared {collection_name} collection")
                except Exception as e:
                    logger.warning(f"Failed to clear collection: {e}")
        else:
            # Clear all collections
            for mt in [MemoryType.EPISODIC, MemoryType.SEMANTIC]:
                self._clear_sync(mt)

    def get_stats(self) -> Dict[str, Any]:
        """Get storage statistics."""
        stats = {
            "persist_directory": self.persist_directory,
            "collections": {},
        }

        for mt in [MemoryType.EPISODIC, MemoryType.SEMANTIC]:
            try:
                collection = self._get_collection(mt)
                stats["collections"][mt.value] = {
                    "count": collection.count(),
                }
            except Exception:
                stats["collections"][mt.value] = {"count": 0}

        return stats
