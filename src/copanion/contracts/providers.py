"""Layer C · Substrate provider contracts.

Providers are the *resources the harness composes* — the LLM endpoint,
embeddings, the memory store, procedural experience, companion identity, tool
backends, and external capability adapters (MCP). They answer "what does the
agent run on", and they are the components swapped most often (Chroma →
PGVector, OpenAI → Anthropic, add an MCP server).

Each protocol below is ``@runtime_checkable`` and declares only the *current*
public surface of the concrete class that already implements it, so conformance
is structural and requires no edits to the implementations:

    ModelProvider        ← copanion.llm.openai_client.OpenAIClient
    EmbeddingProvider    ← copanion.memory.embedder.OpenAIEmbedder
    MemoryProvider       ← copanion.memory.manager.MemoryManager
    ToolProvider         ← copanion.tools.base.BaseTool  (and every tool)
    CapabilityAdapter    ← copanion.mcp.manager.MCPManager

``ExperienceProvider`` and ``IdentityProvider`` are forward-looking seams whose
concrete conformance is finalized in a later phase (the procedural-experience
and companion-identity subsystems); they are declared here so the vocabulary is
complete and bootstrap can type against them.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Protocol, runtime_checkable


@runtime_checkable
class ToolProvider(Protocol):
    """A callable capability exposed to the LLM.

    Matches ``copanion.tools.base.BaseTool``: a name, a description, a JSON
    input schema, and an async ``execute``. MCP tools conform via
    ``MCPProxyTool``, so native and remote tools are interchangeable.
    """

    @property
    def name(self) -> str: ...

    @property
    def description(self) -> str: ...

    @property
    def input_schema(self) -> Dict[str, Any]: ...

    async def execute(self, **kwargs: Any) -> str: ...


@runtime_checkable
class ModelProvider(Protocol):
    """The LLM gateway — provider-neutral chat completion + token estimation.

    Matches ``OpenAIClient.call`` (OpenAI/Azure/aggregator-compatible). Swapping
    vendors means providing another object with this surface.
    """

    async def call(
        self,
        system_prompt: str,
        messages: List[Dict[str, str]],
        tools: Optional[List[Dict[str, Any]]] = ...,
        temperature: Optional[float] = ...,
        max_tokens: Optional[int] = ...,
        response_format: Optional[Dict[str, Any]] = ...,
        cache_policy: Optional[Any] = ...,
        thinking_policy: Optional[Any] = ...,
    ) -> Dict[str, Any]: ...

    def estimate_tokens(self, text: str) -> int: ...

    def validate_config(self) -> bool: ...


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Text → vector embeddings.

    Matches ``OpenAIEmbedder``. Kept separate from ``ModelProvider`` because the
    embedding endpoint/model is configured and swapped independently of the
    chat model.
    """

    async def embed(self, text: str) -> List[float]: ...

    async def embed_batch(self, texts: List[str]) -> List[List[float]]: ...


@runtime_checkable
class MemoryProvider(Protocol):
    """Episodic + semantic long-term memory store.

    Matches the current public surface of ``MemoryManager``. The harness calls
    these; the concrete provider owns the backend (ChromaDB today). Replacing
    the store means implementing this protocol — the agent loop is untouched.
    """

    async def store_episode(self, *args: Any, **kwargs: Any) -> Any: ...

    async def retrieve(self, *args: Any, **kwargs: Any) -> Any: ...

    async def retrieve_for_context(self, *args: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class MemoryStore(Protocol):
    """The vector-store backend behind ``MemoryManager`` (Phase 4 seam).

    This is a **consumer-driven** contract: it declares exactly the methods
    ``MemoryManager`` invokes on its store, so any object satisfying it is a
    drop-in backend. ``MemoryManager`` orchestrates *when* to read/write and
    how to rank (Layer B); the store owns *where* vectors live (Layer C).
    Swapping ChromaDB for PGVector / LanceDB / an in-memory fake requires no
    change to the orchestration logic.

    Matches ``ChromaMemoryStore``. (That class also exposes ``get`` /
    ``delete`` / ``count``, but those are not part of the manager seam, so
    they are intentionally omitted here — a backend need not implement them.)
    """

    async def add(self, memory: Any, embedding: List[float]) -> str: ...

    async def query(self, query_embedding: List[float], *args: Any, **kwargs: Any) -> Any: ...

    async def update(self, *args: Any, **kwargs: Any) -> Any: ...

    async def clear(self, memory_type: Any = ...) -> None: ...

    async def get_all(self, *args: Any, **kwargs: Any) -> Any: ...

    def get_stats(self) -> Dict[str, Any]: ...




@runtime_checkable
class ExperienceProvider(Protocol):
    """Procedural memory — distilled, reusable lessons from past runs.

    Distinct from ``MemoryProvider`` because its write path is deliberate
    extraction (batched, deduped) rather than per-turn episodic capture.
    Forward-looking seam; concrete conformance finalized in a later phase.
    """

    async def retrieve(self, query: str, *, k: int = ...) -> Any: ...


@runtime_checkable
class IdentityProvider(Protocol):
    """Companion identity / relationship state (the "soul").

    Supplies a compact summary injected into every system prompt and accepts
    durable updates to relationship/identity sections. Forward-looking seam;
    concrete conformance finalized in a later phase.
    """

    def exists(self) -> bool: ...


@runtime_checkable
class CapabilityAdapter(Protocol):
    """An external system that contributes tools to the agent (e.g. MCP).

    Matches ``MCPManager``: discover/expose remote tools as ``ToolProvider``
    instances, report readiness, and shut down cleanly. New capability backends
    (workflow engines, plugin hosts) plug in the same way.
    """

    def get_tools(self, *args: Any, **kwargs: Any) -> List[Any]: ...

    def is_initialized(self) -> bool: ...

    async def shutdown(self) -> None: ...
