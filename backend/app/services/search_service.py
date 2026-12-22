"""
Hybrid search service combining vector and keyword search
"""

import asyncio
import logging
import re
from typing import Any

from sqlalchemy import desc, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document, DocumentBucket, DocumentChunk
from app.models.user import User, UserRole
from app.services.embed_client import embedding_service
from app.services.pii_detection_service import pii_detection_service
from app.services.rerank_service import rerank_passages
from app.services.search_cache import SearchCache

logger = logging.getLogger(__name__)


class SearchResult:
    """Container for search results with relevance scores"""

    def __init__(
        self,
        chunk_id: str,
        document_id: str,
        document_name: str,
        document_bucket: str,
        chunk_text: str,
        chunk_index: int,
        page_number: int | None,
        semantic_score: float,
        keyword_score: float,
        final_score: float,
        result_type: str = "chunk",
        article_id: str | None = None,
        article_title: str | None = None,
        article_summary: str | None = None,
        match_source: str = "unknown",
        source_file_available: bool = True,
    ):
        self.chunk_id = chunk_id
        self.document_id = document_id
        self.document_name = document_name
        self.document_bucket = document_bucket
        self.chunk_text = chunk_text
        self.chunk_index = chunk_index
        self.page_number = page_number
        self.semantic_score = semantic_score
        self.keyword_score = keyword_score
        self.final_score = final_score
        self.result_type = result_type
        self.article_id = article_id
        self.article_title = article_title
        self.article_summary = article_summary
        self.match_source = match_source
        self.source_file_available = source_file_available


LANGUAGE_MAP = {
    "fr": "french",
    "en": "english",
    "de": "german",
    "es": "spanish",
    "it": "italian",
}


def _get_regconfig(language_code: str | None) -> str:
    """Map a language code to a PostgreSQL text-search config."""
    if not language_code:
        return "simple"
    return LANGUAGE_MAP.get(language_code.lower(), "simple")


