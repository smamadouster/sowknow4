"""documents.embedding_generated on a real PostgreSQL + pgvector.

Skipped unless TEST_PG_URL is set. Everything happens in a throwaway database that
is created on that server and dropped afterwards; no existing database is touched.
"""

import json
import os
import sys
import threading
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.models.document import Document, DocumentChunk
from app.models.pipeline import PipelineStage
from app.services import embed_client
from app.tasks import pipeline_tasks
from app.tasks.document_tasks import generate_embeddings
from app.tasks.embedding_tasks import (
    generate_embeddings_batch,
    recompute_embeddings_for_document,
)

TEST_PG_URL = os.getenv("TEST_PG_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_PG_URL, reason="TEST_PG_URL is not set"),
]

DIM = 1024
GOOD = [0.5] + [0.0] * (DIM - 1)
FRESH = [0.03125] * DIM
ZERO = [0.0] * DIM


@pytest.fixture(scope="module")
def pg_url():
    name = f"embedding_flag_{uuid.uuid4().hex[:12]}"
    admin = create_engine(TEST_PG_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {name}"))
    url = make_url(TEST_PG_URL).set(database=name)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE EXTENSION vector"))
            connection.execute(text("CREATE SCHEMA sowknow"))
            # The mapped columns, with production's indexes instead of the models' outdated ones.
            metadata = MetaData()
            for model in (Document, DocumentChunk, PipelineStage):
                model.__table__.to_metadata(metadata).indexes.clear()
            metadata.create_all(connection)
            connection.execute(
                text(
                    "CREATE INDEX ON sowknow.document_chunks USING hnsw (embedding_vector vector_cosine_ops)"
                )
            )
        yield url.render_as_string(hide_password=False)
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


@pytest.fixture
def pg(pg_url, monkeypatch):
    """Engine for assertions; the tasks get their own through a stub of app.database."""
    engine = create_engine(pg_url)
    stub = SimpleNamespace(SessionLocal=sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setitem(sys.modules, "app.database", stub)
    observer = create_engine(pg_url, isolation_level="AUTOCOMMIT")
    execute(observer, "TRUNCATE sowknow.documents CASCADE")
    yield observer
    observer.dispose()
    engine.dispose()


def execute(engine, sql, **params):
    with engine.connect() as connection:
        result = connection.execute(text(sql), params)
        return result.all() if result.returns_rows else result.rowcount


def add_document(engine, vectors, flag=False, path="f"):
    document_id = uuid.uuid4()
    execute(
        engine,
        "INSERT INTO sowknow.documents (id, filename, original_filename, file_path, bucket, status, size, mime_type,"
        " embedding_generated, source_file_available, pipeline_stage)"
        " VALUES (:id, 'f', 'f', :path, 'public', 'processing', 1, 'x', :flag, true, 'chunked')",
        id=document_id,
        path=path,
        flag=flag,
    )
    for index, vector in enumerate(vectors):
        execute(
            engine,
            "INSERT INTO sowknow.document_chunks (id, document_id, chunk_index, chunk_text, embedding_vector)"
            " VALUES (:id, :doc, :index, :text, CAST(:vector AS vector))",
            id=uuid.uuid4(),
            doc=document_id,
            index=index,
            text=f"t{index}",
            vector=json.dumps(vector) if vector else None,
        )
    return str(document_id)


def state(engine):
    """(flag, norm of every vector in chunk order)"""
    (flag,) = execute(engine, "SELECT embedding_generated FROM sowknow.documents")
    norms = execute(
        engine,
        "SELECT vector_norm(embedding_vector) FROM sowknow.document_chunks ORDER BY chunk_index",
    )
    return flag[0], [n[0] for n in norms]


def use(monkeypatch, bad=(), hook=lambda texts: None):
    def encode(texts, batch_size):
        hook(texts)
        return [ZERO if t in bad else FRESH for t in texts]

    service = SimpleNamespace(can_embed=True, encode=encode)
    monkeypatch.setattr(embed_client, "embedding_service", service)


def test_embed_stage(pg, monkeypatch):
    document = add_document(pg, [GOOD, None, ZERO, None])
    monkeypatch.setattr(pipeline_tasks, "EMBED_CHUNK_CAP", 2)
    use(monkeypatch, bad={"t3"})
    pipeline_tasks._run_embed(document)
    assert state(pg) == (False, [0.5, 1.0, 1.0, None])
    use(monkeypatch)
    pipeline_tasks._run_embed(document)
    assert state(pg) == (True, [0.5, 1.0, 1.0, 1.0])


def test_embed_stage_keeps_a_vector_filled_meanwhile(pg, monkeypatch):
    """For example by the repair tool."""
    document = add_document(pg, [None, None])

    def fill(texts):
        execute(
            pg,
            "UPDATE sowknow.document_chunks SET embedding_vector = CAST(:v AS vector) WHERE chunk_index = 0",
            v=json.dumps(GOOD),
        )

    use(monkeypatch, hook=fill)
    pipeline_tasks._run_embed(document)
    assert state(pg) == (True, [0.5, 1.0])


def test_recompute(pg, monkeypatch):
    document = add_document(pg, [GOOD] + [None] * 8, flag=True)
    use(monkeypatch, bad={"t8"})
    recompute_embeddings_for_document.run(document)
    assert state(pg) == (False, [1.0] * 8 + [None])
    use(monkeypatch)
    recompute_embeddings_for_document.run(document)
    assert state(pg) == (True, [1.0] * 9)


def test_chunking_again_clears_the_flag(pg, tmp_path, monkeypatch):
    # The real module creates its directories under /data at import
    storage = SimpleNamespace(decrypt_bytes_lenient=lambda data: data)
    monkeypatch.setitem(
        sys.modules,
        "app.services.storage_service",
        SimpleNamespace(storage_service=storage),
    )
    # Its tokenizer is downloaded; only the database work matters here
    chunks = [{"text": f"t{n}", "index": n, "metadata": {}} for n in range(2)]
    chunker = SimpleNamespace(chunk_document=lambda text, document_id: chunks)
    monkeypatch.setitem(
        sys.modules,
        "app.services.chunking_service",
        SimpleNamespace(chunking_service=chunker),
    )
    (tmp_path / "doc.txt").write_text("Bonjour. " * 50)
    document = add_document(pg, [GOOD], flag=True, path=str(tmp_path / "doc"))
    pipeline_tasks._run_chunk(document)
    flag, norms = state(pg)
    assert (flag, norms) == (False, [None, None])


def test_marking_waits_for_a_chunk_stage_in_progress(pg, monkeypatch):
    """Chunks replaced by a transaction that commits while the flag is being decided."""
    document = add_document(pg, [None])
    use(monkeypatch)
    rechunk = pg.connect().execution_options(isolation_level="READ COMMITTED")
    worker = threading.Thread(target=pipeline_tasks._run_embed, args=(document,))
    try:
        # What _run_chunk does last, not committed yet
        rechunk.execute(
            text("UPDATE sowknow.documents SET embedding_generated = false")
        )
        worker.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not execute(
            pg,
            "SELECT 1 FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'",
        ):
            time.sleep(0.05)
        assert state(pg)[1] == [1.0]
        rechunk.execute(
            text("UPDATE sowknow.document_chunks SET embedding_vector = NULL")
        )
        rechunk.commit()
        worker.join(30)
        assert not worker.is_alive()
    finally:
        rechunk.close()
    assert state(pg) == (False, [None])


# --- the real EmbedClient over a fake HTTP transport, and the real stage tasks --------


@pytest.fixture
def server(monkeypatch):
    """answer(texts) -> httpx.Response; returns the list of requests received."""

    def start(answer):
        requests = []

        def handler(request):
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "healthy"})
            requests.append(json.loads(request.content)["texts"])
            return answer(requests[-1])

        client = embed_client.EmbedClient()
        client._client = httpx.Client(transport=httpx.MockTransport(handler))
        client._health_client = client._client
        monkeypatch.setattr(embed_client, "embedding_service", client)
        monkeypatch.setattr(embed_client.time, "sleep", lambda seconds: None)
        return requests

    return start


