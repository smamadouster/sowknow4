"""Migration 040: PostgreSQL refuses all-zero vectors in document_chunks.

Skipped unless TEST_PG_URL is set (a superuser on a disposable server). Everything happens
in throwaway databases created there and dropped afterwards. The schema is loaded from
TEST_PG_SCHEMA_SQL, a "pg_dump --schema-only" of production, or built from the models.
"""

import asyncio
import io
import os
import subprocess
import uuid
from pathlib import Path

import numpy as np
import psycopg2
import pytest
from sqlalchemy import MetaData, create_engine, event, func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from app.models.document import Document, DocumentChunk
from app.models.pipeline import PipelineStage

TEST_PG_URL = os.getenv("TEST_PG_URL")
SCHEMA_SQL = os.getenv("TEST_PG_SCHEMA_SQL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_PG_URL, reason="TEST_PG_URL is not set"),
]

BACKEND = Path(__file__).parents[2] / "backend"
BEFORE, REVISION = "039_source_file_available", "040_reject_zero_embeddings"
SQLSTATE, CONSTRAINT = "23Z01", "document_chunks_embedding_not_zero"
DIM = 1024
GOOD = [0.5] + [0.0] * (DIM - 1)
FRESH = [0.03125] * DIM
ZERO = [0.0] * DIM
NEGATIVE_ZERO = [-0.0, 0.0] * (DIM // 2)
ROUNDS_TO_ZERO = [1e-50] * DIM  # not zero in Python, zero once stored as float4
SMALLEST = [1.5e-45] + [0.0] * (DIM - 1)  # the smallest float4 above zero
ZEROS = pytest.mark.parametrize("zero", [ZERO, NEGATIVE_ZERO, ROUNDS_TO_ZERO], ids=["0", "-0", "1e-50"])


def literal(vector):
    return None if vector is None else "[" + ",".join(map(str, vector)) + "]"


def alembic(url, *args):
    """The command line, as in production."""
    return subprocess.run(
        ["alembic", *args], cwd=BACKEND, env={**os.environ, "DATABASE_URL": url}, capture_output=True, text=True
    )


def execute(engine, sql, **params):
    with engine.begin() as connection:
        result = connection.execute(text(sql), params)
        return result.all() if result.returns_rows else result.rowcount


class Server:
    def __init__(self):
        self.admin = create_engine(TEST_PG_URL, isolation_level="AUTOCOMMIT")
        self.names = []

    def create(self, template="template0"):
        name = f"zero_guard_{uuid.uuid4().hex[:12]}"
        self.names.append(name)
        with self.admin.connect() as connection:
            connection.execute(text(f"CREATE DATABASE {name} TEMPLATE {template}"))
            # Production sets it on the role
            connection.execute(text(f"ALTER DATABASE {name} SET search_path = sowknow, public"))
        return make_url(TEST_PG_URL).set(database=name).render_as_string(hide_password=False)

    def close(self):
        with self.admin.connect() as connection:
            for name in reversed(self.names):
                connection.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        self.admin.dispose()


@pytest.fixture(scope="module")
def server():
    server = Server()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture(scope="module")
def unguarded_url(server):
    """Production's structure at revision 039."""
    url = server.create()
    if SCHEMA_SQL:
        lines = Path(SCHEMA_SQL).read_text().splitlines()
        connection = psycopg2.connect(url)
        with connection, connection.cursor() as cursor:
            cursor.execute("\n".join(line for line in lines if not line.startswith("\\")))
        connection.close()
    else:
        engine = create_engine(url)
        with engine.begin() as connection:
            connection.execute(text("CREATE EXTENSION vector SCHEMA public"))
            connection.execute(text("CREATE SCHEMA sowknow"))
            metadata = MetaData()  # the mapped columns, not the models' outdated indexes
            for model in (Document, DocumentChunk, PipelineStage):
                model.__table__.to_metadata(metadata).indexes.clear()
            metadata.create_all(connection)
            connection.execute(
                text("CREATE INDEX ON sowknow.document_chunks USING hnsw (embedding_vector vector_cosine_ops)")
            )
        engine.dispose()
    done = alembic(url, "stamp", BEFORE)
    assert done.returncode == 0, done.stderr
    return url


@pytest.fixture(scope="module")
def guarded_url(server, unguarded_url):
    url = server.create(make_url(unguarded_url).database)
    done = alembic(url, "upgrade", "head")
    assert done.returncode == 0, done.stderr
    return url


@pytest.fixture
def pg(guarded_url):
    engine = create_engine(guarded_url)
    execute(engine, "TRUNCATE sowknow.documents CASCADE")
    yield engine
    engine.dispose()


@pytest.fixture
def fresh(server, unguarded_url):
    """A database of its own at revision 039: (url, engine)"""
    url = server.create(make_url(unguarded_url).database)
    engine = create_engine(url)
    yield url, engine
    engine.dispose()


def add_document(engine, vectors, flag=False, status="processing", metadata=None):
    """A document with one chunk per vector. Zero vectors get in as if older than the guard."""
    document = uuid.uuid4()
    chunks = [uuid.uuid4() for _ in vectors]
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        connection.execute(
            text(
                "INSERT INTO sowknow.documents (id, filename, original_filename, file_path, bucket, status, size,"
                " mime_type, embedding_generated, source_file_available, pipeline_stage, chunk_count)"
                " VALUES (:id, 'f', 'secret-name', 'f', 'public', :status, 1, 'x', :flag, true, 'chunked', :count)"
            ),
            {"id": document, "status": status, "flag": flag, "count": len(vectors)},
        )
        for index, vector in enumerate(vectors):
            connection.execute(
                text(
                    "INSERT INTO sowknow.document_chunks (id, document_id, chunk_index, chunk_text,"
                    " embedding_vector, metadata)"
                    " VALUES (:id, :doc, :index, :text, CAST(:vector AS vector), CAST(:metadata AS jsonb))"
                ),
                {
                    "id": chunks[index],
                    "doc": document,
                    "index": index,
                    "text": f"t{index}",
                    "vector": literal(vector),
                    "metadata": metadata[index] if metadata else None,
                },
            )
    return document, chunks


def norms(engine):
    """Norm of every vector in chunk order, None for NULL."""
    rows = execute(engine, "SELECT vector_norm(embedding_vector) FROM sowknow.document_chunks ORDER BY chunk_index")
    return [row[0] for row in rows]


def assert_refused(error, chunk=None):
    """*error* is the guard's, from SQLAlchemy or psycopg2."""
    error = getattr(error, "orig", error)
    assert isinstance(error, psycopg2.IntegrityError)
    assert (error.pgcode, error.diag.constraint_name) == (SQLSTATE, CONSTRAINT)
    assert (error.diag.table_name, error.diag.column_name) == ("document_chunks", "embedding_vector")
    prefix = "all-zero embedding vector refused for document chunk "
    message = error.diag.message_primary
    assert message.startswith(prefix)
    assert uuid.UUID(message.removeprefix(prefix)) and (chunk is None or message.endswith(str(chunk)))
    assert error.diag.message_detail is None


# --- What is refused ---------------------------------------------------------------------

INSERT = (
    "INSERT INTO sowknow.document_chunks (id, document_id, chunk_index, chunk_text, embedding_vector)"
    " VALUES (:id, :doc, :index, 'secret-text', CAST(:vector AS vector))"
)
UPDATE = "UPDATE sowknow.document_chunks SET embedding_vector = CAST(:vector AS vector) WHERE id = :id"


@ZEROS
def test_insert_refused(pg, zero):
    document, _ = add_document(pg, [])
    chunk = uuid.uuid4()
    with pytest.raises(IntegrityError) as caught:
        execute(pg, INSERT, id=chunk, doc=document, index=0, vector=literal(zero))
    assert_refused(caught.value, chunk)
    assert norms(pg) == []


@ZEROS
@pytest.mark.parametrize("old", [None, GOOD, ZERO], ids=["null", "good", "zero"])
def test_update_refused(pg, zero, old):
    """Also zero over an existing zero: it is what a failed re-embedding looks like."""
    _, (chunk,) = add_document(pg, [old])
    before = norms(pg)
    with pytest.raises(IntegrityError) as caught:
        execute(pg, UPDATE, id=chunk, vector=literal(zero))
    assert_refused(caught.value, chunk)
    assert norms(pg) == before


def test_update_naming_an_unchanged_zero_refused(pg):
    _, (chunk,) = add_document(pg, [ZERO])
    with pytest.raises(IntegrityError) as caught:
        execute(pg, "UPDATE sowknow.document_chunks SET embedding_vector = embedding_vector, page_number = 3")
    assert_refused(caught.value, chunk)


def test_update_of_many_rows_is_all_or_nothing(pg):
    add_document(pg, [GOOD, None])
    with pytest.raises(IntegrityError) as caught:
        execute(
            pg,
            "UPDATE sowknow.document_chunks SET embedding_vector ="
            " CAST(CASE chunk_index WHEN 0 THEN :fresh ELSE :zero END AS vector)",
            fresh=literal(FRESH),
            zero=literal(ZERO),
        )
    assert_refused(caught.value)
    assert norms(pg) == [0.5, None]


@pytest.mark.parametrize("proposed", [ZERO, GOOD], ids=["zero", "good"])
@pytest.mark.parametrize("written", [ZERO, FRESH], ids=["zero", "good"])
def test_on_conflict_do_update(pg, proposed, written):
    """Both the proposed row and the update are judged, so a zero in either is refused."""
    document, (chunk,) = add_document(pg, [None])
    values = {"id": chunk, "document_id": document, "chunk_index": 0, "chunk_text": "t"}
    statement = (
        insert(DocumentChunk)
        .values(**values, embedding_vector=proposed)
        .on_conflict_do_update(index_elements=["id"], set_={"embedding_vector": written})
    )
    if ZERO in (proposed, written):
        with pytest.raises(IntegrityError) as caught, pg.begin() as connection:
            connection.execute(statement)
        assert_refused(caught.value, chunk)
        assert norms(pg) == [None]
    else:
        with pg.begin() as connection:
            connection.execute(statement)
        assert norms(pg) == [1.0]


@ZEROS
def test_copy(pg, zero):
    document, _ = add_document(pg, [])

    def copy(vectors):
        rows = "".join(f"{uuid.uuid4()}\t{document}\t{i}\tt\t{literal(v)}\n" for i, v in enumerate(vectors))
        connection = psycopg2.connect(pg.url.render_as_string(hide_password=False))
        try:
            with connection, connection.cursor() as cursor:
                cursor.copy_expert(
                    "COPY sowknow.document_chunks (id, document_id, chunk_index, chunk_text, embedding_vector)"
                    " FROM STDIN",
                    io.StringIO(rows),
                )
        finally:
            connection.close()

    with pytest.raises(psycopg2.IntegrityError) as caught:
        copy([GOOD, zero])
    assert_refused(caught.value)
    assert norms(pg) == []
    copy([GOOD, FRESH])
    assert norms(pg) == [0.5, 1.0]


@ZEROS
@pytest.mark.parametrize(
    "write",
    [
        lambda s, rows: s.add_all([DocumentChunk(**row) for row in rows]),
        lambda s, rows: s.bulk_save_objects([DocumentChunk(**row) for row in rows]),
        lambda s, rows: s.bulk_insert_mappings(DocumentChunk, rows),
        lambda s, rows: s.execute(insert(DocumentChunk), rows),
    ],
    ids=["add_all", "bulk_save_objects", "bulk_insert_mappings", "insert"],
)
def test_orm_insert(pg, write, zero):
    document, _ = add_document(pg, [])

    def rows(vectors):
        return [
            {
                "id": uuid.uuid4(),
                "document_id": document,
                "chunk_index": i,
                "chunk_text": "t",
                "embedding_vector": v,
            }
            for i, v in enumerate(vectors)
        ]

    session = sessionmaker(pg)
    with pytest.raises(IntegrityError) as caught, session.begin() as s:
        write(s, rows([GOOD, None, zero]))
    assert_refused(caught.value)
    assert norms(pg) == []
    with session.begin() as s:
        write(s, rows([GOOD, None, SMALLEST]))
    assert norms(pg) == [0.5, None, pytest.approx(1.4e-45, rel=0.1)]


@pytest.mark.parametrize("old", [None, ZERO], ids=["null", "zero"])
def test_orm_update(pg, old):
    _, chunks = add_document(pg, [old, old])
    before = norms(pg)

    def attribute(s, vector):
        for chunk in s.query(DocumentChunk).all():
            chunk.embedding_vector = vector

    def query(s, vector):
        s.query(DocumentChunk).update({"embedding_vector": vector}, synchronize_session=False)

    def mappings(s, vector):
        s.bulk_update_mappings(DocumentChunk, [{"id": c, "embedding_vector": vector} for c in chunks])

    for write in (attribute, query, mappings):
        with pytest.raises(IntegrityError) as caught, sessionmaker(pg).begin() as s:
            write(s, ZERO)
        assert_refused(caught.value)
        assert norms(pg) == before
    for write in (attribute, query, mappings):
        with sessionmaker(pg).begin() as s:
            write(s, FRESH)
        assert norms(pg) == [1.0, 1.0]


# --- What is accepted --------------------------------------------------------------------


@pytest.mark.parametrize("vector", [None, GOOD, FRESH, SMALLEST], ids=["null", "good", "fresh", "smallest"])
@pytest.mark.parametrize("old", [None, GOOD, ZERO], ids=["null", "good", "zero"])
def test_accepted(pg, vector, old):
    """Includes the repair of an existing zero row, and setting it to NULL."""
    document, (chunk,) = add_document(pg, [old])
    assert execute(pg, UPDATE, id=chunk, vector=literal(vector)) == 1
    assert execute(pg, INSERT, id=uuid.uuid4(), doc=document, index=1, vector=literal(vector)) == 1
    updated, inserted = norms(pg)
    assert updated == inserted and (updated is None) == (vector is None) and updated != 0


def test_other_columns_of_a_zero_row_by_sql(pg):
    document, (chunk,) = add_document(pg, [ZERO])
    for assignment in (
        "page_number = 7, token_count = 3",
        "metadata = '{\"a\": 1}'",
        "chunk_text = 'nouveau texte', search_language = 'english'",
        "search_vector = to_tsvector('simple', 'x')",
        "bucket = 'confidential'",
        "updated_at = now()",
        "chunk_index = 5",
        f"document_id = '{document}'",
    ):
        assert execute(pg, f"UPDATE sowknow.document_chunks SET {assignment} WHERE id = :id", id=chunk) == 1
    execute(pg, "UPDATE sowknow.documents SET bucket = 'confidential'")  # propagated to chunks by a trigger
    execute(pg, "SELECT id FROM sowknow.document_chunks FOR UPDATE")
    assert norms(pg) == [0]
    execute(pg, "DELETE FROM sowknow.document_chunks")


@pytest.fixture
def written(pg):
    """The columns named by each UPDATE of document_chunks."""
    statements = []

    @event.listens_for(pg, "before_cursor_execute")
    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE sowknow.document_chunks"):
            statements.append(statement)

    return statements


def test_other_columns_of_a_zero_row_by_orm(pg, written):
    """The ORM names changed attributes only, also when it has loaded the zero vector."""
    _, chunks = add_document(pg, [ZERO, ZERO], metadata=['{"a": 1}', None])

    def attributes(s):
        for chunk in s.query(DocumentChunk).all():
            assert not chunk.embedding_vector.any() and len(chunk.embedding_vector) == DIM  # loaded
            chunk.chunk_text, chunk.page_number, chunk.search_language = "neuf", 7, "english"

    def metadata(s):
        for chunk in s.query(DocumentChunk).all():
            chunk.document_metadata = {**(chunk.document_metadata or {}), "b": 2}
            s.flush()
            chunk.document_metadata["c"] = 3
            flag_modified(chunk, "document_metadata")

    def search_vector(s):
        for chunk in s.query(DocumentChunk).all():
            chunk.search_vector = func.to_tsvector("simple", "neuf")

    def bulk(s):
        s.query(DocumentChunk).update({"token_count": 9})
        s.query(DocumentChunk).update({"search_vector": func.to_tsvector("simple", "x")}, synchronize_session=False)
        s.bulk_update_mappings(DocumentChunk, [{"id": c, "page_number": 8} for c in chunks])

    def deferred(s):
        chunk = s.get(DocumentChunk, chunks[0])
        s.expire(chunk)
        chunk.page_number = 10

    def through_the_document(s):
        for chunk in s.query(Document).one().chunks:
            chunk.token_count = 11

    for change in (attributes, metadata, search_vector, bulk, deferred, through_the_document):
        written.clear()
        with sessionmaker(pg).begin() as s:
            change(s)
        assert written and not any("embedding_vector" in statement for statement in written), change.__name__
    assert norms(pg) == [0, 0]
    rows = execute(pg, "SELECT chunk_text, token_count, metadata FROM sowknow.document_chunks ORDER BY chunk_index")
    assert [tuple(row) for row in rows] == [
        ("neuf", 11, {"a": 1, "b": 2, "c": 3}),
        ("neuf", 11, {"b": 2, "c": 3}),
    ]


def test_orm_writes_of_a_whole_zero_row_are_refused(pg):
    """Consequence of judging the value written: these name the vector although it is unchanged.

    Nothing in the application does it (see test_nothing_writes_whole_rows).
    """
    _, (chunk,) = add_document(pg, [ZERO])
    session = sessionmaker(pg, expire_on_commit=False)
    with session() as s:
        detached = s.get(DocumentChunk, chunk)
    detached.page_number = 7

    def reassign(s):
        loaded = s.get(DocumentChunk, chunk)
        loaded.embedding_vector = np.array(loaded.embedding_vector)

    for write in (
        reassign,
        lambda s: s.merge(detached),
        lambda s: s.bulk_update_mappings(
            DocumentChunk, [{"id": chunk, "page_number": 7, "embedding_vector": detached.embedding_vector}]
        ),
    ):
        with pytest.raises(IntegrityError) as caught, session.begin() as s:
            write(s)
        assert_refused(caught.value, chunk)
    # Re-attaching instead of merging keeps to the changed column
    with session.begin() as s:
        s.add(detached)
    assert execute(pg, "SELECT page_number FROM sowknow.document_chunks") == [(7,)]


def test_nothing_writes_whole_rows():
    for path in [*BACKEND.glob("app/**/*.py"), *BACKEND.glob("scripts/*.py"), *BACKEND.parent.glob("scripts/*.py")]:
        source = path.read_text()
        for call in (".merge(", "bulk_update_mappings", "bulk_save_objects", "on_conflict_do_update"):
            assert call not in source, f"{path}: does {call} write document_chunks? See the test above"


def test_async_engine_of_the_api(pg):
    """asyncpg: same SQLSTATE but not an IntegrityError; other columns of a zero row stay writable."""
    _, (chunk,) = add_document(pg, [ZERO])
    url = pg.url.set(drivername="postgresql+asyncpg")

    async def run():
        engine = create_async_engine(url)
        async with AsyncSession(engine) as s:
            row = await s.get(DocumentChunk, chunk)
            row.page_number = 7
            await s.commit()
        async with AsyncSession(engine) as s:
            row = await s.get(DocumentChunk, chunk)
            row.embedding_vector = ZERO
            with pytest.raises(DBAPIError) as caught:
                await s.commit()
        await engine.dispose()
        return caught.value

    error = asyncio.run(run())
    assert error.orig.sqlstate == SQLSTATE
    assert error.orig.__cause__.constraint_name == CONSTRAINT
    assert execute(pg, "SELECT page_number FROM sowknow.document_chunks") == [(7,)]


# --- The migration -----------------------------------------------------------------------


def installed(engine):
    """(revision, trigger present, function present)"""
    return tuple(
        execute(
            engine,
            "SELECT (SELECT version_num FROM sowknow.alembic_version),"
            " EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'trg_reject_zero_embedding'"
            "         AND tgrelid = 'sowknow.document_chunks'::regclass),"
            " to_regproc('sowknow.reject_zero_embedding') IS NOT NULL",
        )[0]
    )


def test_migration_leaves_existing_zero_rows_and_is_reversible(fresh):
    url, engine = fresh
    _, (zero, _) = add_document(engine, [ZERO, GOOD])
    execute(engine, UPDATE, id=zero, vector=literal(ZERO))  # nothing refuses it yet
    storage = "SELECT pg_relation_filenode('sowknow.document_chunks'), array_agg(xmin::text ORDER BY id)"
    storage += " FROM sowknow.document_chunks"
    before = execute(engine, storage)
    for _ in range(2):
        done = alembic(url, "upgrade", "head")
        assert done.returncode == 0, done.stderr
        assert installed(engine) == (REVISION, True, True)
        assert execute(engine, storage) == before  # not rewritten
        assert norms(engine) == [0, 0.5]
        with pytest.raises(IntegrityError):
            execute(engine, UPDATE, id=zero, vector=literal(ZERO))
        done = alembic(url, "downgrade", BEFORE)
        assert done.returncode == 0, done.stderr
        assert installed(engine) == (BEFORE, False, False)
        execute(engine, UPDATE, id=zero, vector=literal(ZERO))
        before = execute(engine, storage)


def test_migration_can_be_repeated_over_a_half_known_state(fresh):
    """Trigger present but revision still 039, and the reverse."""
    url, engine = fresh
    assert alembic(url, "upgrade", "head").returncode == 0
    assert alembic(url, "stamp", BEFORE).returncode == 0
    assert alembic(url, "upgrade", "head").returncode == 0
    assert installed(engine) == (REVISION, True, True)
    execute(engine, "DROP TRIGGER trg_reject_zero_embedding ON sowknow.document_chunks")
    assert alembic(url, "downgrade", BEFORE).returncode == 0
    assert installed(engine) == (BEFORE, False, False)


def test_migration_works_whatever_the_search_path_of_the_writer(fresh):
    url, engine = fresh
    assert alembic(url, "upgrade", "head").returncode == 0
    _, (chunk,) = add_document(engine, [None])
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text("SET LOCAL search_path = ''"))
        connection.execute(
            text(
                "UPDATE sowknow.document_chunks SET embedding_vector ="
                " array_fill(0::real, ARRAY[1024])::public.vector WHERE id = :id"
            ),
            {"id": chunk},
        )


