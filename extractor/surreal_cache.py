"""
KORDA SurrealDB Semantic RAG Cache Adapter

Semantic RAG cache entries, chunk-embedding reuse lookups, and the
shared expired-row purge plumbing plus the cross-domain ``purge_all``
orchestrator. KV cache lives in ``surreal_kv`` and atomic rate limiting
in ``surreal_rate_limit``. Infrastructure resolves through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from django.conf import settings

logger = logging.getLogger(__name__)

# ── RAG cache helpers ─────────────────────────────────────────────────────────


def upsert_rag_cache(
    user_id: str,
    query_text: str,
    query_embedding: list[float],
    answer_text: str,
    sources: list[str],
    *,
    ttl_seconds: int = 604800,
) -> None:
    """Insert a new semantic cache entry with a default 7-day TTL.

    Parameter order: user_id, query_text, query_embedding, answer_text,
    sources identify the cache row; ttl_seconds is keyword-only."""
    from datetime import timedelta

    from extractor import surreal_db

    expires_at_val: datetime = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
    sql = (
        "INSERT INTO rag_cache {"
        "  user_id: $user_id,"
        "  query_text: $query_text,"
        "  query_embedding: $query_embedding,"
        "  answer_text: $answer_text,"
        "  sources: $sources,"
        "  expires_at: $expires_at"
        "};"
    )
    surreal_db._run(
        sql,
        {
            "user_id": user_id,
            "query_text": query_text,
            "query_embedding": query_embedding,
            "answer_text": answer_text,
            "sources": sources,
            "expires_at": expires_at_val,
        },
    )


def search_rag_cache_hnsw(
    user_id: str, query_embedding: list[float], *, threshold: float = 0.15, limit: int = 1
) -> list[dict]:
    """Search for a semantically similar cached answer for this user."""
    from extractor import surreal_db

    knn_k = min(max(int(limit), 1) * 4, 50)
    # knn_k is a bounded integer derived from limit; never user-controlled text.
    knn_predicate = f"query_embedding <|{knn_k},40|> $query_embedding"
    sql = " ".join(
        [
            "SELECT id, answer_text, sources, query_text,",
            "vector::distance::knn() AS score",
            "FROM rag_cache",
            "WHERE user_id = $user_id AND expires_at > time::now()",
            "AND " + knn_predicate,
            "ORDER BY score ASC",
            "LIMIT $limit;",
        ]
    )
    results = surreal_db._first_result(
        surreal_db._run(
            sql,
            {
                "user_id": user_id,
                "query_embedding": query_embedding,
                "limit": limit,
            },
        )
    )
    return [r for r in results if r.get("score", 1.0) <= threshold]


def purge_expired_rag_cache() -> int:
    """Delete all expired RAG cache entries. Returns count of deleted rows.

    Rows with NULL/NONE expires_at are deleted too: upsert_rag_cache always
    writes expires_at, so a NULL row is a legacy/manual orphan that would
    otherwise never match `expires_at < time::now()` and grow the table
    forever.
    """
    return _purge_expired_table("rag_cache", reap_null_expires_at=True)


def purge_all_rag_cache() -> None:
    """Delete all entries from rag_cache table."""
    from extractor import surreal_db

    surreal_db._run("DELETE FROM rag_cache;")


def _purge_expired_table(table: str, *, reap_null_expires_at: bool = False) -> int:
    """Delete expired rows from a table.

    NULL expires_at normally means "permanent" (kv_cache_set writes it for
    non-expiring entries), so those rows are retained — except when
    reap_null_expires_at is set, which purge_expired_rag_cache uses because
    upsert_rag_cache always writes expires_at and a NULL rag_cache row is an
    orphan rather than a permanent entry.

    Count and delete run in one transaction so the reported count matches the
    deleted set's snapshot (AUD-375).
    """
    from extractor import surreal_db

    predicate = "expires_at < time::now()"
    if reap_null_expires_at:
        predicate += " OR expires_at IS NONE"
    sql = (
        "BEGIN TRANSACTION;"  # noqa: S608 -- table is a static literal
        f"LET $c = (SELECT count() AS n FROM {table} WHERE {predicate} GROUP ALL);"  # nosec B608
        f"DELETE FROM {table} WHERE {predicate};"  # nosec B608
        "RETURN $c;"
        "COMMIT TRANSACTION;"
    )
    res = surreal_db._run(sql)
    surreal_db._check_surreal_error(res)
    found = _find_purge_count(res)
    return found if found is not None else 0


def _find_purge_count(node: Any) -> int | None:
    """Recursively locate the {n: count} row inside a transaction result."""
    if isinstance(node, dict):
        if "n" in node:
            return int(node.get("n") or 0)
        for val in node.values():
            found = _find_purge_count(val)
            if found is not None:
                return found
    elif isinstance(node, list):
        for val in node:
            found = _find_purge_count(val)
            if found is not None:
                return found
    return None


def delete_rag_cache_for_document(doc_uuid: str) -> None:
    """Delete semantic-cache rows whose sources include the given document.

    Used when document content changes (edit/reprocess) so stale grounded
    answers are not served for up to the 7-day TTL.
    """
    from extractor import surreal_db

    if getattr(settings, "SURREALDB_OFFLINE", False):
        return
    surreal_db._run("DELETE FROM rag_cache WHERE $doc_uuid INSIDE sources;", {"doc_uuid": str(doc_uuid)})


def purge_all() -> None:
    """Delete all user-derived knowledge records, retaining financial and audit data.

    Covers the full derived corpus — documents, chunks, rag_cache, sources,
    anchors, crystals, exam items/attempts (including their tests and
    attempted_on graph edges), entity graph, context cache, and user
    memories — while preserving monthly_spend_ledger,
    document_spend_reconciliations, audit_logs, system_settings, and kv_cache
    (which carries spend/settings state required for budget accounting).
    """
    from extractor import surreal_db

    if getattr(settings, "SURREALDB_OFFLINE", False):
        from extractor.models import SourceDocument

        SourceDocument.objects.all().delete()
        surreal_db._test_chunks.clear()
        surreal_db._test_korda_sources.clear()
        surreal_db._test_korda_anchors.clear()
        surreal_db._test_korda_crystals.clear()
        surreal_db._test_korda_exam_items.clear()
        surreal_db._test_korda_attempts.clear()
        return

    documents = surreal_db.list_documents()
    if not all(surreal_db._flush_document_cost(document) for document in documents):
        raise RuntimeError("Document costs could not be recorded; purge aborted.")
    surreal_db._run(
        "DELETE FROM documents; DELETE FROM chunks; DELETE FROM rag_cache; DELETE FROM user_memories; "
        "DELETE FROM source; DELETE FROM anchor; DELETE FROM anchored_in; "
        "DELETE FROM crystal; DELETE FROM grounded_in; "
        "DELETE FROM exam_item; DELETE FROM attempt; DELETE FROM tests; DELETE FROM attempted_on; "
        "DELETE FROM entities; DELETE FROM chunk_references; DELETE FROM entity_relations; "
        "DELETE FROM context_cache;"
    )


# ── Chunk-embedding reuse lookups ─────────────────────────────────────────────


def _valid_embedding_dim(embedding: Any) -> bool:
    """Accept only vectors matching the production embedding dimension.

    Cached vectors bypass the generate_query_embedding dimension guard, so a
    wrong-dim row written before that guard (or by any future path) would be
    re-injected into new chunk sets forever. Reject anything that is not a
    non-empty list of the expected length.
    """
    return isinstance(embedding, list) and len(embedding) == 768


def find_chunk_embedding(text: str) -> list[float] | None:
    """Finds an existing embedding for the exact text block from any previously ingested document."""
    from extractor import surreal_db

    # embedding != NONE: a chunk row without an embedding must not shadow a
    # reusable one for identical content (AUD-372).
    sql = "SELECT embedding FROM chunks WHERE content = $text AND embedding != NONE LIMIT 1;"
    results = surreal_db._first_result(surreal_db._run(sql, {"text": text}))
    if results and isinstance(results[0], dict) and "embedding" in results[0]:
        emb = results[0]["embedding"]
        return emb if _valid_embedding_dim(emb) else None
    return None


def find_chunk_embeddings_batch(texts: list[str]) -> dict[str, list[float]]:
    """
    Finds existing embeddings for a batch of text blocks in a single SurrealDB query.
    Returns a mapping of {content: embedding}.
    """
    from extractor import surreal_db

    if not texts:
        return {}
    unique_texts = [t for t in set(texts) if t][:500]
    if not unique_texts:
        return {}
    sql = "SELECT content, embedding FROM chunks WHERE content IN $texts AND embedding != NONE;"
    results = surreal_db._first_result(surreal_db._run(sql, {"texts": unique_texts}))
    mapping: dict[str, list[float]] = {}
    if results and isinstance(results, list):
        for row in results:
            if (
                isinstance(row, dict)
                and "content" in row
                and "embedding" in row
                and _valid_embedding_dim(row["embedding"])
            ):
                mapping[row["content"]] = row["embedding"]
    return mapping