def spoiled_by(bad, how):
    """A healthy server, except for requests containing a *bad* text."""

    def answer(texts):
        if not bad & set(texts):
            return httpx.Response(200, json=[FRESH] * len(texts))
        vectors = [how.get("vector", FRESH) if t in bad else FRESH for t in texts]
        if "status" in how:
            return httpx.Response(how["status"], json={"detail": "x"})
        if "missing" in how:
            vectors.pop()
        return httpx.Response(200, text=json.dumps(vectors))  # NaN is allowed here

    return answer


@pytest.mark.parametrize(
    "how",
    [
        {"vector": ZERO},
        {"vector": [float("nan")] * DIM},
        {"vector": [0.1] * 768},
        {"vector": None},
        {"missing": 1},
        {"status": 500},  # what a server does with NaN, which JSON cannot carry
    ],
    ids=["zero", "nan", "dimension", "null", "count", "http500"],
)
@pytest.mark.parametrize("bad", [{"t3"}, {f"t{n}" for n in range(2, 12)}])
def test_bad_chunks_among_good_ones(pg, server, how, bad):
    document = add_document(pg, [None] * 40, flag=True)
    requests = server(spoiled_by(bad, how))
    for _ in range(2):  # doing the stage again changes nothing
        pipeline_tasks.embed_stage.run(document)
        flag, norms = state(pg)
        assert flag is False
        assert [n is None for n in norms] == [f"t{n}" in bad for n in range(40)]
        ((status, error),) = execute(
            pg, "SELECT status::text, pipeline_error FROM sowknow.documents"
        )
        assert (status, error) == ("processing", None)
        stages = execute(pg, "SELECT status::text FROM sowknow.pipeline_stages")
        assert [s[0].lower() for s in stages] == ["completed"]
    pipeline_tasks._run_index(document)
    assert execute(pg, "SELECT status::text FROM sowknow.documents") == [("indexed",)]
    assert len(requests) < 40 + 12 * len(bad)

    server(spoiled_by(set(), {}))
    pipeline_tasks.embed_stage.run(document)
    assert state(pg) == (True, [pytest.approx(1)] * 40)


