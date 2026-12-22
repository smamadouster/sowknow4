"""Every writer of document_chunks.embedding_vector against a database with migration 040.

The real functions run; only the embedding model or server is faked. Skipped unless
TEST_PG_URL is set, see test_zero_vector_guard_pg.py.

Known defects of the callers that branch fix/embedding-flag-truth corrects are strict
xfails until it is merged: they turn into failures if they pass for another reason.
"""

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import numpy as np
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.models.pipeline import StageEnum
from app.services import embed_client, embedding_service
from app.tasks import document_tasks, embedding_tasks, pipeline_tasks

# Fixtures and helpers
from tests.integration.test_zero_vector_guard_pg import (  # noqa: F401
    BACKEND,
    FRESH,
    GOOD,
    ROUNDS_TO_ZERO,
    ZERO,
    add_document,
    assert_refused,
    execute,
    guarded_url,
    norms,
    pg,
    pytestmark,
    server,
    unguarded_url,
)

FLAG_TRUTH = hasattr(embedding_tasks, "refresh_embedding_flag")
known_flag_defect = pytest.mark.xfail(
    not FLAG_TRUTH, reason="fixed by fix/embedding-flag-truth", raises=AssertionError, strict=True
)
BAD = pytest.mark.parametrize("bad", [ZERO, ROUNDS_TO_ZERO], ids=["0", "1e-50"])


@pytest.fixture(params=["app_check", "no_app_check"] if FLAG_TRUTH else ["no_app_check"])
def app_check(request, monkeypatch):
    """With fix/embedding-flag-truth zeros are dropped before the write. Its check is also
    switched off here, to see what the code does when the database refuses a vector."""
    if FLAG_TRUTH and request.param == "no_app_check":
        monkeypatch.setattr(embedding_tasks, "is_usable_vector", lambda vector: True)
    return request.param == "app_check"


@pytest.fixture
def db(pg, monkeypatch):  # noqa: F811
    stub = SimpleNamespace(SessionLocal=sessionmaker(pg, expire_on_commit=False))
    monkeypatch.setitem(sys.modules, "app.database", stub)
    return pg


def use(monkeypatch, bad, where=("t2",), fail=False):
    """A fake embed server client: FRESH for every text, *bad* for the texts *where*."""
    calls = []

    def encode(texts, batch_size=32, show_progress=False):
        calls.append(texts)
        if fail:
            raise RuntimeError("Embed server unreachable")
        return [bad if t in where else FRESH for t in texts]

    monkeypatch.setattr(embed_client, "embedding_service", SimpleNamespace(can_embed=True, encode=encode))
    return calls


def flag(engine):
    return execute(engine, "SELECT embedding_generated FROM sowknow.documents")[0][0]


# --- pipeline embed stage ----------------------------------------------------------------


@BAD
def test_embed_stage_function(db, monkeypatch, app_check, bad):
    document, chunks = add_document(db, [None] * 4)
    use(monkeypatch, bad)
    if app_check:
        pipeline_tasks._run_embed(str(document))
        assert norms(db) == [1, 1, None, 1]
    else:
        with pytest.raises(IntegrityError) as caught:
            pipeline_tasks._run_embed(str(document))
        assert_refused(caught.value, chunks[2])
        assert norms(db) == [None] * 4  # the good vectors of the window are lost with it
    assert flag(db) is False
    use(monkeypatch, None, where=())
    pipeline_tasks._run_embed(str(document))
    assert norms(db) == [1] * 4 and flag(db) is True


def test_embed_stage_task_ends_and_does_not_complete(db, monkeypatch, app_check):
    """Through Celery, with its retries (eager: without the waits)."""
    if app_check:
        pytest.skip("the stage succeeds, see test_embed_stage_function")
    document, _ = add_document(db, [None] * 3)
    calls = use(monkeypatch, ZERO)
    result = pipeline_tasks.embed_stage.apply(args=[str(document)])
    assert result.failed()
    assert len(calls) == 6  # one try and max_retries=5, then it ends
    ((stage, status),) = execute(db, "SELECT stage::text, status::text FROM sowknow.pipeline_stages")
    assert stage.lower() == StageEnum.EMBEDDED.value.lower() and status.lower() != "completed"
    assert norms(db) == [None] * 3 and flag(db) is False