def test_upgrade_gives_up_behind_a_writer_and_lets_searches_through(fresh):
    url, engine = fresh
    _, (chunk,) = add_document(engine, [GOOD])
    with engine.begin() as writer:
        writer.execute(text(UPDATE), {"id": chunk, "vector": literal(FRESH)})
        done = alembic(url, "upgrade", "head")
        assert done.returncode != 0 and "lock timeout" in done.stderr
        assert installed(engine) == (BEFORE, False, False)
    with engine.connect() as reader:
        reader.execute(text("SELECT count(*) FROM sowknow.document_chunks"))  # transaction left open
        done = alembic(url, "upgrade", "head")
        assert done.returncode == 0, done.stderr
        done = alembic(url, "downgrade", BEFORE)
        assert done.returncode != 0 and "lock timeout" in done.stderr
    assert installed(engine) == (REVISION, True, True)


def test_locks(fresh):
    url, engine = fresh
    held = text(
        "SELECT mode FROM pg_locks WHERE pid = pg_backend_pid() AND relation = 'sowknow.document_chunks'::regclass"
    )
    for command, revisions, lock in (
        ("upgrade", f"{BEFORE}:head", "ShareRowExclusiveLock"),
        ("downgrade", f"{REVISION}:{BEFORE}", "AccessExclusiveLock"),
    ):
        done = alembic(url, command, revisions, "--sql")  # also: installable without alembic online
        assert done.returncode == 0, done.stderr
        script = done.stdout.replace("BEGIN;", "").replace("COMMIT;", "")
        with engine.begin() as connection:
            with connection.connection.cursor() as cursor:
                cursor.execute(script)  # without parameters, as psql does
            assert lock in connection.execute(held).scalars().all()
            assert connection.execute(text("SHOW lock_timeout")).scalar() == "0"  # not left behind


def test_disabled_trigger_is_the_quick_way_out(fresh):
    url, engine = fresh
    _, (chunk,) = add_document(engine, [ZERO])
    assert alembic(url, "upgrade", "head").returncode == 0
    with engine.connect() as reader:
        reader.execute(text("SELECT count(*) FROM sowknow.document_chunks"))
        execute(engine, "ALTER TABLE sowknow.document_chunks DISABLE TRIGGER trg_reject_zero_embedding")
    execute(engine, UPDATE, id=chunk, vector=literal(ZERO))
    execute(engine, "ALTER TABLE sowknow.document_chunks ENABLE TRIGGER trg_reject_zero_embedding")
    with pytest.raises(IntegrityError):
        execute(engine, UPDATE, id=chunk, vector=literal(ZERO))
