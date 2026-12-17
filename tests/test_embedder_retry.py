"""Tests for OpenAIEmbedder transient-failure retry and error messaging.

Some OpenAI-compatible endpoints (notably OpenRouter) intermittently return an
HTTP 200 response with an empty ``data`` array even for a valid embedding model.
The SDK surfaces this as ``ValueError("No embedding data received")``. The
embedder must (a) treat such failures as transient and retry with backoff, and
(b) emit an actionable error message if retries are exhausted.
"""

import pytest

from copanion.memory.embedder import OpenAIEmbedder


def test_embedder_uses_injected_entra_token(monkeypatch):
    captured = {}

    def fake_client(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setenv("AZURE_OPENAI_TOKEN", "short-lived-token")
    monkeypatch.setattr("copanion.memory.embedder.AsyncAzureOpenAI", fake_client)
    monkeypatch.setattr(
        "azure.identity.ChainedTokenCredential",
        lambda *args, **kwargs: pytest.fail("credential chain must not be constructed"),
    )

    OpenAIEmbedder(
        model="text-embedding-3-small",
        base_url="https://example.cognitiveservices.azure.com",
        api_type="EntraID",
    )

    assert captured["azure_ad_token"] == "short-lived-token"
    assert "azure_ad_token_provider" not in captured


def _make_embedder(max_retries: int = 3):
    """Build an embedder instance without touching the real OpenAI client."""
    e = OpenAIEmbedder.__new__(OpenAIEmbedder)
    e.model = "openai/text-embedding-3-small"
    e.base_url = "https://openrouter.ai/api/v1"
    e._max_retries = max_retries
    e._retry_base_delay = 0.0  # no real sleeping in tests
    e._cache = {}
    e._cache_order = []
    e.cache_size = 100
    return e


class _Emb:
    def __init__(self, vec):
        self.embedding = vec


class _Resp:
    def __init__(self, data):
        self.data = data


class _FlakyClient:
    """Client that fails ``fail_times`` then returns a valid response."""

    def __init__(self, fail_times, exc):
        self._fail_times = fail_times
        self._exc = exc
        self.calls = 0
        self.embeddings = self

    async def create(self, input, model):  # noqa: A002 - mirror SDK signature
        self.calls += 1
        if self.calls <= self._fail_times:
            raise self._exc
        if isinstance(input, list):
            return _Resp([_Emb([0.1] * 4) for _ in input])
        return _Resp([_Emb([0.1] * 4)])


@pytest.mark.parametrize(
    "error,expected",
    [
        (ValueError("No embedding data received"), True),
        (Exception("Request timed out"), True),
        (Exception("Connection reset by peer"), True),
        (Exception("HTTP 429 rate limit exceeded"), True),
        (Exception("502 Bad Gateway"), True),
        (Exception("model is temporarily overloaded"), True),
        (Exception("invalid api key"), False),
        (Exception("model_not_found"), False),
    ],
)
def test_transient_classifier(error, expected):
    assert OpenAIEmbedder._is_transient_embedding_error(error) is expected


@pytest.mark.asyncio
async def test_embed_retries_then_succeeds():
    e = _make_embedder(max_retries=3)
    e.client = _FlakyClient(fail_times=2, exc=ValueError("No embedding data received"))
    vec = await e.embed("hello world")
    assert vec == [0.1] * 4
    assert e.client.calls == 3  # 2 failures + 1 success


@pytest.mark.asyncio
async def test_embed_exhausts_retries_and_raises_actionable():
    e = _make_embedder(max_retries=3)
    e.client = _FlakyClient(fail_times=99, exc=ValueError("No embedding data received"))
    with pytest.raises(ValueError):
        await e.embed("hello world")
    assert e.client.calls == 4  # 1 initial + 3 retries

    msg = e._embedding_error_message(ValueError("No embedding data received"))
    assert "MEMORY_EMBEDDING_MODEL" in msg
    assert e.model in msg
    assert e.base_url in msg


@pytest.mark.asyncio
async def test_non_transient_error_not_retried():
    e = _make_embedder(max_retries=3)
    e.client = _FlakyClient(fail_times=99, exc=Exception("invalid api key"))
    with pytest.raises(Exception):
        await e.embed("hello world")
    assert e.client.calls == 1  # no retries for non-transient errors


@pytest.mark.asyncio
async def test_embed_batch_retries_then_succeeds():
    e = _make_embedder(max_retries=3)
    e.client = _FlakyClient(fail_times=1, exc=ValueError("No embedding data received"))
    vecs = await e.embed_batch(["a", "b", "c"])
    assert vecs == [[0.1] * 4] * 3
    assert e.client.calls == 2  # 1 failure + 1 success for the batch


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["static", "refresh", "APIKey"])
async def test_v1_embedding_request_path_and_auth(monkeypatch, auth):
    import httpx
    from openai import AsyncOpenAI

    requests = []
    tokens = iter(["token-one", "token-two"])

    async def handler(request):
        requests.append(request)
        return httpx.Response(200, json={
            "object": "list", "model": "text-embedding-3-small_1",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        })

    def client_factory(**kwargs):
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))

    monkeypatch.setattr("copanion.memory.embedder.AsyncOpenAI", client_factory)
    monkeypatch.setattr("copanion.memory.embedder.AsyncAzureOpenAI",
                        lambda **kw: pytest.fail("v1 must not use Azure transport"))
    monkeypatch.delenv("AZURE_OPENAI_TOKEN", raising=False)
    if auth == "static":
        monkeypatch.setenv("AZURE_OPENAI_TOKEN", "token-one")
    elif auth == "refresh":
        monkeypatch.setattr("azure.identity.ChainedTokenCredential", lambda *a: object())
        monkeypatch.setattr("azure.identity.get_bearer_token_provider",
                            lambda *a: lambda: next(tokens))

    embedder = OpenAIEmbedder(
        base_url="https://example.cognitiveservices.azure.com/openai/v1/",
        model="text-embedding-3-small_1",
        api_type="APIKey" if auth == "APIKey" else "EntraID",
        api_key="token-one",
    )
    try:
        assert await embedder.embed("first") == [0.1, 0.2]
        assert await embedder.embed("second") == [0.1, 0.2]
    finally:
        await embedder.client.close()
    assert all(str(r.url) == "https://example.cognitiveservices.azure.com/openai/v1/embeddings"
               for r in requests)
    assert requests[0].headers["Authorization"] == "Bearer token-one"
    assert requests[1].headers["Authorization"] == (
        "Bearer token-two" if auth == "refresh" else "Bearer token-one")
