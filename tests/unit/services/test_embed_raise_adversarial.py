"""Adversarial checks for "raise, never return a made-up vector".

The real EmbedClient talks to the real embed server app, so what is tested is the whole
chain a worker or a search goes through, for both server backends.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.services import (
    embed_client,
    embedding_service,
    embedding_service_onnx,
    search_service,
    semantic_cache,
)
from app.utils.circuit_breaker import get_breaker

DIM = 1024
METHODS = {
    "encode": lambda s: s.encode(["text"]),
    "encode_single": lambda s: s.encode_single("text"),
    "encode_query": lambda s: s.encode_query("text"),
    "encode_async": lambda s: asyncio.run(s.encode_async(["text"])),
}


@pytest.fixture(autouse=True)
def closed_breaker(monkeypatch):
    get_breaker("embedding").__init__("embedding")
    monkeypatch.setattr(embed_client.time, "sleep", lambda seconds: None)
    yield
    get_breaker("embedding").__init__("embedding")


def refuse(*args, **kwargs):
    raise OSError("no model files")


@pytest.fixture
def chain(monkeypatch):
    """connect(svc) -> EmbedClient wired to the server app running that service."""
    from embed_server import main

    opened = []

    def connect(svc, lifespan=True):
        monkeypatch.setattr(main, "svc", svc)
        monkeypatch.setattr(main, "batcher", main.DynamicBatcher())
        server = TestClient(main.app, raise_server_exceptions=False)
        if lifespan:
            server.__enter__()
            opened.append(server)

        def forward(request):
            answer = server.post(
                request.url.path, json=json.loads(request.content or "null")
            )
            return httpx.Response(answer.status_code, content=answer.content)

        client = embed_client.EmbedClient()
        client._client = httpx.Client(transport=httpx.MockTransport(forward))
        return client

    yield connect
    for server in opened:
        server.__exit__(None, None, None)


def torch_service(monkeypatch, loader):
    monkeypatch.setattr(embedding_service, "SentenceTransformer", loader)
    service = object.__new__(embedding_service.EmbeddingService)
    service.__init__()
    return service


@pytest.mark.parametrize("method", METHODS)
def test_chain_raises_when_the_torch_model_did_not_load(chain, monkeypatch, method):
    client = chain(torch_service(monkeypatch, refuse))
    with pytest.raises(RuntimeError, match="503"):
        METHODS[method](client)


@pytest.mark.parametrize("method", METHODS)
def test_chain_raises_when_the_onnx_session_is_gone(chain, monkeypatch, method):
    monkeypatch.setattr(embedding_service_onnx.ort, "InferenceSession", refuse)
    client = chain(embedding_service_onnx.EmbeddingServiceONNX(), lifespan=False)
    with pytest.raises(RuntimeError, match="503"):
        METHODS[method](client)


@pytest.mark.parametrize("method", METHODS)
def test_chain_raises_when_the_model_breaks_while_running(chain, monkeypatch, method):
    broken = SimpleNamespace(encode=refuse)
    client = chain(torch_service(monkeypatch, lambda *a, **k: broken))
    with pytest.raises(RuntimeError, match="500"):
        METHODS[method](client)


def test_onnx_raises_when_the_session_fails_while_running():
    service = embedding_service_onnx.EmbeddingServiceONNX()
    service._tokenizer = lambda texts, **k: {
        "input_ids": np.ones((len(texts), 3)),
        "attention_mask": np.ones((len(texts), 3)),
    }
    service._session = SimpleNamespace(run=refuse)
    for call in (lambda: service.encode(["a"]), lambda: service.encode_query("a")):
        with pytest.raises(OSError):
            call()


@pytest.fixture
def failing_client(monkeypatch):
    """can_embed says yes (cached health), every request then fails."""

    def build(answer):
        client = embed_client.EmbedClient()
        client._client = httpx.Client(transport=httpx.MockTransport(answer))
        client._health_ok, client._health_checked_at = True, float("inf")
        monkeypatch.setattr(search_service, "embedding_service", client)
        monkeypatch.setattr(semantic_cache, "embedding_service", client)
        return client

    return build


def timeout(request):
    raise httpx.ReadTimeout("slow")


@pytest.mark.parametrize("answer", [lambda request: httpx.Response(503), timeout])
@pytest.mark.parametrize("query", ["contrat", " "])
async def test_search_still_answers_with_keywords(
    failing_client, monkeypatch, answer, query
):
    failing_client(answer)
    cache = MagicMock()
    cache.get_embedding.return_value = None
    monkeypatch.setattr(search_service, "SearchCache", cache)
    search = search_service.HybridSearchService()
    hit = search_service.SearchResult(
        chunk_id="c",
        document_id="d",
        document_name="n",
        document_bucket="public",
        chunk_text="t",
        chunk_index=0,
        page_number=None,
        semantic_score=0.0,
        keyword_score=0.9,
        final_score=0.9,
    )
    monkeypatch.setattr(search, "keyword_search", AsyncMock(return_value=[hit]))
    for name in ("_filename_search", "article_keyword_search", "tag_search"):
        monkeypatch.setattr(search, name, AsyncMock(return_value=[]))
    result = await search.hybrid_search(query=query, db=AsyncMock(), rerank=False)
    assert [r.chunk_id for r in result["results"]] == ["c"]
    cache.set_embedding.assert_not_called()  # nothing invented is remembered


@pytest.mark.parametrize("answer", [lambda request: httpx.Response(503), timeout])
@pytest.mark.parametrize("query", ["contrat", " ", "?!"])
async def test_semantic_cache_neither_fails_nor_stores(
    failing_client, monkeypatch, answer, query
):
    failing_client(answer)
    redis = MagicMock()
    cache = semantic_cache.SemanticCache()
    monkeypatch.setattr(cache, "_get_redis", lambda: redis)
    assert await cache.get(query, "m", "t") is None
    await cache.set(query, "m", "t", "answer")
    redis.pipeline.assert_not_called()
