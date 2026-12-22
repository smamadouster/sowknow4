# Zero vector guard runbook

Migration `040_reject_zero_embeddings` adds the trigger `trg_reject_zero_embedding` on
`sowknow.document_chunks`. PostgreSQL then refuses every all-zero `embedding_vector`,
whichever code writes it. **Install it only with the operator's approval.**

| Write | Result |
|---|---|
| INSERT, UPDATE, upsert or COPY of an all-zero vector (also `-0.0`, or values such as `1e-50` that float4 rounds to zero) | refused, the whole statement fails |
| valid vector, NULL | accepted |
| existing zero row: set to a valid vector or NULL | accepted |
| existing zero row: UPDATE of other columns | accepted |
| existing zero row: UPDATE that names `embedding_vector` and leaves it zero | **refused** |

The last case cannot be told apart from a failed re-embedding, after which the caller
would mark the document embedded. SQLAlchemy names only changed attributes, so ordinary
ORM code is not affected. `session.merge()` of a detached chunk, or a bulk update given
the whole row, does name it: use `session.add()` or pass the changed columns only. Nothing
in the application does this today, and a test checks it.

The error has SQLSTATE `23Z01` and constraint name `document_chunks_embedding_not_zero`.
In SQLAlchemy it is an `IntegrityError` (over asyncpg a plain `DBAPIError`).

## Before installing

1. Deploy `fix/embedding-flag-truth` first. Without it
   `recompute_embeddings_for_document` marks a document embedded although the database
   refused its vectors.
2. Do not run `scripts/backfill_null_chunks.py` any more: it requeues a refused batch for
   ever. Use the embedding repair tool.
3. `alembic current` must show `039_source_file_available`. If other migrations are
   pending they run in the same transaction and would hold the lock longer.
4. Check that nobody is writing. The embed stage keeps one transaction open for up to 512
   chunks, including the calls to the embed server, so this can last many minutes:

       SELECT a.pid, a.state, now() - a.xact_start AS age, l.mode
       FROM pg_locks l JOIN pg_stat_activity a USING (pid)
       WHERE l.relation = 'sowknow.document_chunks'::regclass AND l.mode <> 'AccessShareLock';

## Install

    docker exec sowknow-backend alembic upgrade 040_reject_zero_embeddings

It needs a SHARE ROW EXCLUSIVE lock: searches go on, writes to `document_chunks` wait. It
gives up after 3 seconds (`canceling statement due to lock timeout`), changes nothing and
can be run again. While it waits, new writers wait behind it, so leave some time between
tries. Once it has the lock it takes milliseconds: no table scan, no rewrite.

Check (expected: `O`):

    SELECT tgenabled FROM pg_trigger WHERE tgname = 'trg_reject_zero_embedding';

`scripts/deploy.sh` does not run migrations. `alembic upgrade head` does install this one,
and `scripts/deploy-production.sh`, `deploy-agentic-search.sh` and `sowknow_runbook.py`
run that command.

## Remove

At once, without blocking searches (it still waits for writers):

    SET lock_timeout = '3s';
    ALTER TABLE sowknow.document_chunks DISABLE TRIGGER trg_reject_zero_embedding;

Completely:

    docker exec sowknow-backend alembic downgrade 039_source_file_available

This needs an ACCESS EXCLUSIVE lock, so searches also wait, for 3 seconds at most. Any open
transaction that has read the table makes it give up. A later `alembic upgrade head`
installs the guard again.

## What to expect afterwards

- One zero vector fails its whole statement or transaction, so good vectors of the same
  batch are lost with it. With `fix/embedding-flag-truth` the application drops zeros
  before the write and the guard is only the last line of defence.
- `articles.embedding_vector` is not guarded.
- A tiny but non-zero vector is accepted, although cosine search cannot use it either
  (seen with a norm of 1e-25).
- The message names the chunk id only, but PostgreSQL logs the failed statement with its
  values (`log_min_error_statement`), and the text of a SQLAlchemy error quotes parameters,
  as for any other database error. The application's vector writes are UPDATEs by id and
  hold no chunk text; `generate_embeddings_batch` and `upgrade_embeddings_model` also write
  the chunk metadata.
- A full `pg_restore` works with zero rows in the dump, as triggers are created last.
  `--data-only` is refused unless `--disable-triggers` is given.
- Superusers bypass it with `session_replication_role = replica`.
- The embedding repair and its rollback work with it: they write valid vectors or NULL.

## Tests

    TEST_PG_URL=postgresql://user:password@host/postgres \
      python -m pytest tests/integration/test_zero_vector_guard_pg.py \
                       tests/integration/test_zero_vector_guard_callers_pg.py

The user must be a superuser of a disposable server. `TEST_PG_SCHEMA_SQL` may name a
`pg_dump --schema-only` of production; otherwise the tables are built from the models.
