"""Adversarial checks of documents.embedding_generated on PostgreSQL (needs TEST_PG_URL).

Everything happens in a throwaway database, dropped afterwards. The first two tests come
from the adversarial tests of the repair tool, with their assertions unchanged.
"""

import json
import os
import random
import sys
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.models.document import Document, DocumentChunk
from app.models.pipeline import PipelineStage
from app.services import embed_client
from app.tasks import embedding_tasks, pipeline_tasks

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
    name = f"embedding_flag_adv_{uuid.uuid4().hex[:12]}"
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


def add_document(engine, chunks, flag=False):
    """chunks: list of (text, vector); ids ascend with the index."""
    document_id = uuid.uuid4()
    execute(
        engine,
        "INSERT INTO sowknow.documents (id, filename, original_filename, file_path, bucket, status, size,"
        " mime_type, embedding_generated, source_file_available, pipeline_stage)"
        " VALUES (:id, 'f', 'f', 'f', 'public', 'processing', 1, 'x', :flag, true, 'chunked')",
        id=document_id,
        flag=flag,
    )
    ids = sorted(uuid.uuid4() for _ in chunks)
    for index, (chunk_id, (chunk_text, vector)) in enumerate(
        zip(ids, chunks, strict=True)
    ):
        execute(
            engine,
            "INSERT INTO sowknow.document_chunks (id, document_id, chunk_index, chunk_text, embedding_vector)"
            " VALUES (:id, :doc, :index, :text, CAST(:vector AS vector))",
            id=chunk_id,
            doc=document_id,
            index=index,
            text=chunk_text,
            vector=json.dumps(vector) if vector else None,
        )
    return document_id, ids


def norms(engine):
    """Norm of every vector in id order; None for NULL."""
    return [
        r.n
        for r in execute(
            engine,
            "SELECT vector_norm(embedding_vector) AS n FROM sowknow.document_chunks ORDER BY id",
        )
    ]


def flag_of(engine, document):
    return execute(
        engine,
        "SELECT embedding_generated FROM sowknow.documents WHERE id = :id",
        id=document,
    )[0][0]


def test_embed_stage_does_not_overwrite_a_vector_filled_meanwhile(pg, monkeypatch):
    document, ids = add_document(pg, [("a", None), ("b", None)])

    def encode(texts, batch_size):
        execute(
            pg,
            "UPDATE sowknow.document_chunks SET embedding_vector = CAST(:v AS vector) WHERE id = :id",
            v=json.dumps(GOOD),
            id=ids[0],
        )
        return [FRESH] * len(texts)

    monkeypatch.setattr(
        embed_client,
        "embedding_service",
        SimpleNamespace(can_embed=True, encode=encode),
    )
    worker = threading.Thread(
        target=pipeline_tasks._run_embed, args=(str(document),), daemon=True
    )
    worker.start()
    worker.join(30)
    assert not worker.is_alive()
    assert norms(pg) == [0.5, 1.0]


def test_embed_stage_embeds_chunks_recreated_behind_its_window(pg, monkeypatch):
    document, ids = add_document(pg, [("a", None), ("b", None), ("c", None)])
    monkeypatch.setattr(pipeline_tasks, "EMBED_CHUNK_CAP", 1)
    calls = []

    def encode(texts, batch_size):
        calls.append(texts)
        if len(calls) == 3:  # chunk 0 is already done: a re-chunk replaces it
            execute(
                pg,
                "UPDATE sowknow.document_chunks SET id = gen_random_uuid(), embedding_vector = NULL WHERE id = :id",
                id=ids[0],
            )
        return [FRESH] * len(texts)

    monkeypatch.setattr(
        embed_client,
        "embedding_service",
        SimpleNamespace(can_embed=True, encode=encode),
    )
    pipeline_tasks._run_embed(str(document))
    assert norms(pg) == [1.0] * 3
    assert len(calls) == 4


# --- two embed servers, as in production ---------------------------------------


@pytest.fixture
def servers(monkeypatch):
    """answer(host, texts) -> httpx.Response, behind the real EmbedClient."""

    def start(answer):
        def handler(request):
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "healthy", "queue_depth": 0})
            return answer(request.url.host, json.loads(request.content)["texts"])

        monkeypatch.setenv("EMBED_SERVER_URL", "http://a:1,http://b:2")
        # Health data is only fresh for 5 s: in a real document most requests go to a random server
        monkeypatch.setattr(embed_client, "_HEALTH_DATA_FRESHNESS", -1.0)
        monkeypatch.setattr(embed_client.time, "sleep", lambda seconds: None)
        client = embed_client.EmbedClient()
        client._client = client._health_client = httpx.Client(
            transport=httpx.MockTransport(handler)
        )
        monkeypatch.setattr(embed_client, "embedding_service", client)

    return start


