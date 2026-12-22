"""embedding_generated must only become true when every chunk is embedded.

Runs the real task code against SQLite: tables are created from the mapped column
names, and pgvector's vector_norm() is emulated.
"""

import json
import math
import sys
import uuid
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.document import Document, DocumentChunk
from app.services import embed_client
from app.tasks import pipeline_tasks
from app.tasks.embedding_tasks import (
    encode_usable,
    is_usable_vector,
    recompute_embeddings_for_document,
)

DIM = 1024
GOOD = [0.03125] * DIM
ZERO = [0.0] * DIM
DOC = uuid.uuid4()


class FakeService:
    """Embeds everything, except that ``bad`` texts come back as ``answer``."""

    can_embed = True

    def __init__(self, bad=(), answer=ZERO):
        self.bad, self.answer, self.sent = set(bad), answer, []

    def encode(self, texts, batch_size=32):
        self.sent.append(list(texts))
        return [self.answer if t in self.bad else GOOD for t in texts]


class RefusingService(FakeService):
    """Raises for any request containing a ``bad`` text."""

    def encode(self, texts, batch_size=32):
        vectors = super().encode(texts)
        if self.bad & set(texts):
            raise RuntimeError("Embed server returned 500")
        return vectors


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def prepare(connection, _):
        connection.create_function(
            "vector_norm",
            1,
            lambda v: None if v is None else math.hypot(*json.loads(v)),
        )
        connection.execute("ATTACH ':memory:' AS sowknow")

    with engine.begin() as connection:
        for model in (Document, DocumentChunk):
            columns = ", ".join(
                f'"{column.name}"' for column in model.__table__.columns
            )
            connection.execute(
                text(f"CREATE TABLE {model.__table__.fullname} ({columns})")
            )
    # Replaces the module: the real one cannot be imported with CI's sqlite+pysqlite:// URL.
    stub = SimpleNamespace(SessionLocal=sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setitem(sys.modules, "app.database", stub)
    yield engine
    engine.dispose()


def add_document(db, vectors, flag=False):
    with db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO sowknow.documents (id, embedding_generated) VALUES (:id, :flag)"
            ),
            {"id": str(DOC), "flag": flag},
        )
        for index, vector in enumerate(vectors):
            connection.execute(
                text(
                    "INSERT INTO sowknow.document_chunks (id, document_id, chunk_index, chunk_text, embedding_vector)"
                    " VALUES (:id, :doc, :index, :text, :vector)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "doc": str(DOC),
                    "index": index,
                    "text": f"t{index}",
                    "vector": json.dumps(vector) if vector else None,
                },
            )


def state(db):
    """(flag, [chunk is embedded, ...])"""
    with db.connect() as connection:
        flag = connection.execute(
            text("SELECT embedding_generated FROM sowknow.documents")
        ).scalar()
        norms = connection.execute(
            text(
                "SELECT vector_norm(embedding_vector) FROM sowknow.document_chunks ORDER BY chunk_index"
            )
        ).scalars()
        return bool(flag), [bool(norm) for norm in norms]


def use(monkeypatch, service):
    monkeypatch.setattr(embed_client, "embedding_service", service)
    return service


# --- recompute_embeddings_for_document -----------------------------------------


@pytest.mark.parametrize("flag_before", [False, True])
@pytest.mark.parametrize(
    "service, lost",
    [
        (RefusingService({"t9"}), range(8, 16)),  # no answer: the whole batch
        (FakeService({"t9"}), [9]),
        (FakeService({"t9"}, [math.nan] * DIM), [9]),
        (FakeService({"t9"}, [0.1] * 768), [9]),
    ],
    ids=["error", "zero", "nan", "dimension"],
)
def test_recompute_with_a_failed_batch_does_not_mark_embedded(
    db, monkeypatch, flag_before, service, lost
):
    use(monkeypatch, service)
    add_document(db, [None] * 16, flag=flag_before)
    result = recompute_embeddings_for_document.run(str(DOC))  # no exception: no retry
    assert (result["chunks_updated"], result["chunks_failed"]) == (
        16 - len(lost),
        len(lost),
    )
    assert state(db) == (False, [n not in lost for n in range(16)])


