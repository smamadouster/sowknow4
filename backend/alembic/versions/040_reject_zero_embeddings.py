"""Refuse all-zero embedding vectors on document_chunks, whichever code writes them.

A zero vector has no direction, so semantic search never finds the chunk, yet it
looks embedded. The application silently stored 248,500 of them.

The trigger looks at writes only. Existing zero rows stay, can be repaired or set
to NULL, and accept updates that do not name embedding_vector in SET. An update
that does name it is judged by the value written alone: zero over an existing zero
is refused too, because it cannot be told apart from a failed re-embedding, after
which the caller would mark the document embedded. (A CHECK constraint would
refuse every update of the existing zero rows.)

Locks, both given up after 3 seconds so that writers never queue for long behind a
running embedding task; the migration then fails, changes nothing and can be rerun:
- upgrade: SHARE ROW EXCLUSIVE, blocks writes to document_chunks, not searches
- downgrade: ACCESS EXCLUSIVE, blocks searches too
No table scan or rewrite. See docs/ZERO_VECTOR_GUARD_RUNBOOK.md.

Revision: 040_reject_zero_embeddings
"""

from alembic import op

revision = "040_reject_zero_embeddings"
down_revision = "039_source_file_available"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    # SQLSTATE class 23 makes it an IntegrityError in SQLAlchemy over psycopg2, which all
    # embedding writers use. Over asyncpg it is a plain DBAPIError with the same sqlstate.
    # The message names the chunk only: no vector, text or filename.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION sowknow.reject_zero_embedding() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'all-zero embedding vector refused for document chunk %', NEW.id
                USING ERRCODE = '23Z01',
                      SCHEMA = TG_TABLE_SCHEMA,
                      TABLE = TG_TABLE_NAME,
                      COLUMN = 'embedding_vector',
                      CONSTRAINT = 'document_chunks_embedding_not_zero';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    # The norm is 0 only if every stored float4 is 0 or -0; for NULL the condition is
    # not true. Valid vectors never reach the function.
    op.execute(
        """
        CREATE OR REPLACE TRIGGER trg_reject_zero_embedding
        BEFORE INSERT OR UPDATE OF embedding_vector ON sowknow.document_chunks
        FOR EACH ROW WHEN (vector_norm(NEW.embedding_vector) = 0)
        EXECUTE FUNCTION sowknow.reject_zero_embedding();
        """
    )
    op.execute("SET LOCAL lock_timeout TO DEFAULT")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute("DROP TRIGGER IF EXISTS trg_reject_zero_embedding ON sowknow.document_chunks")
    op.execute("DROP FUNCTION IF EXISTS sowknow.reject_zero_embedding()")
    op.execute("SET LOCAL lock_timeout TO DEFAULT")
