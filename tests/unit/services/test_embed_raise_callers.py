"""What the callers do now that a missing embedding raises."""

import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.document import Document, DocumentChunk
from app.services import embedding_service as service_module
from app.services import search_service as search_module
from app.utils.circuit_breaker import get_breaker

DIM = 1024
GOOD = [0.03125] * DIM


# --- embed server ---------------------------------------------------------------


@pytest.fixture
def embed_server(monkeypatch):
    """start(load) -> TestClient on the real app with the real EmbeddingService."""
    get_breaker("embedding").__init__("embedding")
    from embed_server import main

    clients = []

    def start(load):
        service = object.__new__(service_module.EmbeddingService)
        service.__init__()
        monkeypatch.setattr(service_module, "SentenceTransformer", load)
        monkeypatch.setattr(main, "svc", service)
        monkeypatch.setattr(main, "batcher", main.DynamicBatcher())
        client = TestClient(main.app)
        clients.append(client)
        return client.__enter__()

    yield start
    for client in clients:
        client.__exit__(None, None, None)
    get_breaker("embedding").__init__("embedding")


def no_model(*args, **kwargs):
    raise OSError("no model files")


def fake_model(*args, **kwargs):
    return SimpleNamespace(
        encode=lambda texts, **k: np.full((len(texts), DIM), 0.03125, np.float32)
    )


def test_server_without_a_model_answers_503(embed_server):
    client = embed_server(no_model)
    assert client.post("/embed", json={"texts": ["a"]}).status_code == 503
    assert client.post("/embed-query", json={"text": "a"}).status_code == 503
    assert client.post("/embed-query", json={"text": " "}).status_code == 503
    assert client.get("/health").json()["model_loaded"] is False


def test_server_with_a_model(embed_server):
    client = embed_server(fake_model)
    assert client.post("/embed", json={"texts": ["a", " "]}).json() == [GOOD] * 2
    assert client.post("/embed", json={"texts": []}).json() == []
    assert client.post("/embed-query", json={"text": "a"}).json() == GOOD
    for blank in ("", " \n"):
        response = client.post("/embed-query", json={"text": blank})
        assert response.status_code == 422
        assert isinstance(response.json(), dict)


# --- search -----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["semantic_search", "article_semantic_search"])
@pytest.mark.parametrize("query", ["", "  ", "\n"])
async def test_blank_query_has_no_semantic_results_and_no_error(
    monkeypatch, name, query
):
    """An error would make hybrid_search roll back the caller's session."""
    service = MagicMock(can_embed=True)
    service.encode_query.side_effect = ValueError("blank")
    monkeypatch.setattr(search_module, "embedding_service", service)
    cache = MagicMock()
    cache.get_embedding.return_value = [0.0] * DIM  # cached before the upgrade
    monkeypatch.setattr(search_module, "SearchCache", cache)
    db = AsyncMock()
    search = search_module.HybridSearchService()
    assert await getattr(search, name)(query=query, db=db) == []
    db.execute.assert_not_awaited()


async def test_hybrid_search_with_a_blank_query_does_not_roll_back(monkeypatch):
    monkeypatch.setattr(search_module, "embedding_service", MagicMock(can_embed=True))
    search = search_module.HybridSearchService()
    for name in (
        "keyword_search",
        "_filename_search",
        "article_keyword_search",
        "tag_search",
    ):
        monkeypatch.setattr(search, name, AsyncMock(return_value=[]))
    db = AsyncMock()
    result = await search.hybrid_search(query=" ", db=db, rerank=False)
    assert result["results"] == []
    db.rollback.assert_not_awaited()


# --- reprocess_all.py --embeddings-only -------------------------------------------