def test_recompute_short_answer_is_a_failure(db, monkeypatch):
    service = use(monkeypatch, FakeService())
    service.encode = lambda texts, batch_size: [GOOD] * (len(texts) - 1)
    add_document(db, [None] * 3)
    result = recompute_embeddings_for_document.run(str(DOC))
    assert (result["chunks_updated"], result["chunks_failed"]) == (0, 3)
    assert state(db) == (False, [False] * 3)


def test_recompute_never_replaces_a_good_vector_with_zeros(db, monkeypatch):
    use(monkeypatch, FakeService({"t0"}))
    add_document(db, [GOOD, GOOD], flag=True)
    recompute_embeddings_for_document.run(str(DOC))
    assert state(db) == (True, [True, True])  # still what the database holds


def test_recompute_marks_embedded_when_all_succeed(db, monkeypatch):
    use(monkeypatch, FakeService())
    add_document(db, [None] * 9)
    recompute_embeddings_for_document.run(str(DOC))
    assert state(db) == (True, [True] * 9)


def test_recompute_without_chunks_is_not_embedded(db, monkeypatch):
    use(monkeypatch, FakeService())
    add_document(db, [], flag=True)
    recompute_embeddings_for_document.run(str(DOC))
    assert state(db) == (False, [])


# --- pipeline embed stage --------------------------------------------------------


def test_embed_stage_fills_null_and_zero_vectors(db, monkeypatch):
    service = use(monkeypatch, FakeService())
    monkeypatch.setattr(pipeline_tasks, "EMBED_CHUNK_CAP", 2)
    add_document(db, [None, ZERO, GOOD, None, ZERO])
    pipeline_tasks._run_embed(str(DOC))
    assert state(db) == (True, [True] * 5)
    assert sorted(sum(service.sent, [])) == ["t0", "t1", "t3", "t4"]


@pytest.mark.parametrize("answer", [ZERO, [math.nan] * DIM, []])
@pytest.mark.parametrize("window", [2, 512])
def test_a_chunk_that_cannot_be_embedded_neither_loops_nor_stalls(
    db, monkeypatch, answer, window
):
    """The stage ends normally, as before, so the later stages run once; the flag is false."""
    service = use(monkeypatch, FakeService({"t1"}, answer))
    monkeypatch.setattr(pipeline_tasks, "EMBED_CHUNK_CAP", window)
    add_document(db, [None] * 5, flag=True)
    pipeline_tasks._run_embed(str(DOC))
    assert state(db) == (False, [True, False, True, True, True])
    assert sum(service.sent, []).count("t1") == 2

    # Running the stage again must not turn an indexed document into an error either
    pipeline_tasks._run_embed(str(DOC))
    assert sum(service.sent, []).count("t1") == 3
    service.bad.clear()
    pipeline_tasks._run_embed(str(DOC))
    assert state(db) == (True, [True] * 5)


def test_a_server_that_only_returns_zeros_fails_the_stage(db, monkeypatch):
    """Like an unreachable server: the bounded stage retry applies, before any LLM stage."""
    service = use(monkeypatch, FakeService({"t0", "t1", "t2"}))
    add_document(db, [None] * 3, flag=True)
    with pytest.raises(RuntimeError, match="no usable vector"):
        pipeline_tasks._run_embed(str(DOC))
    assert state(db) == (False, [False] * 3)
    assert len(service.sent) == 1


def test_a_short_answer_leaves_nothing_marked(db, monkeypatch):
    service = use(monkeypatch, FakeService())
    service.encode = lambda texts, batch_size: [GOOD] * (len(texts) - 1)
    add_document(db, [None] * 3)
    with pytest.raises(RuntimeError, match="wrong number"):
        pipeline_tasks._run_embed(str(DOC))
    assert state(db)[0] is False


def test_embed_stage_propagates_a_server_error(db, monkeypatch):
    use(monkeypatch, RefusingService({"t0"}))
    add_document(db, [None] * 3)
    with pytest.raises(RuntimeError, match="500"):
        pipeline_tasks._run_embed(str(DOC))
    assert state(db) == (False, [False] * 3)


