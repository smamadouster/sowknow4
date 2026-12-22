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

import pytest
from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.models.document import Document, DocumentChunk
from app.services import embed_client
from app.tasks import pipeline_tasks
from app.tasks.embedding_tasks import recompute_embeddings_for_document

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
            for model in (Document, DocumentChunk):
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