def test_embed_stage_server_failure(db, monkeypatch):
    document, _ = add_document(db, [None] * 3)
    use(monkeypatch, None, fail=True)
    with pytest.raises(RuntimeError, match="unreachable"):
        pipeline_tasks._run_embed(str(document))
    assert norms(db) == [None] * 3 and flag(db) is False


# --- recompute_embeddings_for_document ---------------------------------------------------


@BAD
@pytest.mark.parametrize("old", [None, ZERO], ids=["null", "zero"])
def test_recompute_reports_the_failure(db, monkeypatch, app_check, bad, old):
    """The error is logged and counted. 'old' zero: refused although the row was zero before."""
    document, _ = add_document(db, [old] * 4)
    before = norms(db)
    use(monkeypatch, bad)
    result = embedding_tasks.recompute_embeddings_for_document(str(document))
    if app_check:
        assert result["chunks_failed"] == 1 and norms(db) == [1, 1, before[2], 1]
    else:
        assert result["chunks_failed"] == 4 and norms(db) == before


@known_flag_defect
@pytest.mark.parametrize("old", [None, ZERO], ids=["null", "zero"])
def test_recompute_does_not_mark_the_document(db, monkeypatch, app_check, old):
    """Base: chunks count as updated before the commit, so the rolled back batch sets the flag."""
    document, _ = add_document(db, [old] * 4)
    use(monkeypatch, ZERO)
    embedding_tasks.recompute_embeddings_for_document(str(document))
    assert flag(db) is False


@known_flag_defect
def test_recompute_with_one_failed_batch_does_not_mark_the_document(db, monkeypatch, app_check):
    document, _ = add_document(db, [None] * 12)  # batches of 8
    use(monkeypatch, ZERO, where=("t2",))
    embedding_tasks.recompute_embeddings_for_document(str(document))
    assert norms(db)[8:] == [1] * 4 and None in norms(db)
    assert flag(db) is False


def test_recompute_server_failure(db, monkeypatch):
    document, _ = add_document(db, [None] * 3)
    calls = use(monkeypatch, None, fail=True)
    result = embedding_tasks.recompute_embeddings_for_document(str(document))
    assert len(calls) == 1 and result["chunks_failed"] == 3 and flag(db) is False


# --- generate_embeddings_batch and document_tasks.generate_embeddings --------------------

CHUNK_TASKS = pytest.mark.parametrize(
    "task", [embedding_tasks.generate_embeddings_batch, document_tasks.generate_embeddings], ids=lambda t: t.name
)


@CHUNK_TASKS
@BAD
@pytest.mark.parametrize("old", [None, ZERO], ids=["null", "zero"])
def test_chunk_tasks(db, monkeypatch, app_check, task, bad, old):
    _, chunks = add_document(db, [old] * 4)
    before = norms(db)
    use(monkeypatch, bad)
    ids = [str(chunk) for chunk in chunks]
    if app_check:
        result = task(ids)
        assert (result["successful"], result["failed"]) == (3, 1)
        assert norms(db) == [1, 1, before[2], 1]
    else:
        with pytest.raises(IntegrityError) as caught:
            task(ids)
        assert_refused(caught.value, chunks[2])
        assert norms(db) == before
    assert flag(db) is False  # these tasks never touch it


@CHUNK_TASKS
def test_chunk_tasks_retries_end(db, monkeypatch, app_check, task):
    if app_check:
        pytest.skip("nothing to retry")
    _, chunks = add_document(db, [None] * 2)
    calls = use(monkeypatch, ZERO, where=("t1",))
    result = task.apply(args=[[str(chunk) for chunk in chunks]])
    assert result.failed() and len(calls) == 4  # max_retries=3
    assert norms(db) == [None] * 2


@CHUNK_TASKS
def test_chunk_tasks_server_failure(db, monkeypatch, task):
    _, chunks = add_document(db, [None] * 2)
    use(monkeypatch, None, fail=True)
    with pytest.raises(RuntimeError, match="unreachable"):
        task([str(chunk) for chunk in chunks])
    assert norms(db) == [None] * 2


# --- upgrade_embeddings_model ------------------------------------------------------------