def test_chunks_that_disappear_while_embedding_are_not_embedded(db, monkeypatch):
    service = use(monkeypatch, FakeService())
    encode = service.encode

    def delete_then_answer(texts, batch_size):
        with db.begin() as connection:
            connection.execute(text("DELETE FROM sowknow.document_chunks"))
        return encode(texts)

    service.encode = delete_then_answer
    add_document(db, [None] * 3)
    pipeline_tasks._run_embed(str(DOC))
    assert state(db) == (False, [])


def test_chunks_recreated_while_embedding_are_embedded_too(db, monkeypatch):
    service = use(monkeypatch, FakeService())
    encode = service.encode

    def recreate_then_answer(texts, batch_size):
        if not service.sent:
            with db.begin() as connection:
                connection.execute(
                    text("UPDATE sowknow.document_chunks SET id = :new"),
                    {"new": str(uuid.uuid4())},
                )
        return encode(texts)

    service.encode = recreate_then_answer
    add_document(db, [None])
    pipeline_tasks._run_embed(str(DOC))
    assert state(db) == (True, [True])


def test_nothing_to_embed_still_checks_the_truth(db, monkeypatch):
    service = use(monkeypatch, FakeService())
    add_document(db, [GOOD, GOOD])
    pipeline_tasks._run_embed(str(DOC))
    assert (state(db), service.sent) == ((True, [True, True]), [])


def test_embed_stage_without_chunks_is_a_permanent_error(db, monkeypatch):
    use(monkeypatch, FakeService())
    add_document(db, [])
    with pytest.raises(pipeline_tasks._PermanentPipelineError):
        pipeline_tasks._run_embed(str(DOC))
    assert state(db)[0] is False


# --- one unusable text in a batch ------------------------------------------------


@pytest.mark.parametrize(
    "vector",
    [
        None,
        [],
        ZERO,
        GOOD[:-1],
        GOOD + [0.1],
        [math.inf] + GOOD[1:],
        [None] + GOOD[1:],
        ["0.1"] + GOOD[1:],
        [1e39] + GOOD[1:],  # does not fit pgvector's float32
        [1e-60] * DIM,  # zero as float32
        0.5,
        {"detail": "x"},
    ],
)
def test_unusable_vectors(vector):
    assert not is_usable_vector(vector)


def test_usable_vectors():
    assert is_usable_vector(GOOD)
    assert is_usable_vector([-1] + [0] * (DIM - 1))


class SoftTimeLimit(Exception):
    pass


def http_error(status=500):
    error = RuntimeError(f"Embed server returned {status}")
    request = httpx.Request("POST", "http://a")
    error.__cause__ = httpx.HTTPStatusError(
        "x", request=request, response=httpx.Response(status, request=request)
    )
    return error


def test_a_text_is_only_blamed_while_the_server_works():
    """The server goes down while a batch is being taken apart."""
    sent = []

    def encode(texts, batch_size):
        sent.append(texts)
        if len(sent) == 1 or len(sent) > 3:
            raise http_error()
        return [GOOD] * len(texts)

    with pytest.raises(RuntimeError, match="500"):
        encode_usable(SimpleNamespace(encode=encode), list("abcdefgh"), 8)
    assert len(sent) <= 7


@pytest.mark.parametrize(
    "error", [RuntimeError("Embed server unreachable: timed out"), SoftTimeLimit()]
)
def test_an_outage_or_a_time_limit_is_not_taken_apart(error):
    sent = []

    def encode(texts, batch_size):
        sent.append(texts)
        raise error

    with pytest.raises(type(error)):
        encode_usable(SimpleNamespace(encode=encode), ["a", "b"], 8)
    assert len(sent) == 1


def test_a_single_blip_costs_nothing():
    errors = [http_error()]

    def encode(texts, batch_size):
        if errors:
            raise errors.pop()
        return [GOOD] * len(texts)

    service = SimpleNamespace(encode=encode)
    assert encode_usable(service, ["a", "b"], 8) == [GOOD, GOOD]
