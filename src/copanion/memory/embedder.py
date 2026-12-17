"""OpenAI-based embedding generation."""

import hashlib
import os
from typing import Any, Dict, List, Optional, Union

from loguru import logger
from copanion.utils.azure_auth import token_scope_for_endpoint

try:
    from openai import AsyncOpenAI, AsyncAzureOpenAI
except ImportError:
    AsyncOpenAI = None
    AsyncAzureOpenAI = None


class OpenAIEmbedder:
    """Generate embeddings using OpenAI's text-embedding-3-small model.
    
    Supports three authentication modes:
    - Standard OpenAI with API Key
    - Azure OpenAI with API Key
    - Azure OpenAI with Entra ID (Azure AD)
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = "text-embedding-3-small",
        base_url: Optional[str] = None,
        cache_size: int = 1000,
        dimensions: int = 1536,
        api_type: Optional[str] = None,
        azure_api_version: str = "2024-12-01-preview",
        # Chunking settings
        chunk_max_size: int = 1000,
        chunk_min_size: int = 100,
        chunk_overlap: int = 100,
    ):
        """Initialize the embedder.

        Args:
            api_key: OpenAI API key (not needed for Entra ID auth)
            model: Embedding model to use
            base_url: API endpoint URL (works for both OpenAI and Azure)
            cache_size: Maximum number of embeddings to cache
            dimensions: Embedding dimensions (1536 for text-embedding-3-small)
            api_type: Authentication type - "EntraID" or "APIKey"
            azure_api_version: Azure API version (only for Azure endpoints)
            chunk_max_size: Maximum characters per chunk for long text embedding
            chunk_min_size: Minimum characters per chunk
            chunk_overlap: Overlap between chunks for context continuity
        """
        if AsyncOpenAI is None:
            raise ImportError("openai package is required. Install with: pip install openai")

        self.model = model
        self.dimensions = dimensions
        self.cache_size = cache_size
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "None")
        self.base_url = base_url or os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
        self.api_type = api_type or os.getenv("API_TYPE", "APIKey")
        self.azure_api_version = azure_api_version
        
        # Chunking settings
        self.chunk_max_size = chunk_max_size
        self.chunk_min_size = chunk_min_size
        self.chunk_overlap = chunk_overlap

        # Initialize client based on API type
        if self.api_type == "EntraID":
            self._init_entra_id_client()
        elif self.api_type == "APIKey":
            self._init_api_key_client()
        else:
            raise ValueError(f"Invalid API_TYPE: {self.api_type}. Must be 'EntraID' or 'APIKey'")

        # Simple LRU-style cache
        self._cache: Dict[str, List[float]] = {}
        self._cache_order: List[str] = []

        # Retry policy for transient embedding failures (e.g. an
        # OpenAI-compatible endpoint intermittently returning HTTP 200 with an
        # empty data array, or a transient network/rate-limit error).
        self._max_retries = 3
        self._retry_base_delay = 0.5

        logger.debug(f"OpenAI embedder initialized with model: {model}, api_type: {self.api_type}")

    def _init_entra_id_client(self) -> None:
        """Initialize client with Entra ID (Azure AD) authentication."""
        use_v1 = self.base_url.rstrip("/").endswith("/openai/v1")
        static_token = os.getenv("AZURE_OPENAI_TOKEN", "").strip()
        if static_token:
            if use_v1:
                self.client = AsyncOpenAI(base_url=self.base_url, api_key=static_token)
                return
            self.client = AsyncAzureOpenAI(
                azure_endpoint=self.base_url,
                azure_ad_token=static_token,
                api_version=self.azure_api_version,
            )
            logger.debug(
                "Initialized Azure OpenAI embedder with an injected Entra token "
                f"(endpoint: {self.base_url})"
            )
            return

        try:
            from azure.identity import (
                AzureCliCredential,
                ChainedTokenCredential,
                ManagedIdentityCredential,
                get_bearer_token_provider,
            )
        except ImportError:
            raise ImportError(
                "azure-identity package is required for Entra ID authentication. "
                "Install with: pip install azure-identity"
            )

        credential = ChainedTokenCredential(
            AzureCliCredential(),
            ManagedIdentityCredential(),
        )
        token_provider = get_bearer_token_provider(
            credential,
            token_scope_for_endpoint(self.base_url)
        )

        if use_v1:
            async def async_token_provider():
                return token_provider()

            self.client = AsyncOpenAI(
                base_url=self.base_url, api_key=async_token_provider,
            )
            return

        self.client = AsyncAzureOpenAI(
            azure_endpoint=self.base_url,
            azure_ad_token_provider=token_provider,
            api_version=self.azure_api_version,
        )
        logger.debug(f"Initialized Azure OpenAI embedder with Entra ID authentication (endpoint: {self.base_url})")

    def _init_api_key_client(self) -> None:
        """Initialize client with API Key authentication."""
        if not self.api_key:
            raise ValueError("OPENAI_API_KEY is required for APIKey authentication")

        # Check if using Azure endpoint
        if (not self.base_url.rstrip("/").endswith("/openai/v1")
                and ("azure" in self.base_url.lower() or "cognitiveservices" in self.base_url.lower())):
            # Azure OpenAI with API Key
            self.client = AsyncAzureOpenAI(
                azure_endpoint=self.base_url,
                api_key=self.api_key,
                api_version=self.azure_api_version,
            )
            logger.debug(f"Initialized Azure OpenAI embedder with API Key authentication (endpoint: {self.base_url})")
        else:
            # Standard OpenAI with API Key
            self.client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
            )
            logger.debug(f"Initialized OpenAI embedder with API Key authentication (base_url: {self.base_url})")

    def _get_cache_key(self, text: str) -> str:
        """Generate a cache key for text."""
        return hashlib.md5(text.encode()).hexdigest()

    def _add_to_cache(self, key: str, embedding: List[float]) -> None:
        """Add embedding to cache with LRU eviction."""
        if key in self._cache:
            # Move to end (most recently used)
            self._cache_order.remove(key)
            self._cache_order.append(key)
            return

        # Add new entry
        self._cache[key] = embedding
        self._cache_order.append(key)

        # Evict oldest if over capacity
        while len(self._cache) > self.cache_size:
            oldest_key = self._cache_order.pop(0)
            del self._cache[oldest_key]

    async def embed(self, text: str) -> List[float]:
        """Generate embedding for a single text.

        For long texts, uses chunking and averages the embeddings.

        Args:
            text: Text to embed

        Returns:
            Embedding vector
        """
        # Check cache first
        cache_key = self._get_cache_key(text)
        if cache_key in self._cache:
            logger.debug("Embedding cache hit")
            return self._cache[cache_key]

        # For long texts, use chunking instead of simple truncation
        max_chars = 8000  # Safe limit for most embedding models
        if len(text) > max_chars:
            return await self._embed_long_text(text, max_chars)

        try:
            response = await self._create_embedding(text)
            embedding = response.data[0].embedding

            # Cache the result
            self._add_to_cache(cache_key, embedding)

            return embedding

        except Exception as e:
            logger.error(self._embedding_error_message(e))
            raise

    async def _create_embedding(self, input_payload: Union[str, List[str]]) -> Any:
        """Call the embeddings API with bounded retry on transient failures.

        Some OpenAI-compatible endpoints (notably OpenRouter) intermittently
        return HTTP 200 with an empty ``data`` array even for a valid embedding
        model, which the SDK surfaces as ``No embedding data received``. Network
        blips, rate limits, and 5xx responses are likewise transient. Retry a
        few times with exponential backoff before propagating the error.
        """
        import asyncio

        last_error: Optional[Exception] = None
        for attempt in range(self._max_retries + 1):
            try:
                return await self.client.embeddings.create(
                    input=input_payload,
                    model=self.model,
                )
            except Exception as e:  # noqa: BLE001 - re-raised after retries
                last_error = e
                if attempt < self._max_retries and self._is_transient_embedding_error(e):
                    delay = self._retry_base_delay * (2 ** attempt)
                    logger.warning(
                        f"Transient embedding failure for model '{self.model}' "
                        f"(attempt {attempt + 1}/{self._max_retries + 1}); "
                        f"retrying in {delay:.1f}s: {e}"
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
        # Defensive: loop always returns or raises, but satisfy type checkers.
        assert last_error is not None
        raise last_error

    @staticmethod
    def _is_transient_embedding_error(error: Exception) -> bool:
        """Heuristically decide whether an embedding error is worth retrying."""
        text = str(error).lower()
        transient_markers = (
            "no embedding data received",
            "timeout",
            "timed out",
            "connection",
            "rate limit",
            "429",
            "500",
            "502",
            "503",
            "504",
            "temporarily",
            "overloaded",
        )
        return any(marker in text for marker in transient_markers)

    def _embedding_error_message(self, error: Exception) -> str:
        """Build an actionable error message for embedding failures.

        Some OpenAI-compatible endpoints (e.g. OpenRouter) accept the
        ``/embeddings`` request but return an empty ``data`` array when the
        configured model id is not a valid embedding model for that endpoint.
        The SDK surfaces this as a generic ``No embedding data received``
        ValueError, which is hard to diagnose. Detect that case and name the
        offending model + endpoint so the misconfiguration is obvious.
        """
        text = str(error)
        if "No embedding data received" in text:
            return (
                f"Embedding generation failed: endpoint returned no data for model "
                f"'{self.model}' at base_url '{self.base_url}'. This usually means the "
                f"model id is not a valid embedding model for this endpoint. "
                f"Set MEMORY_EMBEDDING_MODEL to a supported embedding model "
                f"(e.g. 'openai/text-embedding-3-small' for OpenRouter, "
                f"'text-embedding-3-small' for OpenAI)."
            )
        return f"Embedding generation failed: {text}"

    async def _embed_long_text(self, text: str, max_chunk_size: int = 8000) -> List[float]:
        """Embed long text by chunking and averaging embeddings.
        
        This preserves more information than simple truncation.
        
        Args:
            text: Long text to embed
            max_chunk_size: Maximum characters per chunk (overridden by self.chunk_max_size)
            
        Returns:
            Averaged embedding vector
        """
        from copanion.memory.chunker import TextChunker
        
        # Check cache first for the full text
        cache_key = self._get_cache_key(text)
        if cache_key in self._cache:
            return self._cache[cache_key]
        
        # Use configured chunk settings
        effective_chunk_size = min(self.chunk_max_size, max_chunk_size)
        chunker = TextChunker(
            max_chunk_size=effective_chunk_size,
            min_chunk_size=self.chunk_min_size,
            overlap_size=self.chunk_overlap
        )
        chunks = chunker.chunk(text)
        
        logger.debug(f"Embedding long text ({len(text)} chars) in {len(chunks)} chunks")
        
        # Embed each chunk
        chunk_embeddings = []
        for chunk in chunks:
            try:
                response = await self._create_embedding(chunk.content)
                chunk_embeddings.append(response.data[0].embedding)
            except Exception as e:
                logger.error(f"Failed to embed chunk {chunk.index}: {self._embedding_error_message(e)}")
                raise
        
        # Average the embeddings (weighted by chunk length for better representation)
        if len(chunk_embeddings) == 1:
            final_embedding = chunk_embeddings[0]
        else:
            # Weight by chunk length
            weights = [len(c.content) for c in chunks]
            total_weight = sum(weights)
            
            # Initialize with zeros
            final_embedding = [0.0] * len(chunk_embeddings[0])
            
            for emb, weight in zip(chunk_embeddings, weights):
                normalized_weight = weight / total_weight
                for i in range(len(final_embedding)):
                    final_embedding[i] += emb[i] * normalized_weight
        
        # Cache the result
        self._add_to_cache(cache_key, final_embedding)
        
        return final_embedding

    async def embed_batch(self, texts: List[str]) -> List[List[float]]:
        """Generate embeddings for multiple texts.

        For long texts, uses chunking and averaging.

        Args:
            texts: List of texts to embed

        Returns:
            List of embedding vectors
        """
        if not texts:
            return []

        max_chars = 8000
        results: List[Optional[List[float]]] = [None] * len(texts)
        
        # Process each text - use chunking for long texts
        short_texts_to_embed: List[tuple[int, str]] = []
        
        for i, text in enumerate(texts):
            cache_key = self._get_cache_key(text)
            if cache_key in self._cache:
                results[i] = self._cache[cache_key]
            elif len(text) > max_chars:
                # Long text - use chunking method
                results[i] = await self._embed_long_text(text, max_chars)
            else:
                short_texts_to_embed.append((i, text))

        # Batch embed short texts
        if short_texts_to_embed:
            batch_size = 100  # OpenAI batch limit
            for batch_start in range(0, len(short_texts_to_embed), batch_size):
                batch = short_texts_to_embed[batch_start:batch_start + batch_size]
                batch_texts = [t[1] for t in batch]

                try:
                    response = await self._create_embedding(batch_texts)

                    for j, embedding_data in enumerate(response.data):
                        original_idx = batch[j][0]
                        embedding = embedding_data.embedding
                        results[original_idx] = embedding

                        # Cache the result
                        cache_key = self._get_cache_key(batch_texts[j])
                        self._add_to_cache(cache_key, embedding)

                except Exception as e:
                    logger.error(f"Batch embedding failed: {self._embedding_error_message(e)}")
                    raise

        return [r for r in results if r is not None]

    def clear_cache(self) -> None:
        """Clear the embedding cache."""
        self._cache.clear()
        self._cache_order.clear()
        logger.debug("Embedding cache cleared")

    @property
    def cache_stats(self) -> Dict[str, Any]:
        """Get cache statistics."""
        return {
            "size": len(self._cache),
            "max_size": self.cache_size,
            "hit_rate": "N/A",  # Would need to track hits/misses
        }