@pytest.mark.parametrize("chunks", [2, 40])
def test_one_broken_server_of_two_never_ends_with_a_healthy_chunk_given_up(
    pg, servers, chunks
):
    """Server b answers 500 to every text. Raising (stage retry) is fine, as on master.

    Completing the stage with a healthy chunk left empty is not: nothing tries it again.
    """
    lost = 0
    for seed in range(12):
        random.seed(seed)
        execute(pg, "TRUNCATE sowknow.documents CASCADE")
        document, _ = add_document(pg, [(f"t{n}", None) for n in range(chunks)])
        servers(
            lambda host, texts: (
                httpx.Response(500)
                if host == "b"
                else httpx.Response(200, json=[FRESH] * len(texts))
            )
        )
        try:
            pipeline_tasks._run_embed(str(document))
        except RuntimeError:
            continue
        lost += norms(pg).count(None)
    assert lost == 0


def test_a_flag_is_never_true_over_a_random_history(pg, servers):
    """Stages, recomputes and damage in random order: true always means every chunk has a vector."""
    rng = random.Random(3)
    bad = set()
    servers(
        lambda host, texts: httpx.Response(
            200, json=[ZERO if t in bad else FRESH for t in texts]
        )
    )
    document, ids = add_document(pg, [(f"t{n}", None) for n in range(5)])
    for _ in range(40):
        bad.clear()
        bad.update(rng.sample([f"t{n}" for n in range(5)], rng.choice([0, 0, 1, 5])))
        value = rng.choice([None, json.dumps(ZERO), json.dumps(GOOD)])
        execute(
            pg,
            "UPDATE sowknow.document_chunks SET embedding_vector = CAST(:v AS vector) WHERE id = :id",
            v=value,
            id=rng.choice(ids),
        )
        task = rng.choice(
            [
                pipeline_tasks._run_embed,
                embedding_tasks.recompute_embeddings_for_document.run,
            ]
        )
        try:
            task(str(document))
        except RuntimeError:
            assert not any(norms(pg))
        assert flag_of(pg, document) == all(norms(pg))


def dropping(error):
    """Servers that embed everything, except that a batch with chunk t3 gets no answer at all."""
    requests = []

    def answer(host, texts):
        requests.append(texts)
        if "t3" in texts:
            raise error("no answer")
        return httpx.Response(200, json=[FRESH] * len(texts))

    return answer, requests


@pytest.mark.parametrize(
    "error", [httpx.RemoteProtocolError, httpx.ReadError, httpx.ReadTimeout]
)
def test_a_chunk_that_gets_no_answer_fails_the_stage_visibly(pg, servers, error):
    """Ruling on FLAG-01: a dropped connection or a timeout is not isolated. The real stage
    task gives up after bounded retries: document in error, flag false, nothing stored.
    """
    answer, requests = dropping(error)
    servers(answer)
    document, _ = add_document(pg, [(f"t{n}", None) for n in range(10)])
    pipeline_tasks.embed_stage.apply(args=[str(document)])
    # At most 6 runs of the stage, each at most 3 tries on 2 servers
    assert 1 < len(requests) <= 36
    assert norms(pg) == [None] * 10
    assert flag_of(pg, document) is False
    stage = execute(
        pg, "SELECT status::text, error_message FROM sowknow.pipeline_stages"
    )
    assert [row.status.lower() for row in stage] == ["failed"]
    assert stage[0].error_message
    row = execute(pg, "SELECT status::text, pipeline_error FROM sowknow.documents")[0]
    assert row.status.lower() == "error" and row.pipeline_error


def test_the_repair_tool_fills_the_others_afterwards(pg, servers, capsys, monkeypatch):
    """Second half of the ruling; runs only where the audited repair tool is present."""
    schema = Path(__file__).parents[2] / "sql" / "repair_audit_schema.sql"
    if not schema.exists():
        pytest.skip("needs the repair tool with its audit tables")
    from app.services import embedding_repair

    statements = [
        line for line in schema.read_text().splitlines() if not line.startswith("\\")
    ]
    with pg.connect() as connection:
        connection.connection.cursor().execute("\n".join(statements))
    monkeypatch.setattr(
        sys.modules["app.database"], "sync_engine", create_engine(pg.url), raising=False
    )
    monkeypatch.setattr(embedding_repair.time, "sleep", lambda seconds: None)
    answer, _ = dropping(httpx.ReadError)
    servers(answer)
    document, ids = add_document(pg, [(f"t{n}", None) for n in range(10)])
    pipeline_tasks.embed_stage.apply(args=[str(document)])
    assert norms(pg) == [None] * 10
    capsys.readouterr()
    code = embedding_repair.main(["repair", "--apply", "--sleep", "0"])
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (code, summary["repaired"], summary["failed"]) == (1, 9, 1)
    assert [n is None for n in norms(pg)] == [n == 3 for n in range(10)]
    failed = execute(pg, "SELECT chunk_id, reason FROM sowknow.repair_failure")
    assert [tuple(row) for row in failed] == [(ids[3], "connection_lost")]
    assert flag_of(pg, document) is False
