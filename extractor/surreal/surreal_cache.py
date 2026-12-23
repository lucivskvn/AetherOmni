# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.

"""
KORDA SurrealDB Semantic RAG Cache Adapter

Semantic RAG cache entries and the shared expired-row purge plumbing.
KV cache lives in ``surreal_kv``, atomic rate limiting in
``surreal_rate_limit``, chunk-embedding reuse lookups in
``surreal_chunks``, and the cross-domain ``purge_all`` orchestrator in
``surreal_purge``. Infrastructure resolves through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, cast

from extractor.document_record import RagCacheRecord
from extractor.surreal.surreal_embedding_identity import EMBEDDING_MODEL_FIELD, current_embedding_model
from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)

# ── RAG cache helpers ─────────────────────────────────────────────────────────


def upsert_rag_cache(
    *,
    user_id: str,
    query_text: str,
    query_embedding: list[float],
    answer_text: str,
    sources: list[str],
    ttl_seconds: int = 604800,
) -> None:
    """Insert a new semantic cache entry with a default 7-day TTL.

    All parameters are keyword-only: query_text/answer_text are adjacent
    same-type strings that positional callers could silently swap."""

    from extractor import surreal_db

    # Server-clock expiry: client-clock timestamps mis-expire under host skew.
    # Deterministic record id: a transport-retried ambiguous commit replays as
    # a converging UPSERT instead of inserting a duplicate row (audit round 8).
    # Scope-safety is inherited from user_id itself — the caller partitions it
    # by corpus fingerprint/scope, so identical keys can only arise within one
    # legitimate cache partition, where overwrite-with-fresh-answer is correct.
    model = current_embedding_model()
    record_key = "k" + hashlib.sha256(f"{user_id}\x00{query_text}\x00{model}".encode()).hexdigest()
    sql = (
        "UPSERT type::record('rag_cache', $record_key) MERGE {"
        "  user_id: $user_id,"
        "  query_text: $query_text,"
        "  query_embedding: $query_embedding,"
        "  embedding_model: $embedding_model,"
        "  answer_text: $answer_text,"
        "  sources: $sources,"
        "  expires_at: time::now() + type::duration(string::concat(<string> $window_sec, 's'))"
        "};"
    )
    res = surreal_db.run(
        sql,
        {
            "record_key": record_key,
            "user_id": user_id,
            "query_text": query_text,
            "query_embedding": query_embedding,
            EMBEDDING_MODEL_FIELD: model,
            "answer_text": answer_text,
            "sources": sources,
            "window_sec": max(1, int(ttl_seconds)),
        },
    )
    surreal_db.check_surreal_error(res)


def search_rag_cache_hnsw(
    user_id: str, query_embedding: list[float], *, threshold: float = 0.15, limit: int = 1
) -> list[RagCacheRecord]:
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
            # Model-strict like the anchor/chunk legs: a cross-space semantic
            # hit would serve a wrong cached answer — worse than a miss.
            "AND embedding_model = $emb_model",
            "AND " + knn_predicate,
            "ORDER BY score ASC",
            "LIMIT $limit;",
        ]
    )
    results = surreal_db.first_result(
        surreal_db.run(
            sql,
            {
                "user_id": user_id,
                "query_embedding": query_embedding,
                "emb_model": current_embedding_model(),
                "limit": limit,
            },
        )
    )
    return [cast(RagCacheRecord, r) for r in results if r.get("score", 1.0) <= threshold]


def purge_expired_rag_cache() -> int:
    """Delete all expired RAG cache entries. Returns count of deleted rows.

    Rows with NULL/NONE expires_at are deleted too: upsert_rag_cache always
    writes expires_at, so a NULL row is a legacy/manual orphan that would
    otherwise never match `expires_at < time::now()` and grow the table
    forever.
    """
    return purge_expired_table("rag_cache", reap_null_expires_at=True)


def purge_all_rag_cache() -> None:
    """Delete all entries from rag_cache table."""
    from extractor import surreal_db

    res = surreal_db.run("DELETE FROM rag_cache;")
    surreal_db.check_surreal_error(res)


def purge_expired_table(table: str, *, reap_null_expires_at: bool = False) -> int:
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

    # SurrealDB ordering sorts NONE below every datetime, so a bare
    # `expires_at < time::now()` matches NONE rows too — the guard is what
    # actually retains permanent entries, and the reap variant must opt in
    # explicitly or it is a no-op.
    predicate = "(expires_at IS NOT NONE AND expires_at < time::now())"
    if reap_null_expires_at:
        predicate = "(expires_at IS NONE OR expires_at < time::now())"
    sql = (
        "BEGIN TRANSACTION;"  # noqa: S608 -- table is a static literal
        f"LET $c = (SELECT count() AS n FROM {table} WHERE {predicate} GROUP ALL);"  # nosec B608
        f"DELETE FROM {table} WHERE {predicate};"  # nosec B608
        "RETURN $c;"
        "COMMIT TRANSACTION;"
    )
    # The count+delete pair is one transaction; concurrent writers (live-contract
    # test batches share one engine; overlapping hourly purges in production) can
    # lose the write-conflict race through no fault of their own. A single bounded
    # retry converts that transient into a correct outcome without masking real errors.
    for _attempt in range(2):
        res = surreal_db.run(sql)
        try:
            surreal_db.check_surreal_error(res)
        except RuntimeError as exc:
            if surreal_db.is_transient_write_conflict(exc) and _attempt == 0:
                continue
            raise
        found = _find_purge_count(res)
        return found if found is not None else 0
    return 0  # pragma: no cover -- the loop either returns or raises; this satisfies type checkers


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

    if is_offline():
        return
    res = surreal_db.run("DELETE FROM rag_cache WHERE $doc_uuid INSIDE sources;", {"doc_uuid": str(doc_uuid)})
    # Statement-level ERR entries must surface: callers rely on this delete to
    # keep stale grounded answers from being served after content changes.
    surreal_db.check_surreal_error(res)


def invalidate_document_rag_caches(doc_uuid: str) -> None:
    """Purge every cached RAG answer derived from a document's prior content.

    Deletes the document-scoped ``rag_cache`` rows, then invalidates the
    global KV search prefix. The KV purge is deliberately global for every
    document class: exact-match keys are namespaced per actor, and private
    documents are still visible to unrestricted staff scopes, so an
    actor-scoped purge strands other actors' entries citing the edited or
    deleted document for up to the 24h TTL — and any mutator other than the
    owner purges the wrong namespace entirely. Over-invalidation is cheap:
    exact-match misses fall through to the semantic tier, which is purged
    per document above, so unaffected documents' cached answers still serve
    without regeneration. The bulk-delete paths already purge the same
    global prefix; this keeps every mutation path consistent.

    Each leg is failure-isolated: a purge error is logged, never raised into
    the caller. ``delete_rag_cache_for_document`` self-guards offline mode;
    callers that must skip entirely check ``is_offline`` themselves.
    """
    from extractor import surreal_db

    try:
        surreal_db.delete_rag_cache_for_document(str(doc_uuid))
    except Exception as exc:
        logger.warning("[RAGCache] Document cache purge failed for %s: %s", doc_uuid, exc)
    try:
        surreal_db.kv_cache_delete_pattern(surreal_db.RAG_SEARCH_CACHE_PREFIX)
    except Exception as exc:
        logger.warning("[RAGCache] KV cache purge failed for document %s: %s", doc_uuid, exc)
