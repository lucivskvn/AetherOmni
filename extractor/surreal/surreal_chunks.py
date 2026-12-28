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

"""Document chunk persistence and search for the SurrealDB backend.

Split out of ``surreal_documents.py``; infrastructure resolves through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.

Error contract: same satellite convention as ``surreal_documents`` — raises
on backend/contract failure, silently skips fenced writes (superseded task,
cancelled, or deleted document) which return normally.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any, cast

from extractor.document_record import ChunkRecord, ChunkSearchRecord
from extractor.surreal import surreal_offline_store
from extractor.surreal.surreal_embedding_identity import EMBEDDING_MODEL_FIELD, current_embedding_model
from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)

_DELETE_CHUNKS_FOR_DOCUMENT_SQL = "DELETE FROM chunks WHERE doc_uuid = $doc_uuid;"


# ── Chunk helpers ─────────────────────────────────────────────────────────────


# Deterministic record ids (doc_uuid:chunk_index) make chunk writes idempotent:
# an ambiguous transport failure retried by surreal_db._async_run UPSERTs the same records
# instead of duplicating them (same pattern as user_memories, AUD-370).
_CHUNK_UPSERT_MUTATION = (
    "FOR $c IN $payloads { "
    'LET $rec = type::record("chunks", $c.doc_uuid + ":" + <string>$c.chunk_index); '
    "UPSERT $rec MERGE $c; "
    "};"
)


def _write_worker_chunks(doc_uuid: str, payloads: list[dict] | None = None) -> bool:
    """Fence each chunk mutation against cancellation, deletion, and replacement tasks.

    Returns True when the document guard passed and the mutation ran, False when
    the write was fenced out (superseded task, cancelled, or deleted document).
    """
    from extractor import surreal_db

    params = {"doc_uuid": doc_uuid, "expected_task": surreal_db.document_task_name.get(), "payloads": payloads}
    exists = (
        "(SELECT id FROM documents WHERE doc_uuid = $doc_uuid "
        "AND cloud_task_name = $expected_task AND cancel_requested != true)"
    )
    if payloads is None:
        mutation = _DELETE_CHUNKS_FOR_DOCUMENT_SQL
    else:
        mutation = _CHUNK_UPSERT_MUTATION
    sql = f"BEGIN TRANSACTION; LET $guard = array::len({exists}) > 0; IF $guard {{ {mutation} }} RETURN $guard; COMMIT TRANSACTION;"  # nosec B608
    res = surreal_db.run(sql, params)
    # Statement-level SurrealQL errors arrive as {"status": "ERR"} entries, not
    # exceptions; without this check a failed mutation is indistinguishable
    # from a fenced write and chunks are silently dropped (same contract as
    # _write_unfenced_chunks).
    surreal_db.check_surreal_error(res)
    return _transaction_flag(res)


def _transaction_flag(res: Any) -> bool:
    """Extract a boolean LET/RETURN flag from a SurrealDB transaction result."""
    candidates = res if isinstance(res, list) else [res]
    for stmt in candidates:
        if isinstance(stmt, bool):
            return stmt
        if isinstance(stmt, dict):
            val = stmt.get("result", stmt.get("RETURN"))
            if isinstance(val, bool):
                return val
            if isinstance(val, list) and val and isinstance(val[0], bool):
                return val[0]
    return False


def _write_unfenced_chunks(doc_uuid: str, payloads: list[dict] | None = None) -> bool:
    """Non-worker chunk mutation fenced only on document existence.

    Used by regeneration/clone/admin paths that carry no task identity: writes
    are skipped when the document was deleted mid-operation so orphaned chunks
    are never left behind (AUD-354). Returns the transaction guard flag.
    """
    from extractor import surreal_db

    params = {"doc_uuid": doc_uuid, "payloads": payloads}
    exists = "(SELECT id FROM documents WHERE doc_uuid = $doc_uuid)"
    if payloads is None:
        mutation = _DELETE_CHUNKS_FOR_DOCUMENT_SQL
    else:
        mutation = _CHUNK_UPSERT_MUTATION
    sql = f"BEGIN TRANSACTION; LET $guard = array::len({exists}) > 0; IF $guard {{ {mutation} }} RETURN $guard; COMMIT TRANSACTION;"  # nosec B608
    res = surreal_db.run(sql, params)
    surreal_db.check_surreal_error(res)
    guard_ok = _transaction_flag(res)
    if not guard_ok:
        logger.warning(
            "[Chunks] Chunk mutation for %s was skipped: document does not exist (deleted mid-operation).",
            doc_uuid,
        )
    return guard_ok


def _write_chunks_guarded(doc_uuid: str, payloads: list[dict] | None = None) -> bool:
    """Dispatch a chunk mutation to the worker-fenced or existence-fenced writer."""
    from extractor import surreal_db

    if surreal_db.document_task_name.get():
        return _write_worker_chunks(doc_uuid, payloads)
    return _write_unfenced_chunks(doc_uuid, payloads)


def _insert_chunk_batches(doc_uuid: str, chunk_payloads: list[dict]) -> bool:
    """Insert chunk payloads in small per-batch transactions.

    Large serialized vector payloads exceed the HTTP request size limit in a
    single call, so each batch is its own transaction. Returns True when any
    write was fenced out.
    """
    batch_size = 15
    fenced_out = False
    for i in range(0, len(chunk_payloads), batch_size):
        batch = chunk_payloads[i : i + batch_size]
        fenced_out = not _write_chunks_guarded(doc_uuid, batch) or fenced_out
    return fenced_out


def _compensating_delete_chunks(doc_uuid: str) -> None:
    """Best-effort chunk cleanup after a mid-insert failure."""
    try:
        _write_chunks_guarded(doc_uuid)
    except Exception as cleanup_err:
        logger.exception(
            "[Chunks] Compensating delete failed for %s after batch insert failure: %s",
            doc_uuid,
            cleanup_err,
        )


def recreate_chunks(doc_uuid: str, chunk_payloads: list[ChunkRecord]) -> None:
    """
    Replace all chunks for a document.

    The delete commits first, then new chunks are inserted in small batches —
    each batch its own transaction — because large serialized vector payloads
    exceed the HTTP request size limit in a single call. On any batch failure
    the document's chunks are deleted again so a partial set is never left
    behind for RAG to serve as complete. The worker path fences each mutation
    on task identity and cancellation state instead.

    If a write is fenced out (task superseded, document cancelled, or deleted
    mid-write) the call still returns normally — callers cannot distinguish
    "chunks replaced" from "writes skipped" from the return value; check the
    document/chunk state afterwards when that distinction matters.
    """
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)
    payloads: list[dict[str, Any]] = [dict(c) for c in chunk_payloads]

    # Both legs stamp the same shape: a row missing doc_uuid renders offline
    # citations uuid-less and collapses reciprocal-rank fusion keys across
    # documents (every chunk falls back to "_<index>"), while a missing record
    # id is a crash waiting for the first consumer that reads it — the
    # offline/online projection divergence class (round-16 HARNES-H1).
    for chunk in payloads:
        chunk["doc_uuid"] = doc_uuid
        chunk.setdefault("id", f"chunks:{doc_uuid}_{chunk.get('chunk_index', 0)}")
        if chunk.get("embedding"):
            # Stamp the producing model unless the payload carries an explicit
            # one (e.g. a clone of a row written under an earlier selector).
            # Strict vector retrieval never serves vectors across model generations.
            chunk.setdefault(EMBEDDING_MODEL_FIELD, current_embedding_model())

    if is_offline():
        surreal_offline_store.offline_chunks[doc_uuid] = cast(list[ChunkRecord], payloads)
        # Execute mock run if patched in tests
        surreal_db.run("INSERT INTO chunks $payloads;", {"payloads": payloads})
        return

    # First, atomically delete all existing chunks for this document
    fenced_out = not _write_chunks_guarded(doc_uuid)

    if not payloads:
        return

    try:
        fenced_out = _insert_chunk_batches(doc_uuid, payloads) or fenced_out
    except Exception:
        # Batches commit independently (payload-size limit prevents a single
        # transaction), so a mid-loop failure would otherwise leave a partial
        # chunk set that RAG silently serves as complete. Compensate by
        # removing this document's chunks before propagating the failure.
        _compensating_delete_chunks(doc_uuid)
        raise

    if fenced_out:
        # Silent IF-guard skips previously made "success" indistinguishable
        # from "fenced out"; a COMPLETED doc could end up with zero chunks.
        logger.warning(
            "[Chunks] One or more chunk writes for %s were fenced out "
            "(task superseded, document cancelled, or deleted mid-write).",
            doc_uuid,
        )


def delete_chunks(doc_uuid: str) -> None:
    """Remove all vector chunks for a document.

    Fenced writes (superseded task, cancelled, or deleted document) are
    skipped silently — the call returns normally either way, mirroring the
    ``recreate_chunks`` caveat.
    """
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)

    if is_offline():
        surreal_offline_store.offline_chunks.pop(doc_uuid, None)
        surreal_db.run(_DELETE_CHUNKS_FOR_DOCUMENT_SQL, {"doc_uuid": doc_uuid})
        return

    # Route through the shared dispatcher so the delete gets the same fencing
    # contract as every other chunk mutation: task-identity fence on the
    # worker path, document-existence fence elsewhere.
    _write_chunks_guarded(doc_uuid)


def count_document_chunks(doc_uuid: str) -> int:
    """Returns the number of chunks stored in SurrealDB for the given doc_uuid."""
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)

    if is_offline():
        sql = "SELECT count() AS n FROM chunks WHERE doc_uuid = $doc_uuid GROUP ALL;"
        results = surreal_db.first_result(surreal_db.run(sql, {"doc_uuid": doc_uuid}))
        if results:
            return cast(int, results[0].get("n", 0))
        return len(surreal_offline_store.offline_chunks.get(doc_uuid, []))

    sql = "SELECT count() AS n FROM chunks WHERE doc_uuid = $doc_uuid GROUP ALL;"
    results = surreal_db.first_result(surreal_db.run(sql, {"doc_uuid": doc_uuid}))
    if results:
        return cast(int, results[0].get("n", 0))
    return 0


def _parse_chunk_counts(results, doc_uuids):
    counts = dict.fromkeys(doc_uuids, 0)
    for row in results:
        uuid = row.get("doc_uuid")
        if uuid:
            counts[uuid] = row.get("n", 0)
    return counts


def count_documents_chunks(doc_uuids: list[str]) -> dict[str, int]:
    """
    Returns a dictionary mapping doc_uuid to the number of chunks stored in SurrealDB
    for each doc_uuid in the provided list.
    """
    from extractor import surreal_db

    doc_uuids = [str(u) for u in doc_uuids]

    if is_offline():
        sql = "SELECT count() AS n, doc_uuid FROM chunks WHERE doc_uuid INSIDE $doc_uuids GROUP BY doc_uuid;"
        results = surreal_db.first_result(surreal_db.run(sql, {"doc_uuids": doc_uuids}))
        if results:
            return cast(dict[str, int], _parse_chunk_counts(results, doc_uuids))
        return {u: len(surreal_offline_store.offline_chunks.get(u, [])) for u in doc_uuids}

    if not doc_uuids:
        return {}
    sql = "SELECT count() AS n, doc_uuid FROM chunks WHERE doc_uuid INSIDE $doc_uuids GROUP BY doc_uuid;"
    results = surreal_db.first_result(surreal_db.run(sql, {"doc_uuids": doc_uuids}))
    if results:
        return cast(dict[str, int], _parse_chunk_counts(results, doc_uuids))
    return dict.fromkeys(doc_uuids, 0)


def get_document_chunks(doc_uuid: str, limit: int = 100, start: int = 0) -> list[ChunkRecord]:
    """Retrieve chunks for a document ordered by chunk_index."""
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)
    limit = min(max(1, int(limit)), 500)
    start = max(0, int(start))

    if is_offline():
        sql = "SELECT * FROM chunks WHERE doc_uuid = $doc_uuid ORDER BY chunk_index ASC LIMIT $limit START $start;"
        result = surreal_db.first_result(surreal_db.run(sql, {"doc_uuid": doc_uuid, "limit": limit, "start": start}))
        if isinstance(result, list) and result:
            return cast(list[ChunkRecord], result)
        chunks = surreal_offline_store.offline_chunks.get(doc_uuid, [])
        return cast(list[ChunkRecord], sorted(chunks, key=lambda x: int(x.get("chunk_index", 0))))[
            start : start + limit
        ]

    sql = "SELECT * FROM chunks WHERE doc_uuid = $doc_uuid ORDER BY chunk_index ASC LIMIT $limit START $start;"
    result = surreal_db.first_result(surreal_db.run(sql, {"doc_uuid": doc_uuid, "limit": limit, "start": start}))
    if isinstance(result, list):
        return cast(list[ChunkRecord], result)
    return []


def get_document_all_chunks(doc_uuid: str) -> list[ChunkRecord]:
    """Retrieve every chunk for a document in one query.

    Unlike surreal_db.get_document_chunks this applies no LIMIT, so callers needing a
    complete, generation-consistent snapshot (e.g. exports) get all rows from
    a single atomic read instead of paginated windows that can straddle a
    concurrent surreal_db.recreate_chunks delete+insert cycle.
    """
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)

    if is_offline():
        sql = "SELECT * FROM chunks WHERE doc_uuid = $doc_uuid ORDER BY chunk_index ASC;"
        result = surreal_db.first_result(surreal_db.run(sql, {"doc_uuid": doc_uuid}))
        if isinstance(result, list) and result:
            return cast(list[ChunkRecord], result)
        chunks = surreal_offline_store.offline_chunks.get(doc_uuid, [])
        return cast(list[ChunkRecord], sorted(chunks, key=lambda x: int(x.get("chunk_index", 0))))

    sql = "SELECT * FROM chunks WHERE doc_uuid = $doc_uuid ORDER BY chunk_index ASC;"
    result = surreal_db.first_result(surreal_db.run(sql, {"doc_uuid": doc_uuid}))
    if isinstance(result, list):
        return cast(list[ChunkRecord], result)
    return []


def clone_chunks(source_uuid: str, target_uuid: str) -> None:
    """Copy all chunks from source_uuid to target_uuid (deduplication flow)."""
    from extractor import surreal_db

    source_uuid = str(source_uuid).strip()
    target_uuid = str(target_uuid).strip()
    if ":" in source_uuid:
        source_uuid = source_uuid.split(":", 1)[1]
    if ":" in target_uuid:
        target_uuid = target_uuid.split(":", 1)[1]

    if is_offline():
        source_chunks = surreal_offline_store.offline_chunks.get(source_uuid, [])
        surreal_offline_store.offline_chunks[target_uuid] = [{**c, "doc_uuid": target_uuid} for c in source_chunks]
        return

    # Single atomic read: paginated windows can straddle a concurrent
    # re-embed's delete+insert cycle and mix two chunk generations into the
    # dedup target (AUD-356 follow-up).
    stored_chunks = surreal_db.get_document_all_chunks(source_uuid)
    if not stored_chunks:
        return

    new_payloads: list[ChunkRecord] = []
    for c in stored_chunks:
        payload: ChunkRecord = {
            "doc_uuid": target_uuid,
            "chunk_index": c.get("chunk_index", 0),
            "content": c.get("content", ""),
            "token_count": c.get("token_count", 0),
            "language": c.get("language", ""),
            "page_number": c.get("page_number", 1),
            "chapter_title": c.get("chapter_title", ""),
            "anchor_id": c.get("anchor_id", ""),
            "embedding": c.get("embedding"),
            # Cloned vectors keep their original producing model — copying the
            # bytes does not re-embed them under the current selector.
            # mypy: TypedDict construction requires a literal key; typed access
            # through the shared constant needs the cast because non-literal
            # .get() on a TypedDict widens to object.
            "embedding_model": cast(str, c.get(EMBEDDING_MODEL_FIELD, "")),
        }
        new_payloads.append(payload)

    surreal_db.recreate_chunks(target_uuid, new_payloads)


def search_chunks_hnsw(
    query_embedding: list[float], *, limit: int = 10, allowed_doc_uuids: list[str] | None
) -> list[ChunkSearchRecord]:
    """
    Approximate nearest-neighbour chunk search using the HNSW index.
    Restricts results to an allowlist of doc UUIDs (tenant isolation).
    Uses the KNN operator so idx_chunks_hnsw is actually consulted, and excludes
    chunks whose embedding failed to generate (stored as NONE).

    ``allowed_doc_uuids`` is deliberately required-without-default: None is the
    legitimate unrestricted staff scope, but every caller must write that
    choice explicitly — an omitted parameter must never silently mean
    cross-tenant unrestricted search.
    """
    from extractor import surreal_db

    params = {"query_embedding": query_embedding, "limit": limit}
    knn_k = min(max(int(limit), 1) * 3, 100)
    # knn_k is a bounded integer derived from limit; never user-controlled text.
    knn_predicate = f"embedding <|{knn_k},40|> $query_embedding"
    select_fields = (
        "id, doc_uuid, content, language, chunk_index, page_number, chapter_title, anchor_id, "
        "vector::distance::knn() AS score "
    )
    # Model-strict like the anchor leg and the exact-text reuse path: cross-
    # space cosine similarity is mathematically meaningless, so a mixed-model
    # index would serve garbage scores that BM25 fusion then masks. Strictness
    # makes model rotations honest — unmigrated rows are vector-invisible
    # rather than silently corrupting ranking.
    where_parts = ["embedding != NONE", "embedding_model = $emb_model"]
    params["emb_model"] = current_embedding_model()
    if allowed_doc_uuids is not None:
        params["allowed_doc_uuids"] = allowed_doc_uuids
        where_parts.append("doc_uuid INSIDE $allowed_doc_uuids")
    where_parts.append(knn_predicate)
    sql = " ".join(
        [
            f"SELECT {select_fields}",
            "FROM chunks",
            "WHERE " + " AND ".join(where_parts),
            "ORDER BY score ASC",
            "LIMIT $limit;",
        ]
    )
    return cast(list[ChunkSearchRecord], surreal_db.first_result(surreal_db.run(sql, params)))


def _bm25_query_terms(query_text: str, max_terms: int = 8) -> list[str]:
    """Split a query into matchable terms for sparse retrieval (AUD-323).

    Whole-phrase CONTAINS gives near-zero recall for multi-word queries; match
    per-term instead and rank by term coverage.
    """

    terms: list[str] = []
    seen: set[str] = set()
    for tok in re.split(r"\s+", query_text.strip()):
        term = tok.strip(".,;:!?()[]{}\"'`“”‘’«»-–—")  # noqa: RUF001 -- intentionally strips smart quotes/dashes
        key = term.lower()
        if len(term) >= 2 and key not in seen:
            seen.add(key)
            terms.append(term)
        if len(terms) >= max_terms:
            break
    return terms


def _rank_bm25_rows(rows: Sequence[Mapping[str, Any]], terms: list[str], limit: int) -> list[ChunkSearchRecord]:
    """Order candidate rows by number of distinct query terms present."""
    if not terms:
        return cast(list[ChunkSearchRecord], list(rows[:limit]))
    lowered = [t.lower() for t in terms]

    def coverage(row: Mapping[str, Any]) -> int:
        content = str(row.get("content") or "").lower()
        return sum(1 for t in lowered if t in content)

    return cast(list[ChunkSearchRecord], sorted(rows, key=coverage, reverse=True)[:limit])


def _bm25_offline_chunks(
    query_text: str, terms: list[str], limit: int, allowed_doc_uuids: list[str] | None
) -> list[ChunkSearchRecord]:

    chunks = []
    if allowed_doc_uuids is not None:
        for uuid_str in allowed_doc_uuids:
            chunks.extend(surreal_offline_store.offline_chunks.get(uuid_str, []))
    else:
        for c_list in surreal_offline_store.offline_chunks.values():
            chunks.extend(c_list)
    lowered = [t.lower() for t in terms]
    if terms:
        candidates = [c for c in chunks if any(t in str(c.get("content") or "").lower() for t in lowered)]
    else:
        candidates = [c for c in chunks if query_text.lower() in str(c.get("content") or "").lower()]
    return _rank_bm25_rows(candidates, terms, limit)


def _bm25_surreal_params(
    query_text: str, terms: list[str], limit: int, allowed_doc_uuids: list[str] | None
) -> tuple[str, dict]:
    params: dict[str, Any] = {"query_text": query_text, "limit": limit}
    select_cols = (
        "SELECT id, doc_uuid, content, language, chunk_index, page_number, chapter_title, anchor_id FROM chunks "
    )
    if terms:
        # Match any term, then rank by coverage — whole-phrase CONTAINS misses
        # nearly every multi-word query (AUD-323).
        # CONTAINS on strings is case-sensitive in SurrealDB while the ranker
        # lowercases both sides — an unlowered prefilter drops mixed-case
        # matches at the database layer before ranking ever sees them (silent
        # recall loss, masked when the dense leg compensates via RRF).
        clauses = " OR ".join(f"string::lowercase(content) CONTAINS $t{i}" for i in range(len(terms)))
        where = f"WHERE ({clauses})"
        params.update({f"t{i}": t.lower() for i, t in enumerate(terms)})
        # Over-fetch candidates for ranking; cap to keep the query bounded.
        params["limit"] = max(limit * 5, 50)
    else:
        where = "WHERE content CONTAINS $query_text"
    scope = ""
    if allowed_doc_uuids is not None:
        scope = " AND doc_uuid INSIDE $allowed_doc_uuids"
        params["allowed_doc_uuids"] = allowed_doc_uuids
    return f"{select_cols}{where}{scope} LIMIT $limit;", params  # nosec B608 -- clauses/cols are static; values are bound params


def search_chunks_bm25(
    query_text: str, *, limit: int = 10, allowed_doc_uuids: list[str] | None
) -> list[ChunkSearchRecord]:
    """Execute keyword search over SurrealDB document chunks for sparse retrieval.

    ``allowed_doc_uuids`` is deliberately required-without-default — see
    ``search_chunks_hnsw`` for the tenant-isolation rationale.
    """
    from extractor import surreal_db

    terms = _bm25_query_terms(query_text)

    if is_offline():
        return _bm25_offline_chunks(query_text, terms, limit, allowed_doc_uuids)

    sql, params = _bm25_surreal_params(query_text, terms, limit, allowed_doc_uuids)
    rows = surreal_db.first_result(surreal_db.run(sql, params))
    return _rank_bm25_rows(rows if isinstance(rows, list) else [], terms, limit)


# ── Chunk-embedding reuse lookups ─────────────────────────────────────────────


def _valid_embedding_dim(embedding: Any) -> bool:
    """Accept only vectors matching the production embedding dimension.

    Cached vectors bypass the generate_query_embedding dimension guard, so a
    wrong-dim row written before that guard (or by any future path) would be
    re-injected into new chunk sets forever. Reject anything that is not a
    non-empty list of the expected length.
    """
    return isinstance(embedding, list) and len(embedding) == 768


# Round-15 TENANT-T1: reuse is scoped to the embedding pass's own tenant plus
# the deliberately shared public corpus. The pre-fix global content match was
# a cross-tenant content-presence oracle (a zero-cost embedding pass on
# attacker-written probe text proves the exact chunk exists in some victim's
# private corpus — cost metrics are tenant-visible), a partial embedding-copy
# channel, and a spend offload onto the victim's already-paid vectors.
# `private deduplication is tenant-only` is the contract; this is where the
# content layer now honors it. Scope resolution evaluates once per lookup —
# per-row correlated subqueries would multiply the documents scan by every
# candidate chunk row.
_FIND_CHUNK_EMBEDDING_SCOPED_SQL = """
LET $scope_docs = (SELECT VALUE doc_uuid FROM documents WHERE uploaded_by_id = $scope_owner OR is_public = true);
SELECT embedding FROM chunks WHERE content = $text AND embedding != NONE AND embedding_model = $model AND doc_uuid INSIDE $scope_docs LIMIT 1;
"""

_FIND_CHUNK_EMBEDDINGS_BATCH_SCOPED_SQL = """
LET $scope_docs = (SELECT VALUE doc_uuid FROM documents WHERE uploaded_by_id = $scope_owner OR is_public = true);
SELECT content, embedding FROM chunks WHERE content IN $texts AND embedding != NONE AND embedding_model = $model AND doc_uuid INSIDE $scope_docs;
"""


def _reuse_scope_params(scope_owner_id: str) -> dict:
    return {"scope_owner": scope_owner_id}


def find_chunk_embedding(text: str, *, scope_owner_id: str | None = None) -> list[float] | None:
    """Finds an existing embedding for the exact text block, tenant-scoped.

    Reuse draws only from documents owned by the same tenant or the explicit
    public corpus — never the whole table. ``scope_owner_id=None`` disables
    reuse entirely: an unscoped caller is a bug in the making, and recompute
    is the conservative direction. Offline mode skips reuse by design —
    deterministic dev embeddings cost nothing, so the optimization is
    valueless there and the scope SQL stays production-only surface.
    """
    from extractor import surreal_db

    if is_offline() or scope_owner_id is None:
        return None

    # embedding != NONE: a chunk row without an embedding must not shadow a
    # reusable one for identical content (AUD-372). The model predicate is
    # strict: vectors from another model generation — even at equal dimension —
    # inhabit an incompatible space and must never be reused (rows predating
    # the field carry "" and simply never match).
    sql = _FIND_CHUNK_EMBEDDING_SCOPED_SQL
    model = current_embedding_model()
    if not model:
        # An empty selector is misconfiguration, not a cache key: rows stamped
        # "" are unknown-provenance vectors and must never satisfy reuse —
        # otherwise a settings outage would silently entrench them.
        return None
    params = {"text": text, "model": model, **_reuse_scope_params(scope_owner_id)}
    # Multi-statement shape (LET + SELECT): the LET yields a null statement
    # payload, so extraction must take the final non-null result — first_result
    # would read the LET's null and reuse would silently never hit.
    results = surreal_db.last_non_null_result(surreal_db.run(sql, params)) or []
    if results and isinstance(results[0], dict) and "embedding" in results[0]:
        emb = results[0]["embedding"]
        return emb if _valid_embedding_dim(emb) else None
    return None


def find_chunk_embeddings_batch(texts: list[str], *, scope_owner_id: str | None = None) -> dict[str, list[float]]:
    """
    Finds existing embeddings for a batch of text blocks in a single SurrealDB query.
    Returns a mapping of {content: embedding}.

    Tenant-scoped exactly like the single lookup (round-15 TENANT-T1): the
    batch is the hot path, so an unscoped batch would be the whole oracle by
    itself. ``scope_owner_id=None`` disables reuse; offline skips it.
    """
    from extractor import surreal_db

    if is_offline() or scope_owner_id is None:
        return {}
    if not texts:
        return {}
    unique_texts = [t for t in set(texts) if t][:500]
    if not unique_texts:
        return {}
    model = current_embedding_model()
    if not model:
        # Empty-selector parity with the single lookup: unknown-provenance
        # rows must never satisfy reuse.
        return {}
    sql = _FIND_CHUNK_EMBEDDINGS_BATCH_SCOPED_SQL
    params = {"texts": unique_texts, "model": model, **_reuse_scope_params(scope_owner_id)}
    # Same multi-statement extraction contract as the single lookup.
    results = surreal_db.last_non_null_result(surreal_db.run(sql, params)) or []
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