@pytest.mark.parametrize("fail", [False, True], ids=["zero", "error"])
def test_upgrade_model(db, monkeypatch, fail):
    """Batches fail one by one: counted, status 'partial', old vectors kept. The flag is not touched."""
    add_document(db, [GOOD, GOOD, ZERO, None])

    class Model:
        def __init__(self, name, device):
            pass

        def encode(self, texts, **options):
            if fail:
                raise RuntimeError("model failure")
            return np.array([ZERO if t.endswith("t3") else FRESH for t in texts], dtype=np.float32)

    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=Model))
    result = embedding_tasks.upgrade_embeddings_model("old", "new", batch_size=2)
    assert result["status"] == "partial"
    assert result["chunks_failed"] == (4 if fail else 2)
    assert norms(db) == ([0.5, 0.5, 0, None] if fail else [1, 1, 0, None])
    assert flag(db) is False


# --- scripts -----------------------------------------------------------------------------


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("cause", ["model_missing", "zero", "1e-50"])
def test_reprocess_all(db, monkeypatch, capsys, cause):
    """model_missing runs the real EmbeddingService, whose zero vectors were stored in the past."""
    document, _ = add_document(db, [None] * 10, status="indexed")
    if cause == "model_missing":

        def missing(*args, **kwargs):
            raise OSError("model not found")

        monkeypatch.setattr(embedding_service, "SentenceTransformer", missing)
        monkeypatch.setattr(embedding_service.embedding_service, "_model", None)
        monkeypatch.setattr(embedding_service.embedding_service, "_load_error", None)
    else:
        use(monkeypatch, ZERO if cause == "zero" else ROUNDS_TO_ZERO, where=("t9",))
        monkeypatch.setattr(embedding_service, "embedding_service", embed_client.embedding_service)
    script = load(BACKEND / "scripts" / "reprocess_all.py")
    with sessionmaker(db, expire_on_commit=False)() as session:
        script.backfill_embeddings(session)
    assert "ERROR embedding" in capsys.readouterr().out
    assert norms(db) == ([None] * 10 if cause == "model_missing" else [1] * 8 + [None] * 2)
    assert flag(db) is False


@pytest.mark.parametrize(
    "script", [BACKEND / "scripts/backfill_embeddings.py", BACKEND.parent / "scripts/backfill_embeddings_to_vector.py"]
)
def test_backfill_from_metadata_scripts_write_nothing(pg, script):  # noqa: F811
    """Both are broken with or without the guard: SQLAlchemy does not bind ':vec::vector'.

    Every row, good or zero, is a syntax error that they log before exiting with 0.
    """
    metadata = [json.dumps({"embedding": vector}) for vector in (FRESH, ZERO)]
    add_document(pg, [None, None], metadata=metadata)
    done = subprocess.run(
        [sys.executable, str(script)],
        env={**os.environ, "DATABASE_URL": pg.url.render_as_string(hide_password=False)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "syntax error" in done.stderr and done.returncode == 0
    assert norms(pg) == [None, None] and flag(pg) is False


@pytest.mark.parametrize("bad", [ZERO, None], ids=["zero", "http500"])
def test_backfill_null_chunks_never_ends(db, monkeypatch, bad):
    """A batch refused by the database is requeued for ever, as is one refused by the server.

    Nothing is marked and the good batches are stored, but the script must be stopped by hand.
    """
    add_document(db, [None] * 40)  # batches of 32, in id order
    execute(db, "UPDATE sowknow.document_chunks SET chunk_text = 'bad' WHERE id = (SELECT min(id::text)::uuid"
                " FROM sowknow.document_chunks)")
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            texts = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["texts"]
            requests.append("bad" in texts)
            refused = bad is None and "bad" in texts
            body = b"" if refused else json.dumps([bad if t == "bad" else FRESH for t in texts]).encode()
            self.send_response(500 if refused else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    http = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    script = load(BACKEND.parent / "scripts" / "backfill_null_chunks.py")
    monkeypatch.setattr(script, "EMBED_URLS", [f"http://127.0.0.1:{http.server_port}"])
    lines = []
    monkeypatch.setattr(script, "log", lines.append)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: real_sleep(min(seconds, 0.05)))
    async def until_the_fourth_refusal():
        running = asyncio.create_task(script.main())
        while requests.count(True) < 5 and not running.done():
            await real_sleep(0.1)
        ended = running.done()
        running.cancel()
        return ended

    try:
        assert not asyncio.run(asyncio.wait_for(until_the_fourth_refusal(), 90))
    finally:
        http.shutdown()
        http.server_close()
    assert any("requeueing" in line for line in lines)
    assert not any("complete" in line for line in lines)
    stored = norms(db)
    assert stored.count(None) == 32 and stored.count(1) == 8 and flag(db) is False