@pytest.mark.parametrize(
    "answer",
    [
        lambda texts: httpx.Response(503, json={}),
        lambda texts: httpx.Response(200, json=[]),
        lambda texts: httpx.Response(200, json=[ZERO] * len(texts)),
        lambda texts: httpx.Response(200, json=[[0.1] * 768] * len(texts)),
    ],
    ids=["503", "count", "zeros", "dimension"],
)
def test_a_server_broken_for_every_text_is_left_to_the_stage_retry(pg, server, answer):
    document = add_document(pg, [None] * 40)
    requests = server(answer)
    with pytest.raises(RuntimeError):
        pipeline_tasks._run_embed(document)
    assert state(pg) == (False, [None] * 40)
    assert len(requests) <= 4


@pytest.mark.parametrize(
    "task", [generate_embeddings_batch, generate_embeddings], ids=["batch", "document"]
)
@pytest.mark.parametrize(
    "how",
    [{"vector": ZERO}, {"vector": [0.1] * 768}, {"missing": 1}, {"status": 500}],
    ids=["zero", "dimension", "count", "http500"],
)
def test_the_other_writers_store_no_unusable_vector(pg, server, task, how):
    add_document(pg, [None, GOOD, None])
    server(spoiled_by({"t1"}, how))
    ids = execute(pg, "SELECT id FROM sowknow.document_chunks ORDER BY chunk_index")
    result = task.run([str(i[0]) for i in ids])
    assert (result["successful"], result["failed"]) == (2, 1)
    assert [e["chunk_id"] for e in result["errors"]] == [str(ids[1][0])]
    assert state(pg)[1] == [pytest.approx(1), 0.5, pytest.approx(1)]


def test_recompute_loses_only_the_bad_chunk(pg, server):
    document = add_document(pg, [None] * 10, flag=True)
    server(spoiled_by({"t1"}, {"status": 500}))
    result = recompute_embeddings_for_document.run(document)
    assert (result["chunks_updated"], result["chunks_failed"]) == (9, 1)
    assert state(pg)[0] is False