@pytest.fixture
def reprocess(monkeypatch):
    """The real script on SQLite; tables are made from the mapped column names."""
    engine = create_engine("sqlite://", poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def attach(connection, _):
        connection.execute("ATTACH ':memory:' AS sowknow")

    with engine.begin() as connection:
        for model in (Document, DocumentChunk):
            columns = ", ".join(f'"{c.name}"' for c in model.__table__.columns)
            connection.execute(
                text(f"CREATE TABLE {model.__table__.fullname} ({columns})")
            )
    stub = SimpleNamespace(SessionLocal=sessionmaker(engine))
    monkeypatch.setitem(sys.modules, "app.database", stub)
    monkeypatch.delitem(sys.modules, "scripts.reprocess_all", raising=False)
    monkeypatch.syspath_prepend(str(Path(__file__).parents[3] / "backend" / "scripts"))
    monkeypatch.delitem(sys.modules, "reprocess_all", raising=False)
    import reprocess_all

    monkeypatch.setattr(sys, "argv", ["reprocess_all.py", "--embeddings-only"])

    def run(chunks, encode):
        document = str(uuid.uuid4())
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO sowknow.documents (id, original_filename, status, bucket,"
                    " language, chunk_count, embedding_generated)"
                    " VALUES (:id, 'SECRET-FILE', 'indexed', 'public', 'fr', :n, 0)"
                ),
                {"id": document, "n": chunks},
            )
            for index in range(chunks):
                connection.execute(
                    text(
                        "INSERT INTO sowknow.document_chunks (id, document_id, chunk_index, chunk_text)"
                        " VALUES (:id, :doc, :index, 'SECRET-TEXT')"
                    ),
                    {"id": str(uuid.uuid4()), "doc": document, "index": index},
                )
        if encode is not None:
            service = SimpleNamespace(encode=encode)
            monkeypatch.setattr(service_module, "embedding_service", service)
        try:
            reprocess_all.main()
            code = 0
        except SystemExit as exc:
            code = exc.code
        with engine.connect() as connection:
            flag = connection.execute(
                text("SELECT embedding_generated FROM sowknow.documents")
            ).scalar()
            vectors = connection.execute(
                text(
                    "SELECT embedding_vector FROM sowknow.document_chunks ORDER BY chunk_index"
                )
            ).scalars()
            return code, bool(flag), [v and any(json.loads(v)) for v in vectors]

    yield run
    sys.modules.pop("reprocess_all", None)
    engine.dispose()


def test_reprocess_without_a_model_changes_nothing(reprocess, monkeypatch, capsys):
    get_breaker("embedding").__init__("embedding")
    monkeypatch.setattr(service_module, "SentenceTransformer", None)
    service = object.__new__(service_module.EmbeddingService)
    service.__init__()
    monkeypatch.setattr(service_module, "embedding_service", service)
    code, flag, vectors = reprocess(3, None)
    assert (code, flag, vectors) == (1, False, [None] * 3)
    assert "SECRET-TEXT" not in capsys.readouterr().out


def failing_on_second_batch():
    calls = []

    def encode(texts, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("down")
        return [GOOD] * len(texts)

    return encode


@pytest.mark.parametrize(
    "encode, embedded",
    [
        (failing_on_second_batch(), 8),
        (lambda texts, **k: [[0.0] * DIM for _ in texts], 0),
        (lambda texts, **k: [GOOD] * (len(texts) - 1), 0),
        (lambda texts, **k: [GOOD] * (len(texts) - 1) + [[0.0] * DIM], 0),
    ],
    ids=["second-batch-fails", "zeros", "one-missing", "one-zero"],
)
def test_reprocess_never_marks_a_failed_document(reprocess, encode, embedded):
    code, flag, vectors = reprocess(10, encode)
    assert (code, flag) == (1, False)
    assert vectors == [True] * embedded + [None] * (10 - embedded)


def test_reprocess_success(reprocess):
    code, flag, vectors = reprocess(10, lambda texts, **k: [GOOD] * len(texts))
    assert (code, flag, vectors) == (0, True, [True] * 10)