class HybridSearchService:
    """Service for hybrid semantic and keyword search"""

    def __init__(
        self,
        semantic_weight: float = 0.7,
        keyword_weight: float = 0.3,
        min_score_threshold: float = 0.1,
    ):
        self.semantic_weight = semantic_weight
        self.keyword_weight = keyword_weight
        self.min_score_threshold = min_score_threshold

    def _get_user_bucket_filter(self, user: User) -> list[str]:
        """
        Get allowed buckets for user based on role.

        Role-Based Access Control (RBAC) - VIEW-ONLY access for search:

        ┌──────────────────────────────────────────────────────────────────────────────┐
        │ SEARCH ACCESS LEVELS (VIEW-ONLY - no upload/delete/modify permissions)       │
        ├──────────────────────────────────────────────────────────────────────────────┤
        │ ADMIN (full_access):              PUBLIC + CONFIDENTIAL buckets               │
        │ SUPERUSER (read_only_trusted):    PUBLIC + CONFIDENTIAL buckets               │
        │                                   ⚠️  VIEW-ONLY for confidential documents    │
        │                                   ⚠️  Can SEE but NOT upload/delete/modify    │
        │ USER (public_only):               PUBLIC bucket only                          │
        └──────────────────────────────────────────────────────────────────────────────┘

        IMPORTANT: SuperUser role has VIEW-ONLY access to confidential documents.
        - SuperUsers can SEARCH and READ confidential documents
        - SuperUsers CANNOT upload to confidential bucket
        - SuperUsers CANNOT delete or modify confidential documents
        - This is a search-specific permission; actual document operations are
          enforced separately in document_service.py

        Args:
            user: Current user requesting bucket filter

        Returns:
            List of allowed bucket values for search operations:
            - [DocumentBucket.PUBLIC.value, DocumentBucket.CONFIDENTIAL.value] for Admin/SuperUser
            - [DocumentBucket.PUBLIC.value] for regular Users
        """
        if user.role == UserRole.ADMIN:
            # Admins see all documents
            return [DocumentBucket.PUBLIC.value, DocumentBucket.CONFIDENTIAL.value]
        elif user.role == UserRole.SUPERUSER:
            # Super users see all documents (VIEW-ONLY for confidential)
            return [DocumentBucket.PUBLIC.value, DocumentBucket.CONFIDENTIAL.value]
        else:
            # Regular users only see public documents
            return [DocumentBucket.PUBLIC.value]

    async def semantic_search(
        self,
        query: str,
        limit: int = 50,
        offset: int = 0,
        db: AsyncSession = None,
        user: User = None,
    ) -> list[SearchResult]:
        """
        Perform vector similarity search using pgvector.

        Returns an empty list when the embedding model is unavailable (backend
        container runs without sentence_transformers — heavy ML is exclusively
        in the celery-worker).  Hybrid search will fall back to keyword-only.

        Args:
            query: Search query text
            limit: Maximum number of results
            offset: Number of results to skip
            db: Database session
            user: Current user for access control

        Returns:
            List of search results
        """
        logger.info("semantic_search START query=%s", query)
        # Skip semantic search when model is unavailable (backend container)
        if not embedding_service.can_embed:
            logger.info(
                "Semantic search skipped: embedding model not loaded in this container "
                "(backend runs requirements-minimal.txt without sentence_transformers). "
                "Keyword-only results will be returned."
            )
            return []
        if not query.strip():
            return []  # nothing to embed; raising would roll back the caller's session
        logger.info("semantic_search CONTINUING query=%s", query)

        # Generate query embedding (with cache).
        # P0 (2026-07-28): encode_query is a SYNC httpx call — invoked directly
        # here it blocked the entire single-worker event loop for the full
        # HTTP round trip + retries, freezing /health and getting the backend
        # killed by watchdogs whenever embed servers were busy. Offload to a
        # thread so the loop stays responsive.
        cached_embedding = SearchCache.get_embedding(query)
        if cached_embedding is not None:
            query_embedding = cached_embedding
        else:
            query_embedding = await asyncio.to_thread(embedding_service.encode_query, query)
            SearchCache.set_embedding(query, query_embedding)
        embedding_array = "[" + ",".join(map(str, query_embedding)) + "]"

        # Get user bucket filter
        bucket_filter = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        # Build SQL query for vector similarity using pgvector's cosine distance operator
        # Uses embedding_vector column for pgvector operations
        #
        # P0 fix (2026-07-28): two-stage candidate pool, ACL filter on the
        # DENORMALIZED document_chunks.bucket (migration 034) so the filter is
        # on the same table as the vector index. Filtering via JOIN on
        # documents.bucket made the planner abandon HNSW and exact-sort 1.1M
        # vectors. iterative_scan=strict_order lets pgvector 0.8 walk the
        # graph until the filtered LIMIT is satisfied (no recall collapse).
        candidate_pool = max((limit + offset) * 10, 500)
        await db.execute(text("SET LOCAL hnsw.iterative_scan = 'strict_order'"))
        sql_query = text("""
            WITH candidates AS (
                SELECT
                    id,
                    document_id,
                    chunk_text,
                    chunk_index,
                    page_number,
                    bucket,
                    1 - (embedding_vector <=> CAST(:embedding AS vector)) as similarity
                FROM document_chunks
                WHERE embedding_vector IS NOT NULL
                  AND bucket = ANY(:buckets)
                  -- Degenerate chunks ("-", ",", OCR fragments) embed near the
                  -- corpus mean and outrank real content on every query.
                  AND length(chunk_text) >= 30
                ORDER BY embedding_vector <=> CAST(:embedding AS vector)
                LIMIT :pool
            )
            SELECT
                c.id as chunk_id,
                c.document_id,
                COALESCE(d.original_filename, d.filename) as document_name,
                d.source_file_available as source_file_available,
                c.bucket as document_bucket,
                c.chunk_text,
                c.chunk_index,
                c.page_number,
                c.similarity
            FROM candidates c
            JOIN documents d ON c.document_id = d.id
            -- Belt-and-braces ACL: while migration 034's backfill is in flight,
            -- chunk buckets may be NULL; the join filter guarantees no
            -- confidential chunk can ever leak through this path.
            WHERE d.bucket::text = ANY(:buckets)
            ORDER BY c.similarity DESC
            LIMIT :limit OFFSET :offset
        """)

        result = await db.execute(
            sql_query,
            {
                "embedding": embedding_array,
                "buckets": bucket_filter,
                "pool": candidate_pool,
                "limit": limit,
                "offset": offset,
            },
        )

        search_results = []
        for row in result:
            search_results.append(
                SearchResult(
                    chunk_id=str(row.chunk_id),
                    document_id=str(row.document_id),
                    document_name=row.document_name,
                    document_bucket=row.document_bucket,
                    chunk_text=row.chunk_text,
                    chunk_index=row.chunk_index,
                    page_number=row.page_number,
                    semantic_score=float(row.similarity),
                    keyword_score=0.0,
                    final_score=float(row.similarity),  # Will be recalculated
                    match_source="semantic",
                    source_file_available=bool(row.source_file_available),
                )
            )

        return search_results

    async def keyword_search(
        self,
        query: str,
        limit: int = 50,
        offset: int = 0,
        db: AsyncSession = None,
        user: User = None,
        regconfig: str = "simple",
    ) -> list[SearchResult]:
        """
        Perform keyword full-text search using PostgreSQL tsvector.

        Uses the GIN-indexed search_vector column with ts_rank_cd scoring and
        per-row language stemming.  Falls back to an empty list when
        search_vector has not been populated yet (e.g. before migration 009).

        Args:
            query: Search query text
            limit: Maximum number of results
            offset: Number of results to skip
            db: Database session
            user: Current user for access control
            regconfig: PostgreSQL text-search config (e.g. 'english', 'french', 'simple')

        Returns:
            List of search results ordered by ts_rank_cd descending
        """
        bucket_filter = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        # plainto_tsquery converts free-form text to a tsquery (automatic AND,
        # stemming, stop-word removal) — safe with parameterised input.
        #
        # Multi-config strategy (2026-08-04): search_vector is stemmed with the
        # chunk's search_language (default 'french'), but queries were matched
        # only with 'simple' — non-stemmed lexemes. A French-stemmed body
        # ("vaccination" → lexeme 'vaccin') never matched the 'simple' query
        # lexeme, so keyword-in-body recall collapsed (verified live:
        # "vaccination" → 0 simple hits vs 1 french hit; "contrat de bail"
        # → 159 vs 395). Match against the caller regconfig PLUS 'french',
        # 'english' and 'simple' so the stored stemmed lexemes are hit
        # regardless of the vault's language mix. Rank uses GREATEST across
        # configs (monotonic, no double-counting when the caller config is
        # already french/english) with the phrase boost preserved.
        #
        # Accent-folding (migration 036, 2026-08-04): French lexemes keep
        # accents ('présence' → 'présenc'), so an unaccented query missed every
        # accented body match (verified live: 'presence' → 0 vs 'présence' →
        # thousands). Migration 036 re-stems the stored vectors with
        # sowknow.unaccent() applied; every config is matched against
        # sowknow.unaccent(:query). The raw-query branches matched nothing
        # post-backfill (verified live 2026-08-05: accented branch 0 vs
        # unaccented 1236) and were pruned — the unaccented branches subsume
        # them for both accented and unaccented queries.
        sql_query = text("""
            SELECT
                dc.id          AS chunk_id,
                dc.document_id,
                COALESCE(d.original_filename, d.filename) AS document_name,
                d.source_file_available AS source_file_available,
                d.bucket       AS document_bucket,
                dc.chunk_text,
                dc.chunk_index,
                dc.page_number,
                COALESCE(GREATEST(
                    ts_rank_cd(dc.search_vector, plainto_tsquery(CAST(:regconfig AS regconfig), sowknow.unaccent(:query)), 32),
                    ts_rank_cd(dc.search_vector, plainto_tsquery('french', sowknow.unaccent(:query)), 32),
                    ts_rank_cd(dc.search_vector, plainto_tsquery('english', sowknow.unaccent(:query)), 32),
                    ts_rank_cd(dc.search_vector, plainto_tsquery('simple', sowknow.unaccent(:query)), 32)
                ), 0) * 1.2
                + COALESCE(GREATEST(
                    ts_rank_cd(dc.search_vector, phraseto_tsquery(CAST(:regconfig AS regconfig), sowknow.unaccent(:query)), 32),
                    ts_rank_cd(dc.search_vector, phraseto_tsquery('french', sowknow.unaccent(:query)), 32),
                    ts_rank_cd(dc.search_vector, phraseto_tsquery('english', sowknow.unaccent(:query)), 32),
                    ts_rank_cd(dc.search_vector, phraseto_tsquery('simple', sowknow.unaccent(:query)), 32)
                ), 0) * 3.0
                AS rank
            FROM sowknow.document_chunks dc
            JOIN sowknow.documents d ON dc.document_id = d.id
            WHERE d.bucket::text = ANY(:buckets)
              AND dc.search_vector IS NOT NULL
              AND (
                  dc.search_vector @@ plainto_tsquery(CAST(:regconfig AS regconfig), sowknow.unaccent(:query))
                  OR dc.search_vector @@ plainto_tsquery('french', sowknow.unaccent(:query))
                  OR dc.search_vector @@ plainto_tsquery('english', sowknow.unaccent(:query))
                  OR dc.search_vector @@ plainto_tsquery('simple', sowknow.unaccent(:query))
              )
            ORDER BY rank DESC
            LIMIT :limit OFFSET :offset
        """)

        result = await db.execute(
            sql_query,
            {
                "query": query,
                "regconfig": regconfig,
                "buckets": bucket_filter,
                "limit": limit,
                "offset": offset,
            },
        )

        search_results = []
        for row in result:
            # ts_rank_cd × phrase/lang boosts is unbounded (observed 2.0–3.6 for
            # common single terms) and was saturating final_score at the 1.0
            # cap, making every boilerplate match "highly_relevant" (P0,
            # 2026-07-28). Squash to (0,1) with rank/(1+rank) — monotonic, so
            # ordering is unchanged, but the scale now means something.
            raw_rank = float(row.rank)
            kw_score = raw_rank / (1.0 + raw_rank) if raw_rank > 0 else 0.0
            search_results.append(
                SearchResult(
                    chunk_id=str(row.chunk_id),
                    document_id=str(row.document_id),
                    document_name=row.document_name,
                    document_bucket=row.document_bucket,
                    chunk_text=row.chunk_text,
                    chunk_index=row.chunk_index,
                    page_number=row.page_number,
                    semantic_score=0.0,
                    keyword_score=kw_score,
                    final_score=kw_score,  # Will be recalculated by hybrid_search
                    match_source="keyword",
                    source_file_available=bool(row.source_file_available),
                )
            )

        # Fallback: filename trigram similarity for typos when tsvector returns <3 results
        if len(search_results) < 3 and len(query.strip()) >= 2:
            fallback = await self._trigram_fallback_search(query=query, limit=limit, db=db, user=user)
            seen = {r.chunk_id for r in search_results}
            for r in fallback:
                if r.chunk_id not in seen:
                    search_results.append(r)

        return search_results

    async def tag_search(
        self,
        query: str,
        limit: int = 50,
        offset: int = 0,
        db: AsyncSession = None,
        user: User = None,
    ) -> list[SearchResult]:
        """
        Search for documents by tag name.

        Matches documents that have a tag containing the query string
        (case-insensitive partial match on tag_name).

        Args:
            query: Tag search string (e.g., "doa", "finance", "medical")
            limit: Maximum number of results
            offset: Number of results to skip
            db: Database session
            user: Current user for access control

        Returns:
            List of search results for documents with matching tags
        """
        if not query or len(query.strip()) < 2:
            return []

        bucket_filter = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        sql_query = text("""
            SELECT DISTINCT
                d.id as doc_id,
                d.id as document_id,
                COALESCE(d.original_filename, d.filename) AS document_name,
                d.bucket AS document_bucket,
                d.page_count,
                t.tag_name,
                t.tag_type,
                1.0 AS similarity
            FROM sowknow.documents d
            JOIN sowknow.tags t ON d.id = t.target_id AND t.target_type = 'document'
            WHERE d.bucket::text = ANY(:buckets)
              AND d.status != 'error'
              AND LOWER(t.tag_name) LIKE LOWER(:query_pattern)
            ORDER BY t.tag_type, t.tag_name
            LIMIT :limit OFFSET :offset
        """)

        result = await db.execute(
            sql_query,
            {
                "query_pattern": f"%{query}%",
                "buckets": bucket_filter,
                "limit": limit,
                "offset": offset,
            },
        )

        search_results = []
        for row in result:
            search_results.append(
                SearchResult(
                    chunk_id=str(row.doc_id),
                    document_id=str(row.document_id),
                    document_name=row.document_name,
                    document_bucket=row.document_bucket,
                    chunk_text=f"[Tag: {row.tag_name} (type: {row.tag_type})]",
                    chunk_index=0,
                    page_number=row.page_count,
                    semantic_score=float(row.similarity),
                    keyword_score=float(row.similarity),
                    final_score=float(row.similarity),
                    result_type="tag_match",
                    match_source="tag",
                )
            )

        return search_results

    async def _filename_search(
        self,
        query: str,
        limit: int = 20,
        db: AsyncSession = None,
        user: User = None,
    ) -> list[SearchResult]:
        """Search documents by original_filename (case-insensitive ILIKE).

        Returns SearchResult objects where chunk_text is set to the filename
        so that downstream excerpt building still works.
        """
        if not query or len(query.strip()) < 2:
            return []

        bucket_filter = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        sql_query = text("""
            SELECT
                d.id as document_id,
                COALESCE(d.original_filename, d.filename) as document_name,
                d.bucket as document_bucket,
                d.page_count,
                d.mime_type,
                d.created_at
            FROM sowknow.documents d
            WHERE d.bucket::text = ANY(:buckets)
              AND d.status != 'error'
              AND (
                  sowknow.unaccent(COALESCE(d.original_filename, '')) ILIKE :query_pattern
                  OR sowknow.unaccent(COALESCE(d.filename, '')) ILIKE :query_pattern
              )
            ORDER BY d.created_at DESC
            LIMIT :limit
        """)

        result = await db.execute(
            sql_query,
            {
                "query_pattern": f"%{query}%",
                "buckets": bucket_filter,
                "limit": limit,
            },
        )

        search_results = []
        for row in result:
            doc_name = row.document_name or "—"
            search_results.append(
                SearchResult(
                    chunk_id=str(row.document_id),  # reuse doc_id as chunk_id for dedup
                    document_id=str(row.document_id),
                    document_name=doc_name,
                    document_bucket=row.document_bucket,
                    chunk_text=f"[Filename match: {doc_name}]",
                    chunk_index=0,
                    page_number=row.page_count,
                    semantic_score=0.0,
                    keyword_score=1.0,
                    final_score=0.0,
                    result_type="filename_match",
                    match_source="filename",
                )
            )

        return search_results

    async def document_search(
        self,
        query: str,
        limit: int = 100,
        db: AsyncSession = None,
        user: User = None,
    ) -> list[SearchResult]:
        """Fast metadata-only search over the documents table.

        Uses the existing GIN-indexed title_search_vector (migration 025) and
        ILIKE on filename columns (now backed by trigram indexes, migration 032).
        This avoids hitting the much larger document_chunks table, making it
        suitable for the /documents list endpoint on deployments with 10k+ docs.

        Args:
            query: Search query text
            limit: Maximum number of results
            db: Database session
            user: Current user for access control

        Returns:
            List of search results ordered by created_at DESC
        """
        if not query or len(query.strip()) < 2:
            return []

        bucket_filter = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        sql_query = text("""
            SELECT
                d.id as document_id,
                COALESCE(d.original_filename, d.filename) as document_name,
                d.bucket as document_bucket,
                d.page_count,
                d.created_at,
                'metadata' as match_type
            FROM sowknow.documents d
            WHERE d.bucket::text = ANY(:buckets)
              AND d.status != 'error'
              AND d.title_search_vector @@ plainto_tsquery('simple', :query)
            UNION
            SELECT
                d.id as document_id,
                COALESCE(d.original_filename, d.filename) as document_name,
                d.bucket as document_bucket,
                d.page_count,
                d.created_at,
                'filename' as match_type
            FROM sowknow.documents d
            WHERE d.bucket::text = ANY(:buckets)
              AND d.status != 'error'
              AND (
                  sowknow.unaccent(COALESCE(d.original_filename, '')) ILIKE :query_pattern
                  OR sowknow.unaccent(COALESCE(d.filename, '')) ILIKE :query_pattern
              )
            ORDER BY created_at DESC
            LIMIT :limit
        """)

        result = await db.execute(
            sql_query,
            {
                "query": query,
                "query_pattern": f"%{query}%",
                "buckets": bucket_filter,
                "limit": limit,
            },
        )

        search_results = []
        for row in result:
            doc_name = row.document_name or "—"
            search_results.append(
                SearchResult(
                    chunk_id=str(row.document_id),
                    document_id=str(row.document_id),
                    document_name=doc_name,
                    document_bucket=row.document_bucket,
                    chunk_text=f"[Document match: {doc_name}]",
                    chunk_index=0,
                    page_number=row.page_count,
                    semantic_score=0.0,
                    keyword_score=0.0,
                    final_score=0.0,
                    result_type="document_metadata",
                    match_source="document_metadata",
                )
            )

        return search_results

    async def article_semantic_search(
        self,
        query: str,
        limit: int = 30,
        db: AsyncSession = None,
        user: User = None,
    ) -> list[SearchResult]:
        """Semantic search over articles using pgvector."""
        if not query.strip() or not embedding_service.can_embed:
            return []

        # Same embedding cache as semantic_search — the chunk + article vector
        # legs of hybrid_search run back-to-back on the same query, so caching
        # avoids a second ~450ms embed-server round-trip per search.
        cached_embedding = SearchCache.get_embedding(query)
        if cached_embedding is not None:
            query_embedding = cached_embedding
        else:
            query_embedding = await asyncio.to_thread(embedding_service.encode_query, query)
            SearchCache.set_embedding(query, query_embedding)
        embedding_array = "[" + ",".join(map(str, query_embedding)) + "]"
        bucket_filter = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        # Same two-stage candidate-pool pattern as semantic_search (P0 fix
        # 2026-07-28): bucket is native to articles, so the ANN query filters
        # ACL directly with iterative_scan for correct filtered recall.
        candidate_pool = max(limit * 10, 300)
        await db.execute(text("SET LOCAL hnsw.iterative_scan = 'strict_order'"))
        sql_query = text("""
            WITH candidates AS (
                SELECT
                    id,
                    document_id,
                    bucket,
                    title,
                    summary,
                    status,
                    1 - (embedding_vector <=> CAST(:embedding AS vector)) as similarity
                FROM sowknow.articles
                WHERE embedding_vector IS NOT NULL
                  AND bucket = ANY(:buckets)
                  AND status = 'indexed'
                ORDER BY embedding_vector <=> CAST(:embedding AS vector)
                LIMIT :pool
            )
            SELECT
                c.id as article_id,
                c.document_id,
                COALESCE(d.original_filename, d.filename) as document_name,
                c.bucket as document_bucket,
                c.title,
                c.summary,
                c.similarity
            FROM candidates c
            JOIN sowknow.documents d ON c.document_id = d.id
            ORDER BY c.similarity DESC
            LIMIT :limit
        """)

        result = await db.execute(
            sql_query,
            {
                "embedding": embedding_array,
                "buckets": bucket_filter,
                "pool": candidate_pool,
                "limit": limit,
            },
        )

        return [
            SearchResult(
                chunk_id=str(row.article_id),
                document_id=str(row.document_id),
                document_name=row.document_name,
                document_bucket=row.document_bucket,
                chunk_text=row.summary,
                chunk_index=0,
                page_number=None,
                semantic_score=float(row.similarity),
                keyword_score=0.0,
                final_score=float(row.similarity),
                result_type="article",
                article_id=str(row.article_id),
                article_title=row.title,
                article_summary=row.summary,
                match_source="article_semantic",
            )
            for row in result
        ]

    async def _trigram_fallback_search(
        self,
        query: str,
        limit: int = 50,
        db: AsyncSession = None,
        user: User = None,
    ) -> list[SearchResult]:
        """
        Fallback keyword search using pg_trgm similarity for typo tolerance.
        Only called when standard tsvector search returns very few results.

        Filename-only: trigram similarity over chunk_text was dropped
        (2026-07-29) — at 1.37M chunks the GIN trgm index matched 40k+
        candidates and the query took 5-13s for ~0-2 noise results, which
        timed out collection builds and slowed user searches. Filenames
        (7k documents) are the high-value typo case and scan in ms.
        """
        bucket_filter = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        sql_query = text("""
            SELECT
                dc.id as chunk_id,
                dc.document_id,
                COALESCE(d.original_filename, d.filename) as document_name,
                d.bucket as document_bucket,
                dc.chunk_text,
                dc.chunk_index,
                dc.page_number,
                similarity(COALESCE(d.original_filename, d.filename), :query) as rank
            FROM sowknow.documents d
            JOIN sowknow.document_chunks dc
              ON dc.document_id = d.id AND dc.chunk_index = 0
            WHERE d.bucket::text = ANY(:buckets)
              AND COALESCE(d.original_filename, d.filename) % :query
            ORDER BY rank DESC
            LIMIT :limit
        """)

        result = await db.execute(
            sql_query,
            {
                "query": query,
                "buckets": bucket_filter,
                "limit": limit,
            },
        )

        return [
            SearchResult(
                chunk_id=str(row.chunk_id),
                document_id=str(row.document_id),
                document_name=row.document_name,
                document_bucket=row.document_bucket,
                chunk_text=row.chunk_text,
                chunk_index=row.chunk_index,
                page_number=row.page_number,
                semantic_score=0.0,
                keyword_score=float(row.rank),
                final_score=float(row.rank),
                match_source="fallback",
            )
            for row in result
        ]

    async def _substring_fallback_search(
        self,
        query: str,
        limit: int = 20,
        db: AsyncSession = None,
        user: User = None,
    ) -> list[SearchResult]:
        """Direct substring fallback using ILIKE.

        Catches edge cases where PostgreSQL tsvector tokenization rules
        prevent a match (e.g. hyphenated words, raw numbers, code tokens).
        """
        if not query or len(query.strip()) < 2:
            return []

        bucket_filter = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        sql_query = text("""
            SELECT DISTINCT ON (dc.document_id)
                dc.id as chunk_id,
                dc.document_id,
                COALESCE(d.original_filename, d.filename) as document_name,
                d.bucket as document_bucket,
                dc.chunk_text,
                dc.chunk_index,
                dc.page_number
            FROM sowknow.document_chunks dc
            JOIN sowknow.documents d ON dc.document_id = d.id
            WHERE d.bucket::text = ANY(:buckets)
              AND d.status != 'error'
              AND dc.chunk_text ILIKE :query_pattern
            ORDER BY dc.document_id, dc.chunk_index
            LIMIT :limit
        """)

        result = await db.execute(
            sql_query,
            {
                "query_pattern": f"%{query}%",
                "buckets": bucket_filter,
                "limit": limit,
            },
        )

        return [
            SearchResult(
                chunk_id=str(row.chunk_id),
                document_id=str(row.document_id),
                document_name=row.document_name,
                document_bucket=row.document_bucket,
                chunk_text=row.chunk_text,
                chunk_index=row.chunk_index,
                page_number=row.page_number,
                semantic_score=0.0,
                keyword_score=0.5,
                final_score=0.5,
                match_source="fallback",
            )
            for row in result
        ]

    async def article_keyword_search(
        self,
        query: str,
        limit: int = 30,
        db: AsyncSession = None,
        user: User = None,
        regconfig: str = "simple",
    ) -> list[SearchResult]:
        """Full-text search over articles using tsvector."""
        bucket_filter = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        # Same multi-config + accent-folding strategy as keyword_search
        # (2026-08-04): article search_vector is stemmed with search_language
        # (default 'french'), so match caller regconfig + french + english +
        # simple against the accent-folded query. Rank via GREATEST with the
        # phrase boost preserved (chunk version). Raw-query branches were
        # pruned 2026-08-05 (migration 036 backfill complete).
        sql_query = text("""
            SELECT
                a.id as article_id,
                a.document_id,
                COALESCE(d.original_filename, d.filename) as document_name,
                a.bucket as document_bucket,
                a.title,
                a.summary,
                COALESCE(GREATEST(
                    ts_rank_cd(a.search_vector, plainto_tsquery(CAST(:regconfig AS regconfig), sowknow.unaccent(:query)), 32),
                    ts_rank_cd(a.search_vector, plainto_tsquery('french', sowknow.unaccent(:query)), 32),
                    ts_rank_cd(a.search_vector, plainto_tsquery('english', sowknow.unaccent(:query)), 32),
                    ts_rank_cd(a.search_vector, plainto_tsquery('simple', sowknow.unaccent(:query)), 32)
                ), 0) * 1.2
                + COALESCE(GREATEST(
                    ts_rank_cd(a.search_vector, phraseto_tsquery(CAST(:regconfig AS regconfig), sowknow.unaccent(:query)), 32),
                    ts_rank_cd(a.search_vector, phraseto_tsquery('french', sowknow.unaccent(:query)), 32),
                    ts_rank_cd(a.search_vector, phraseto_tsquery('english', sowknow.unaccent(:query)), 32),
                    ts_rank_cd(a.search_vector, phraseto_tsquery('simple', sowknow.unaccent(:query)), 32)
                ), 0) * 3.0
                AS rank
            FROM sowknow.articles a
            JOIN sowknow.documents d ON a.document_id = d.id
            WHERE a.bucket = ANY(:buckets)
              AND a.search_vector IS NOT NULL
              AND (
                  a.search_vector @@ plainto_tsquery(CAST(:regconfig AS regconfig), sowknow.unaccent(:query))
                  OR a.search_vector @@ plainto_tsquery('french', sowknow.unaccent(:query))
                  OR a.search_vector @@ plainto_tsquery('english', sowknow.unaccent(:query))
                  OR a.search_vector @@ plainto_tsquery('simple', sowknow.unaccent(:query))
              )
            ORDER BY rank DESC
            LIMIT :limit
        """)

        result = await db.execute(
            sql_query,
            {
                "query": query,
                "regconfig": regconfig,
                "buckets": bucket_filter,
                "limit": limit,
            },
        )

        # Same unbounded-rank squash as keyword_search (P0, 2026-07-28).
        def _squashed(rank: float) -> float:
            return rank / (1.0 + rank) if rank > 0 else 0.0

        return [
            SearchResult(
                chunk_id=str(row.article_id),
                document_id=str(row.document_id),
                document_name=row.document_name,
                document_bucket=row.document_bucket,
                chunk_text=row.summary,
                chunk_index=0,
                page_number=None,
                semantic_score=0.0,
                keyword_score=_squashed(float(row.rank)),
                final_score=_squashed(float(row.rank)),
                result_type="article",
                article_id=str(row.article_id),
                article_title=row.title,
                article_summary=row.summary,
                match_source="article_keyword",
            )
            for row in result
        ]

    async def hybrid_search(
        self,
        query: str,
        limit: int = 50,
        offset: int = 0,
        db: AsyncSession = None,
        user: User = None,
        timeout: float = 8.0,
        regconfig: str = "simple",
        rerank: bool = True,
    ) -> dict[str, Any]:
        """
        Perform hybrid search combining semantic and keyword results.

        Sub-searches run sequentially to avoid concurrent use of the same
        AsyncSession (which causes PendingRollbackError).  If the overall
        wall-clock time exceeds ``timeout`` seconds any pending sub-search is
        cancelled and the result is marked ``partial=True`` with a human-readable
        ``warning``.

        Args:
            query: Search query text
            limit: Maximum number of results
            offset: Number of results to skip
            db: Database session
            user: Current user for access control
            timeout: Maximum seconds to wait before returning partial results

        Returns:
            Dictionary with results, metadata, and optional partial/warning flags
        """
        # Check for PII in query for privacy protection
        has_pii = pii_detection_service.detect_pii(query)
        pii_summary = None

        if has_pii:
            pii_summary = pii_detection_service.get_pii_summary(query)
            logger.warning(
                f"PII detected in search query by user {user.email if user else 'unknown'}: {pii_summary['detected_types']}"
            )

        # Run chunk + article + tag searches sequentially to avoid concurrent
        # use of the same AsyncSession (which causes PendingRollbackError).
        # Timeouts are removed because asyncio.wait_for cancellation can
        # leave the asyncpg connection in an invalid transaction state.
        async def _safe_call(name: str, coro) -> list[SearchResult]:
            logger.info("_safe_call START name=%s", name)
            try:
                result = await coro
                logger.info("_safe_call DONE name=%s result_count=%d", name, len(result))
                return result
            except Exception as exc:
                logger.warning("Search sub-query %s failed: %s", name, exc)
                # Rollback so the session is reusable for subsequent sub-queries
                try:
                    await db.rollback()
                except Exception:
                    pass
                return []

        semantic_results = await _safe_call(
            "semantic", self.semantic_search(query=query, limit=limit * 2, offset=0, db=db, user=user)
        )
        # Pass the caller-supplied regconfig (e.g. 'french' when the query
        # language is detected).  keyword_search() now uses a dual-query
        # strategy that boosts language-specific matches while still matching
        # via 'simple' as a fallback, so cross-language misses are prevented
        # without sacrificing stemming precision.
        keyword_results = await _safe_call(
            "keyword",
            self.keyword_search(query=query, limit=limit * 2, offset=0, db=db, user=user, regconfig=regconfig),
        )
        filename_results = await _safe_call(
            "filename", self._filename_search(query=query, limit=limit, db=db, user=user)
        )
        article_sem_results = await _safe_call(
            "article_semantic", self.article_semantic_search(query=query, limit=limit, db=db, user=user)
        )
        article_kw_results = await _safe_call(
            "article_keyword",
            self.article_keyword_search(query=query, limit=limit, db=db, user=user, regconfig=regconfig),
        )
        tag_results = await _safe_call("tag", self.tag_search(query=query, limit=limit, offset=0, db=db, user=user))

        is_partial = False

        # Merge results using RRF (Reciprocal Rank Fusion)
        merged_scores = {}

        # Add semantic scores (k=10 for sharper top-rank differentiation)
        k = 10
        for rank, result in enumerate(semantic_results):
            score = 1 / (k + rank + 1)
            if result.chunk_id not in merged_scores:
                merged_scores[result.chunk_id] = {
                    "result": result,
                    "semantic_score": result.semantic_score,
                    "keyword_score": result.keyword_score,
                    "rrf_score": score,
                }
            else:
                merged_scores[result.chunk_id]["rrf_score"] += score
                merged_scores[result.chunk_id]["semantic_score"] = max(
                    merged_scores[result.chunk_id]["semantic_score"],
                    result.semantic_score,
                )

        # Add keyword scores (k=10)
        for rank, result in enumerate(keyword_results):
            score = 1 / (k + rank + 1)
            if result.chunk_id not in merged_scores:
                merged_scores[result.chunk_id] = {
                    "result": result,
                    "semantic_score": result.semantic_score,
                    "keyword_score": result.keyword_score,
                    "rrf_score": score,
                }
            else:
                merged_scores[result.chunk_id]["rrf_score"] += score
                merged_scores[result.chunk_id]["keyword_score"] = max(
                    merged_scores[result.chunk_id]["keyword_score"],
                    result.keyword_score,
                )

        # Add filename match results with 1.3x boost — finding a document by name
        # is a strong relevance signal and must surface even when content chunks
        # do not strongly match the query.
        filename_boost = 1.3
        for rank, result in enumerate(filename_results):
            key = f"filename:{result.document_id}"
            score = filename_boost / (k + rank + 1)
            if key not in merged_scores:
                merged_scores[key] = {
                    "result": result,
                    "semantic_score": 0.0,
                    "keyword_score": 1.0,
                    "rrf_score": score,
                }
            else:
                merged_scores[key]["rrf_score"] += score
                merged_scores[key]["keyword_score"] = max(merged_scores[key]["keyword_score"], 1.0)

        # Add article results with 1.2x boost (articles are more coherent than raw chunks)
        article_boost = 1.2
        for rank, result in enumerate(article_sem_results):
            key = f"article:{result.article_id}"
            score = article_boost / (k + rank + 1)
            if key not in merged_scores:
                merged_scores[key] = {
                    "result": result,
                    "semantic_score": result.semantic_score,
                    "keyword_score": 0.0,
                    "rrf_score": score,
                }
            else:
                merged_scores[key]["rrf_score"] += score
                merged_scores[key]["semantic_score"] = max(
                    merged_scores[key]["semantic_score"],
                    result.semantic_score,
                )

        for rank, result in enumerate(article_kw_results):
            key = f"article:{result.article_id}"
            score = article_boost / (k + rank + 1)
            if key not in merged_scores:
                merged_scores[key] = {
                    "result": result,
                    "semantic_score": 0.0,
                    "keyword_score": result.keyword_score,
                    "rrf_score": score,
                }
            else:
                merged_scores[key]["rrf_score"] += score
                merged_scores[key]["keyword_score"] = max(
                    merged_scores[key]["keyword_score"],
                    result.keyword_score,
                )

        # Add tag match results with 1.5x boost (tag matches are highly relevant)
        tag_boost = 1.5
        for rank, result in enumerate(tag_results):
            key = f"tag:{result.document_id}"
            score = tag_boost / (k + rank + 1)
            if key not in merged_scores:
                merged_scores[key] = {
                    "result": result,
                    "semantic_score": result.semantic_score,
                    "keyword_score": result.keyword_score,
                    "rrf_score": score,
                }
            else:
                merged_scores[key]["rrf_score"] += score
                merged_scores[key]["semantic_score"] = max(
                    merged_scores[key]["semantic_score"],
                    result.semantic_score,
                )
                merged_scores[key]["keyword_score"] = max(
                    merged_scores[key]["keyword_score"],
                    result.keyword_score,
                )

        # Adaptive weights: short queries (<=3 words) benefit more from keyword match
        word_count = len(query.split())
        if word_count <= 3:
            sem_w, kw_w = 0.4, 0.6
        else:
            sem_w, kw_w = self.semantic_weight, self.keyword_weight

        # Phase 3: When semantic search is unavailable (embed server down),
        # shift all weight to keyword so results are not silently dropped.
        if not semantic_results and not embedding_service.can_embed:
            sem_w, kw_w = 0.0, 1.0
            logger.warning(
                "Semantic search unavailable (embed server down) — "
                "using keyword-only search with full weight for query='%s'",
                query,
            )

        # Dynamic minimum threshold: lowered from 0.25/0.15 to 0.08/0.05 so that
        # keyword-only matches (e.g. when embed server is down) are not silently
        # dropped for short queries.
        if word_count <= 3:
            min_threshold = max(self.min_score_threshold, 0.08)
        else:
            min_threshold = max(self.min_score_threshold, 0.05)

        # Calculate final scores
        for _chunk_id, data in merged_scores.items():
            result = data["result"]
            semantic = data["semantic_score"]
            keyword = data["keyword_score"]
            rrf = data["rrf_score"]

            # Blend raw similarity with RRF (Reciprocal Rank Fusion).
            # RRF provides rank-based differentiation; raw scores provide
            # absolute quality. k=10 amplifies rank differences in the
            # top results so source citations don't all show the same %.
            raw_score = sem_w * semantic + kw_w * keyword
            final_score = raw_score + rrf
            result.final_score = min(final_score, 1.0)

            # Determine merged match_source for chunk results
            if result.result_type == "chunk":
                if semantic > 0 and keyword > 0:
                    result.match_source = "hybrid"
                elif semantic > 0:
                    result.match_source = "semantic"
                elif keyword > 0:
                    result.match_source = "keyword"
            # For non-chunk results, keep the original match_source from sub-search

        # Cross-encoder re-ranking on top candidates (optional, graceful fallback)
        if rerank and len(merged_scores) > 1:
            try:
                top_items = sorted(
                    merged_scores.items(),
                    key=lambda x: x[1]["result"].final_score,
                    reverse=True,
                )[:50]
                passages = [item[1]["result"].chunk_text for item in top_items]
                rerank_scores = await rerank_passages(query, passages)
                if rerank_scores:
                    for idx, score in rerank_scores:
                        key = top_items[idx][0]
                        # Blend RRF score with cross-encoder score
                        old_score = merged_scores[key]["result"].final_score
                        merged_scores[key]["result"].final_score = 0.7 * old_score + 0.3 * score
            except Exception as exc:
                logger.debug("Re-ranking skipped: %s", exc)

        # Filter out low-relevance results
        filtered = {k: v for k, v in merged_scores.items() if v["result"].final_score >= min_threshold}

        # Phase 3: Direct substring fallback when very few results are found.
        # This catches edge cases where tsvector tokenization rules prevent a
        # match (e.g. hyphenated words, numbers, or certain proper nouns).
        if len(filtered) < 3 and len(query.strip()) >= 2:
            try:
                substring_results = await self._substring_fallback_search(query=query, limit=limit, db=db, user=user)
                seen = {k for k in filtered}
                for sr in substring_results:
                    key = f"substring:{sr.document_id}"
                    if key not in seen:
                        filtered[key] = {
                            "result": sr,
                            "semantic_score": 0.0,
                            "keyword_score": 0.5,
                            "rrf_score": 0.05,
                        }
            except Exception as exc:
                logger.debug("Substring fallback search failed: %s", exc)

        # Sort by final score and apply pagination
        sorted_results = sorted(filtered.values(), key=lambda x: x["result"].final_score, reverse=True)

        paginated_results = sorted_results[offset : offset + limit]

        warning = (
            "Search timeout: results may be incomplete (partial keyword and/or semantic results returned)"
            if is_partial
            else None
        )

        return {
            "query": query,
            "results": [item["result"] for item in paginated_results],
            "total": len(sorted_results),
            "offset": offset,
            "limit": limit,
            "has_pii": has_pii,
            "pii_summary": pii_summary,
            "partial": is_partial,
            "warning": warning,
        }

    # ──────────────────────────────────────────────────────────────────────
    # ORM-style helper methods for tsvector full-text search
    # These companion methods expose the same full-text search logic via
    # SQLAlchemy ORM expressions instead of raw SQL strings.
    # ──────────────────────────────────────────────────────────────────────

    def _sanitize_tsquery(self, query: str) -> str:
        """Strip characters that have special meaning in tsquery syntax.

        Removes: & | ! ( ) < > :
        Returns a cleaned, whitespace-normalised string safe to pass to
        plainto_tsquery / phraseto_tsquery.
        """
        sanitized = re.sub(r"[&|!()<>:]+", " ", query).strip()
        return " ".join(sanitized.split())

    async def _keyword_search(
        self,
        query: str,
        db: AsyncSession,
        user: User,
        limit: int = 50,
        regconfig: str = "simple",
    ) -> list:
        """ORM-style tsvector keyword search.

        Applies RBAC bucket filtering and a visibility filter: 'public'
        documents are always accessible; confidential documents require
        elevated role.

        Note: for multi-tenant deployments add a filter for
        organization_id == user.organization_id to scope results.

        Args:
            query:     Raw search string (will be sanitized).
            db:        Active SQLAlchemy async session.
            user:      Authenticated user for RBAC filtering.
            limit:     Maximum rows to return.
            regconfig: PostgreSQL text-search config (e.g. 'english', 'simple').

        Returns:
            List of (DocumentChunk, Document, rank) tuples ordered by rank DESC.
        """
        sanitized_query = self._sanitize_tsquery(query)
        if not sanitized_query:
            return []

        tsquery = func.plainto_tsquery(regconfig, func.unaccent(sanitized_query))

        rank_expr = func.ts_rank_cd(
            DocumentChunk.search_vector,
            tsquery,
            32,  # normalization: divide rank by document length + unique words
        )

        # visibility filter: 'public' bucket for Users; all buckets for Admin/SuperUser
        # TODO: add organization_id == user.organization_id filter for multi-tenant
        buckets = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        stmt = (
            select(DocumentChunk, Document, rank_expr.label("rank"))
            .join(Document, DocumentChunk.document_id == Document.id)
            .where(Document.bucket.in_(buckets))
            .where(DocumentChunk.search_vector.op("@@")(tsquery))
            .order_by(desc(rank_expr))
            .limit(limit)
        )
        result = await db.execute(stmt)
        return result.all()

    async def _keyword_search_with_metadata(
        self,
        query: str,
        db: AsyncSession,
        user: User,
        limit: int = 50,
        regconfig: str = "simple",
    ) -> list:
        """Keyword search across both chunk_text and JSONB metadata fields.

        Uses func.greatest to combine the tsvector rank from the chunk body and
        the tsvector rank derived from title/source metadata, returning the
        highest of the two scores per row.

        Args:
            query:     Raw search string.
            db:        Active SQLAlchemy async session.
            user:      Authenticated user for RBAC filtering.
            limit:     Maximum rows to return.
            regconfig: PostgreSQL text-search config.

        Returns:
            List of (DocumentChunk, Document, combined_rank) tuples.
        """
        sanitized_query = self._sanitize_tsquery(query)
        if not sanitized_query:
            return []

        tsquery = func.plainto_tsquery(regconfig, func.unaccent(sanitized_query))

        text_rank = func.ts_rank_cd(
            DocumentChunk.search_vector,
            tsquery,
            32,  # normalization flag
        )
        meta_rank = func.ts_rank_cd(
            func.to_tsvector(
                regconfig,
                func.coalesce(DocumentChunk.document_metadata["title"].astext, "")
                + " "
                + func.coalesce(DocumentChunk.document_metadata["source"].astext, ""),
            ),
            tsquery,
        )
        combined_rank = func.greatest(text_rank, meta_rank)

        buckets = self._get_user_bucket_filter(user) if user else [DocumentBucket.PUBLIC.value]

        stmt = (
            select(DocumentChunk, Document, combined_rank.label("rank"))
            .join(Document, DocumentChunk.document_id == Document.id)
            .where(Document.bucket.in_(buckets))
            .where(DocumentChunk.search_vector.op("@@")(tsquery))
            .order_by(desc(combined_rank))
            .limit(limit)
        )
        result = await db.execute(stmt)
        return result.all()

    async def _get_highlighted_text(
        self,
        db: AsyncSession,
        chunk_text: str,
        query: str,
        language: str = "french",
    ) -> str:
        """Return an HTML snippet with query terms wrapped in <mark> tags.

        Uses PostgreSQL ts_headline with custom StartSel=<mark> / StopSel=</mark>
        to produce browser-renderable highlights.

        Args:
            db:         Active SQLAlchemy async session.
            chunk_text: Raw text to highlight.
            query:      Search query string.
            language:   PostgreSQL text-search configuration name.

        Returns:
            HTML string with matching terms highlighted; falls back to raw
            chunk_text if ts_headline fails.
        """
        try:
            result = await db.execute(
                text(
                    """
                    SELECT ts_headline(
                        :lang::regconfig,
                        :content,
                        plainto_tsquery(CAST(:lang AS regconfig), sowknow.unaccent(:query)),
                        'StartSel=<mark>, StopSel=</mark>, MaxWords=35, MinWords=15'
                    )
                    """
                ),
                {"lang": language, "content": chunk_text, "query": query},
            )
            return result.scalar() or chunk_text
        except Exception:
            return chunk_text

    # ──────────────────────────────────────────────────────────────────────
    # Multi-type global search (documents + bookmarks + notes + spaces)
    # ──────────────────────────────────────────────────────────────────────

    def _get_bucket_filter_for_role(self, user: User | None) -> list[str]:
        """Return allowed bucket values based on user role."""
        if not user:
            return ["public"]
        if user.role in (UserRole.ADMIN, UserRole.SUPERUSER):
            return ["public", "confidential"]
        return ["public"]

    async def _search_bookmarks(
        self,
        query: str,
        user: User,
        db: AsyncSession,
        limit: int = 20,
    ) -> list[dict]:
        """ILIKE search on bookmarks (title, description, url) + tag name match."""
        buckets = self._get_bucket_filter_for_role(user)
        pattern = f"%{query}%"

        sql = text("""
            SELECT DISTINCT b.id, b.title, b.description, b.url, b.bucket,
                   b.created_at
            FROM sowknow.bookmarks b
            WHERE b.user_id = :user_id
              AND b.bucket::text = ANY(:buckets)
              AND (
                  b.title ILIKE :pattern
                  OR b.description ILIKE :pattern
                  OR b.url ILIKE :pattern
                  OR EXISTS (
                      SELECT 1 FROM sowknow.tags t
                      WHERE t.target_type = 'bookmark'
                        AND t.target_id = b.id
                        AND t.tag_name ILIKE :pattern
                  )
              )
            ORDER BY b.created_at DESC
            LIMIT :limit
        """)

        rows = await db.execute(
            sql,
            {
                "user_id": str(user.id),
                "buckets": buckets,
                "pattern": pattern,
                "limit": limit,
            },
        )

        rows = rows.mappings().all()
        results = []
        for row in rows:
            # Fetch tags for this bookmark
            tag_rows = await db.execute(
                text("SELECT tag_name FROM sowknow.tags WHERE target_type = 'bookmark' AND target_id = :tid"),
                {"tid": str(row["id"])},
            )
            tags = [tr.tag_name for tr in tag_rows]

            results.append(
                {
                    "result_type": "bookmark",
                    "id": str(row["id"]),
                    "title": row["title"],
                    "description": (row["description"] or row["url"] or "")[:200],
                    "tags": tags,
                    "score": 0.8,
                    "bucket": row["bucket"],
                    "url": row["url"],
                }
            )
        return results

    async def _search_notes(
        self,
        query: str,
        user: User,
        db: AsyncSession,
        limit: int = 20,
    ) -> list[dict]:
        """ILIKE search on notes (title, content) + tag name match."""
        buckets = self._get_bucket_filter_for_role(user)
        pattern = f"%{query}%"

        sql = text("""
            SELECT DISTINCT n.id, n.title, n.content, n.bucket, n.created_at
            FROM sowknow.notes n
            WHERE n.user_id = :user_id
              AND n.bucket::text = ANY(:buckets)
              AND (
                  n.title ILIKE :pattern
                  OR n.content ILIKE :pattern
                  OR EXISTS (
                      SELECT 1 FROM sowknow.tags t
                      WHERE t.target_type = 'note'
                        AND t.target_id = n.id
                        AND t.tag_name ILIKE :pattern
                  )
              )
            ORDER BY n.created_at DESC
            LIMIT :limit
        """)

        rows = await db.execute(
            sql,
            {
                "user_id": str(user.id),
                "buckets": buckets,
                "pattern": pattern,
                "limit": limit,
            },
        )

        rows = rows.mappings().all()
        results = []
        for row in rows:
            tag_rows = await db.execute(
                text("SELECT tag_name FROM sowknow.tags WHERE target_type = 'note' AND target_id = :tid"),
                {"tid": str(row["id"])},
            )
            tags = [tr.tag_name for tr in tag_rows]

            results.append(
                {
                    "result_type": "note",
                    "id": str(row["id"]),
                    "title": row["title"],
                    "description": (row["content"] or "")[:200],
                    "tags": tags,
                    "score": 0.8,
                    "bucket": row["bucket"],
                }
            )
        return results

    async def _search_spaces(
        self,
        query: str,
        user: User,
        db: AsyncSession,
        limit: int = 20,
    ) -> list[dict]:
        """ILIKE search on spaces (name, description)."""
        buckets = self._get_bucket_filter_for_role(user)
        pattern = f"%{query}%"

        sql = text("""
            SELECT s.id, s.name, s.description, s.icon, s.bucket, s.created_at
            FROM sowknow.spaces s
            WHERE s.user_id = :user_id
              AND s.bucket::text = ANY(:buckets)
              AND (
                  s.name ILIKE :pattern
                  OR s.description ILIKE :pattern
              )
            ORDER BY s.created_at DESC
            LIMIT :limit
        """)

        rows = await db.execute(
            sql,
            {
                "user_id": str(user.id),
                "buckets": buckets,
                "pattern": pattern,
                "limit": limit,
            },
        )

        results = []
        for row in rows:
            results.append(
                {
                    "result_type": "space",
                    "id": str(row.id),
                    "title": row.name,
                    "description": (row.description or "")[:200],
                    "tags": [],
                    "score": 0.7,
                    "bucket": row.bucket,
                    "icon": row.icon,
                }
            )
        return results

    async def search_all_types(
        self,
        query: str,
        types: list[str] | None = None,
        user: User = None,
        db: AsyncSession = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """
        Multi-type search across documents, bookmarks, notes, and spaces.

        Args:
            query: Search query text
            types: List of types to search (default: all). Values: document, bookmark, note, space
            user: Current user for access control
            db: Database session
            page: Page number (1-based)
            page_size: Results per page

        Returns:
            Dictionary with results grouped by type, total counts, and pagination info
        """
        if not types:
            types = ["document", "bookmark", "note", "space", "memory"]

        all_results: list[dict] = []
        tasks = []

        # Document search uses existing hybrid search
        if "document" in types:
            tasks.append(("document", self._search_documents_simple(query, user, db, page_size)))

        if "bookmark" in types:
            tasks.append(("bookmark", self._search_bookmarks(query, user, db, page_size)))

        if "note" in types:
            tasks.append(("note", self._search_notes(query, user, db, page_size)))

        if "space" in types:
            tasks.append(("space", self._search_spaces(query, user, db, page_size)))

        if "memory" in types:
            tasks.append(("memory", self._search_memory(query, user, db, page_size)))

        # Run all searches sequentially (same AsyncSession is not safe for concurrent use)
        for type_name, coro in tasks:
            try:
                result = await coro
                all_results.extend(result)
            except Exception as exc:
                logger.warning("search_all_types: %s search failed: %s", type_name, exc)

        # Sort by score descending
        all_results.sort(key=lambda r: r.get("score", 0), reverse=True)

        # Paginate
        offset = (page - 1) * page_size
        paginated = all_results[offset : offset + page_size]

        return {
            "query": query,
            "results": paginated,
            "total": len(all_results),
            "page": page,
            "page_size": page_size,
            "types_searched": types,
        }

    async def _search_documents_simple(
        self,
        query: str,
        user: User,
        db: AsyncSession,
        limit: int = 20,
    ) -> list[dict]:
        """Convert hybrid search results to the unified dict format."""
        try:
            hybrid_result = await self.hybrid_search(
                query=query,
                limit=limit,
                offset=0,
                db=db,
                user=user,
                timeout=5.0,
            )
        except Exception as e:
            logger.warning("Document search failed in search_all_types: %s", e)
            return []

        results = []
        seen_docs: set[str] = set()
        for sr in hybrid_result.get("results", []):
            doc_id = str(sr.document_id)
            if doc_id in seen_docs:
                continue
            seen_docs.add(doc_id)
            results.append(
                {
                    "result_type": "document",
                    "id": doc_id,
                    "title": sr.document_name,
                    "description": (sr.chunk_text or "")[:200],
                    "tags": [],
                    "score": sr.final_score,
                    "bucket": sr.document_bucket,
                }
            )
        return results

    async def _search_memory(
        self,
        query: str,
        user: User,
        db: AsyncSession,
        limit: int = 20,
    ) -> list[dict]:
        """Search the owner's REVIEWED memory atoms + scenarios.

        Owner-scoped only (never leaks other users' memory). Uses the
        accent-folded search_vector with the multi-config @@ pattern (same as
        keyword search) OR a fallback ILIKE on statement/title. New additive
        read path — the document ACL hot path is untouched.
        """
        from app.models.memory import MemoryAtom, MemoryScenario, MemoryStatus

        if user is None or getattr(user, "id", None) is None:
            return []

        results: list[dict] = []
        # Accent-insensitive match (migration-036 convention): fold both sides
        # with sowknow.unaccent so "echanges" hits "échanges".
        atom_folded = func.sowknow.unaccent(MemoryAtom.statement).ilike(func.sowknow.unaccent(f"%{query}%"))

        atom_rows = (
            (
                await db.execute(
                    select(MemoryAtom)
                    .where(
                        MemoryAtom.owner_id == user.id,
                        MemoryAtom.status == MemoryStatus.REVIEWED.value,
                        atom_folded,
                    )
                    .order_by(MemoryAtom.confidence.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        for a in atom_rows:
            results.append(
                {
                    "result_type": "memory_atom",
                    "id": str(a.id),
                    "title": f"{a.kind.value}: {a.statement[:80]}",
                    "description": a.statement[:200],
                    "tags": ["memory"],
                    "score": 0.7 + (a.confidence or 0) / 1000.0,
                    "bucket": "private",
                }
            )

        scen_rows = (
            (
                await db.execute(
                    select(MemoryScenario)
                    .where(
                        MemoryScenario.owner_id == user.id,
                        MemoryScenario.status == MemoryStatus.REVIEWED.value,
                        func.sowknow.unaccent(MemoryScenario.title).ilike(func.sowknow.unaccent(f"%{query}%")),
                    )
                    .order_by(MemoryScenario.created_at.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        for s in scen_rows:
            results.append(
                {
                    "result_type": "memory_scenario",
                    "id": str(s.id),
                    "title": s.title[:120],
                    "description": s.summary[:200],
                    "tags": ["memory"],
                    "score": 0.6,
                    "bucket": "private",
                }
            )

        return results


# Global search service instance
search_service = HybridSearchService()
