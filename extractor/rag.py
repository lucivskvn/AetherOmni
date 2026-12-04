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
Retrieval-Augmented Generation (RAG) & Semantic Search Engine — KORDA

Provides:
  - Semantic document chunking tailored for multilingual text (Latin, Arabic)
  - HNSW 768 cosine vector similarity search via SurrealDB
  - Dynamic reranking and context-aware citation synthesis
  - Semantic query caching and token-budget aware context assembly
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Iterator
from typing import Any

from extractor import rag_chunks, rag_embeddings, rag_memory
from extractor.llm_gateway import (
    generate_llm_content_unified,
    generate_llm_stream_unified,
    record_unified_response_spend,
)
from extractor.request_utils import is_staff_or_admin
from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)


def _hydrate_source_from_uuid(uuid_str: str) -> dict[str, Any]:
    """Convert a bare UUID string (from rag_cache) to the source-object schema.

    The rag_cache table stores sources as UUID strings. The JS frontend expects
    dicts with at least uuid/title/language/chunk_index to render source cards.
    We do a best-effort metadata lookup; if it fails we return a minimal stub.
    """
    meta = _get_doc_metadata(uuid_str)
    return {
        "id": meta["id"],
        "uuid": uuid_str,
        "title": meta.get("title", "Unknown"),
        "author": meta.get("author", "Unknown"),
        "language": meta.get("language", "Unknown"),
        "publisher": meta.get("publisher", "Unknown"),
        "publication_year": meta.get("publication_year", ""),
        "license_type": meta.get("license_type", "Unknown"),
        "doi": meta.get("doi", ""),
        # Cached answers only retain source UUIDs, so real citation
        # coordinates are unavailable — emit empty values rather than
        # fabricated page/chunk/anchor data the UI would render as fact.
        "chunk_index": None,
        "page_number": None,
        "chapter_title": "",
        "anchor_id": "",
        "deep_link": f"/document/{uuid_str}/" if uuid_str else "",
    }


def _rag_scope_key(allowed_uuids: list[str] | None) -> str:
    """Digest of the resolved document scope so cached answers cannot leak across scopes."""
    if allowed_uuids is None:
        return "all"
    digest = hashlib.sha256(",".join(sorted(str(u) for u in allowed_uuids)).encode("utf-8")).hexdigest()
    return digest[:16]


def _lookup_semantic_cache(
    user_part: str,
    cache_key: str,
    query_embedding: list[float],
    user: Any,
    document_ids: list[str] | list[int] | None,
    actor_id: str | None = None,
    allowed_uuids: list[str] | None = None,
) -> dict[str, Any] | None:
    from extractor import surreal_db

    if allowed_uuids is None:
        allowed_uuids = _get_allowed_doc_uuids(user, document_ids, actor_id=actor_id)
    try:
        sem_hits = surreal_db.search_rag_cache_hnsw(user_part, query_embedding, threshold=0.15)
        if sem_hits:
            hit = sem_hits[0]
            # Verify all cited source UUIDs are accessible to this user
            hit_sources = hit.get("sources", [])
            if allowed_uuids is None or all(s in allowed_uuids for s in hit_sources):
                logger.info("[Semantic Cache Hit] Distance <= 0.15 ($0.00 LLM cost)")
                # The rag_cache table stores sources as bare UUID strings. Hydrate
                # them into the full source-object schema that the JS frontend
                # (main.js) expects (uuid, title, language, chunk_index, etc.).
                hydrated = [_hydrate_source_from_uuid(s) for s in hit_sources]
                result = {"answer": hit["answer_text"], "sources": hydrated}
                try:
                    surreal_db.kv_cache_set(cache_key, result, ttl_seconds=86400)
                except Exception as exc:
                    logger.debug("[Semantic Cache] Failed to KV-cache hit: %s", exc)
                return result
    except Exception as exc:
        logger.warning("[Semantic Cache] Lookup failed: %s", exc)
    return None


def _save_caches(
    user_part: str,
    cache_key: str,
    query_cleaned: str,
    query_embedding: list[float],
    result: dict[str, Any],
) -> None:
    from extractor import surreal_db

    try:
        source_uuids = [s["uuid"] for s in result["sources"]]
        surreal_db.upsert_rag_cache(
            user_id=user_part,
            query_text=query_cleaned,
            query_embedding=query_embedding,
            answer_text=result["answer"],
            sources=source_uuids,
        )
    except Exception as exc:
        logger.warning("[Semantic Cache] Failed to save cache entry: %s", exc)

    try:
        surreal_db.kv_cache_set(cache_key, result, ttl_seconds=86400)
    except Exception as exc:
        logger.debug("[Semantic Cache] Failed to KV-cache result: %s", exc)


def _lookup_kv_cache(cache_key, user, document_ids, actor_id: str | None = None, allowed_uuids=None):
    from extractor import surreal_db

    try:
        cached_result = surreal_db.kv_cache_get(cache_key)
        if cached_result:
            # Enforce access control and filter boundaries on cached KV result
            if allowed_uuids is None:
                allowed_uuids = _get_allowed_doc_uuids(user, document_ids, actor_id=actor_id)
            cached_sources = [s.get("uuid") for s in cached_result.get("sources", [])]
            if allowed_uuids is None or all(s in allowed_uuids for s in cached_sources):
                logger.info("[Cache Hit] KV cache hit for key '%s' ($0.00 LLM cost)", cache_key)
                return cached_result
    except Exception as exc:
        logger.warning("[Cache] KV cache lookup failed: %s", exc)
    return None


def _ensure_chunks_loaded(allowed_uuids):
    if allowed_uuids is not None:
        rag_chunks.ensure_document_chunks_loaded(allowed_uuids)
    else:
        # For admins/superusers (allowed_uuids is None), ensure chunks are loaded for all completed documents

        if is_offline():
            from extractor.models import DocumentStatus, SourceDocument

            all_uuids = SourceDocument.objects.filter(status=DocumentStatus.COMPLETED).values_list("uuid", flat=True)
        else:
            from extractor import surreal_db

            sql = "SELECT doc_uuid FROM documents WHERE status = 'COMPLETED';"
            rows = surreal_db.first_result(surreal_db.run(sql))
            all_uuids = [r["doc_uuid"] for r in rows if "doc_uuid" in r]
        rag_chunks.ensure_document_chunks_loaded(all_uuids)


def reciprocal_rank_fusion(
    dense_results: list[dict[str, Any]],
    sparse_results: list[dict[str, Any]],
    k: int = 60,
    top_k: int = 5,
) -> list[dict[str, Any]]:
    """
    Fuses dense vector (HNSW) search results with sparse keyword (BM25) search results
    using Reciprocal Rank Fusion (RRF).
    """
    rrf_scores: dict[str, float] = {}
    chunk_map: dict[str, dict[str, Any]] = {}

    for rank, chunk in enumerate(dense_results):
        chunk_id = str(chunk.get("id") or (str(chunk.get("doc_uuid", "")) + "_" + str(chunk.get("chunk_index", rank))))
        chunk_map[chunk_id] = chunk
        rrf_scores[chunk_id] = rrf_scores.get(chunk_id, 0.0) + (1.0 / (k + rank + 1))

    for rank, chunk in enumerate(sparse_results):
        chunk_id = str(chunk.get("id") or (str(chunk.get("doc_uuid", "")) + "_" + str(chunk.get("chunk_index", rank))))
        chunk_map[chunk_id] = chunk
        rrf_scores[chunk_id] = rrf_scores.get(chunk_id, 0.0) + (1.0 / (k + rank + 1))

    sorted_chunk_ids = sorted(rrf_scores.keys(), key=lambda c_id: rrf_scores[c_id], reverse=True)
    return [chunk_map[c_id] for c_id in sorted_chunk_ids[:top_k]]


def _retrieve_matching_chunks(
    query_embedding: list[float],
    query_cleaned: str,
    allowed_uuids: list[str] | None,
    top_k: int,
) -> list[dict[str, Any]] | None:
    """Return fused chunks, [] for a genuinely empty corpus, or None on backend failure.

    Callers must distinguish None (SurrealDB unreachable) from [] (no relevant
    context) — reporting an outage as "no sources found" masks incidents (AUD-349).
    """
    from extractor import surreal_db

    try:
        dense = surreal_db.search_chunks_hnsw(query_embedding, limit=top_k, allowed_doc_uuids=allowed_uuids)
        sparse = surreal_db.search_chunks_bm25(query_cleaned, limit=top_k, allowed_doc_uuids=allowed_uuids)
        return reciprocal_rank_fusion(dense, sparse, k=60, top_k=top_k)
    except OSError, RuntimeError:
        logger.exception("[RAG Search] Connection error to SurrealDB.")
        return None


def _get_query_embedding(query_cleaned: str) -> list[float]:

    from extractor.llm_gateway import GeminiProcessingError, execute_embed_content_with_fallback

    try:
        query_emb_resp = execute_embed_content_with_fallback(model_name="text-embedding-004", contents=[query_cleaned])
        values = query_emb_resp.embeddings[0].values if query_emb_resp.embeddings else None
        if not values:
            # Provider failure, not bad input — keep it out of the ValueError
            # path so views don't misreport it as invalid search parameters.
            raise GeminiProcessingError("Embedding provider returned an empty vector.")
        return values
    except Exception as e:
        # Deterministic pseudo-embeddings live in a different vector space than
        # provider embeddings; using them against a production corpus returns
        # meaningless neighbours presented as grounded answers. Only degrade in
        # offline mode where the whole corpus shares the deterministic space.
        if is_offline():
            logger.warning("[RAG Query] Embedding API unavailable, using deterministic embedding fallback: %s", e)
            return rag_embeddings.generate_deterministic_embedding(query_cleaned)
        raise


def _get_selected_rag_model() -> str:
    from extractor.models import SystemSettings

    try:
        settings_obj = SystemSettings.get_or_create_settings()
        return settings_obj.selected_model
    except Exception:
        logger.exception("[RAG Query] Unable to load selected RAG model; using automatic selection.")
        return "auto"


def _rag_request_context(
    query: str,
    document_ids: list[str] | list[int] | None,
    user: Any,
    actor_id: str | None,
) -> tuple[str, str, str, list[str] | None]:
    """Resolve the shared RAG scope, cache key, and allowed-document filter.

    The cache key must distinguish scoped from unscoped searches or a
    subset-scoped answer leaks into broader queries.
    """
    from extractor import surreal_db

    query_cleaned = query.strip()
    query_hash = hashlib.sha256(query_cleaned.lower().encode("utf-8")).hexdigest()
    user_part = actor_id or (str(user.id) if (user and user.is_authenticated) else "guest")
    allowed_uuids = _get_allowed_doc_uuids(user, document_ids, actor_id=actor_id)
    scope_part = f"{user_part}:{_rag_scope_key(allowed_uuids)}"
    cache_key = f"{surreal_db.RAG_SEARCH_CACHE_PREFIX}{scope_part}:{query_hash}"
    return query_cleaned, scope_part, cache_key, allowed_uuids


def _retrieve_grounded_context(
    query_embedding: list[float],
    query_cleaned: str,
    allowed_uuids: list[str] | None,
    top_k: int,
) -> tuple[list[dict[str, Any]] | None, str, list[dict[str, Any]]]:
    """Run chunk retrieval and context assembly shared by sync and streaming RAG.

    Returns ``(matching_chunks, context_str, sources)``; ``matching_chunks`` is
    ``None`` when the retrieval backend is unavailable.
    """
    _ensure_chunks_loaded(allowed_uuids)
    matching_chunks = _retrieve_matching_chunks(query_embedding, query_cleaned, allowed_uuids, top_k)
    if not matching_chunks:
        return matching_chunks, "", []
    context_str, sources = _get_grounded_context_and_sources(matching_chunks)
    return matching_chunks, context_str, sources


def query_semantic_knowledge_rag(
    query: str,
    document_ids: list[str] | list[int] | None = None,
    top_k: int = 5,
    user: Any = None,
    actor_id: str | None = None,
) -> dict[str, Any]:
    """
    Encodes the search query, runs SurrealDB Hybrid Dense-Sparse RAG chunk search (BM25 + HNSW RRF),
    and generates a grounded answer via the LLM gateway.
    """
    query_cleaned, scope_part, cache_key, allowed_uuids = _rag_request_context(query, document_ids, user, actor_id)

    # ── 1. Exact-match KV cache lookup (SurrealDB) ────────────────────────────
    cached_result = _lookup_kv_cache(cache_key, user, document_ids, actor_id=actor_id, allowed_uuids=allowed_uuids)
    if cached_result:
        return cached_result

    # ── 2. Fetch query embedding ───────────────────────────────────────────────
    query_embedding = _get_query_embedding(query_cleaned)

    # ── 3. User preference memory enqueue (async, fire-and-forget) ────────────
    rag_memory.enqueue_user_preference_memory(user, actor_id, query_cleaned)

    # ── 4. Fetch user memories from SurrealDB ─────────────────────────────────
    user_memories_block = rag_memory.fetch_user_memories_block(user, query_embedding, actor_id=actor_id)

    # ── 5. Semantic cache lookup (SurrealDB HNSW) ─────────────────────────────
    cached_res = _lookup_semantic_cache(
        scope_part, cache_key, query_embedding, user, document_ids, actor_id=actor_id, allowed_uuids=allowed_uuids
    )
    if cached_res:
        return cached_res

    # ── 6. SurrealDB Hybrid Dense-Sparse RAG chunk search (HNSW + BM25 RRF) ───
    matching_chunks, context_str, sources = _retrieve_grounded_context(
        query_embedding, query_cleaned, allowed_uuids, top_k
    )
    if matching_chunks is None:
        # Surface the outage as a server error instead of a 200 "no context"
        # response that is indistinguishable from an empty corpus (AUD-349).
        raise RuntimeError("SurrealDB retrieval unavailable during RAG search.")
    if not matching_chunks:
        return {"answer": "No relevant source context found in the knowledge database.", "sources": []}
    selected_model = _get_selected_rag_model()

    # ── 8. Generate answer ────────────────────────────────────────────────────
    response = _generate_rag_answer(query_cleaned, context_str, user_memories_block, selected_model)
    result = {"answer": response.text, "sources": sources}

    # ── 9. Save to caches ─────────────────────────────────────────────────────
    _save_caches(scope_part, cache_key, query_cleaned, query_embedding, result)

    return result


def _format_doc_info_parts(doc_meta: dict[str, Any], chunk: dict[str, Any] | None = None) -> str:
    """Format academic and structural metadata header for a grounded RAG context block."""
    info_parts = [
        f"Source: {doc_meta.get('title', 'Unknown')}",
        f"Lang: {doc_meta.get('language', 'Unknown')}",
        f"Author: {doc_meta.get('author', 'Unknown')}",
    ]
    if chunk:
        page_num = chunk.get("page_number")
        chap = chunk.get("chapter_title")
        if page_num:
            info_parts.append(f"Page: {page_num}")
        if chap:
            info_parts.append(f"Chapter: {chap}")

    if doc_meta.get("publisher") and doc_meta["publisher"] not in ("Unknown", ""):
        info_parts.append(f"Publisher: {doc_meta['publisher']}")
    if doc_meta.get("publication_year"):
        info_parts.append(f"Year: {doc_meta['publication_year']}")
    if doc_meta.get("license_type") and doc_meta["license_type"] not in ("Unknown", ""):
        info_parts.append(f"License: {doc_meta['license_type']}")
    if doc_meta.get("doi"):
        info_parts.append(f"DOI: {doc_meta['doi']}")
    return info_parts[0] + " (" + ", ".join(info_parts[1:]) + ")"


def _get_grounded_context_and_sources(matching_chunks: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    context_blocks = []
    sources = []
    metadata_cache: dict[str, dict[str, Any]] = {}
    for idx, chunk in enumerate(matching_chunks):
        doc_uuid_str = str(chunk.get("doc_uuid", "") or "")
        doc_meta = metadata_cache.get(doc_uuid_str)
        if doc_meta is None:
            doc_meta = _get_doc_metadata(doc_uuid_str)
            metadata_cache[doc_uuid_str] = doc_meta
        doc_info = _format_doc_info_parts(doc_meta, chunk)

        page_num = chunk.get("page_number") or 1
        chap = chunk.get("chapter_title") or ""
        anchor_id = chunk.get("anchor_id") or f"page-{page_num}"
        deep_link = f"/document/{doc_uuid_str}/#{anchor_id}" if doc_uuid_str else ""

        context_blocks.append(f"--- BLOCK {idx + 1} [{doc_info}] ---\n{chunk.get('content', '')}")
        sources.append(
            {
                "id": doc_meta.get("id"),
                "uuid": doc_uuid_str,
                "title": str(doc_meta.get("title", "Unknown")),
                "author": str(doc_meta.get("author", "Unknown")),
                "language": str(doc_meta.get("language", "Unknown")),
                "publisher": str(doc_meta.get("publisher", "Unknown")),
                "publication_year": str(doc_meta.get("publication_year", "")),
                "license_type": str(doc_meta.get("license_type", "Unknown")),
                "doi": str(doc_meta.get("doi", "")),
                "chunk_index": int(chunk.get("chunk_index", 0)),
                "page_number": page_num,
                "chapter_title": chap,
                "anchor_id": anchor_id,
                "deep_link": deep_link,
            }
        )
    return "\n\n".join(context_blocks), sources


def _generate_rag_answer(query_cleaned: str, context_str: str, user_memories_block: str, selected_model: str) -> Any:
    system_instruction = f"""
    You are a Digital Preservation Librarian and Archival Scholar.
    Your task is to answer the query accurately, grounding your answers ONLY in the validated source context block below.
    
    When answering, you MUST provide explicit inline academic citations (e.g., [Author, Year]) and explicitly acknowledge the legal provenance and source of the preserved literature.
    You MUST preserve the author's original meaning and intent. Do NOT summarize away nuance or change the original points.

    If the context block doesn't contain sufficient knowledge to answer, explain humbly that the context is insufficient, and do not make up external claims.
    Keep your tone highly respectful, academic, and professional.
    {user_memories_block}
    """

    rag_prompt = f"""
    Validated Source Context:
    {context_str}

    Query:
    {query_cleaned}

    Answer:
    """

    response = generate_llm_content_unified(
        prompt=rag_prompt, system_instruction=system_instruction.strip(), model_name=selected_model
    )
    record_unified_response_spend(response)
    return response


def _stream_query_rag_events(
    query: str,
    document_ids: list[str] | list[int] | None = None,
    top_k: int = 5,
    user: Any = None,
    actor_id: str | None = None,
):
    """
    Streams grounded RAG answers as Server-Sent Events (SSE).
    Yields initial JSON metadata event with sources, followed by incremental tokens, and a final done event.
    """
    import json

    query_cleaned, scope_part, cache_key, allowed_uuids = _rag_request_context(query, document_ids, user, actor_id)

    # 1. Exact-match KV cache lookup
    cached_result = _lookup_kv_cache(cache_key, user, document_ids, actor_id=actor_id, allowed_uuids=allowed_uuids)
    if cached_result:
        yield f"data: {json.dumps({'sources': cached_result.get('sources', [])})}\n\n"
        yield f"data: {json.dumps({'token': cached_result.get('answer', '')})}\n\n"
        yield f"data: {json.dumps({'done': True})}\n\n"
        return

    try:
        query_embedding = _get_query_embedding(query_cleaned)
    except Exception as exc:
        logger.warning("[Stream RAG] Query embedding unavailable: %s", exc)
        yield f"data: {json.dumps({'error': 'Search is temporarily unavailable. Please retry.'})}\n\n"
        return

    # 2. Semantic cache lookup
    cached_semantic = _lookup_semantic_cache(
        scope_part, cache_key, query_embedding, user, document_ids, actor_id=actor_id, allowed_uuids=allowed_uuids
    )
    if cached_semantic:
        yield f"data: {json.dumps({'sources': cached_semantic.get('sources', [])})}\n\n"
        yield f"data: {json.dumps({'token': cached_semantic.get('answer', '')})}\n\n"
        yield f"data: {json.dumps({'done': True})}\n\n"
        return

    # Preference capture must run on the streaming path too — SSE is the
    # primary dashboard path, so skipping it silently drops most memories.
    rag_memory.enqueue_user_preference_memory(user, actor_id, query_cleaned)

    user_memories_block = rag_memory.fetch_user_memories_block(user, query_embedding, actor_id=actor_id)
    matching_chunks, context_str, sources = _retrieve_grounded_context(
        query_embedding, query_cleaned, allowed_uuids, top_k
    )

    if matching_chunks is None:
        yield f"data: {json.dumps({'error': 'Search is temporarily unavailable. Please retry.'})}\n\n"
        return
    if not matching_chunks:
        yield f"data: {json.dumps({'error': 'No relevant source context found in the knowledge database.'})}\n\n"
        return

    # Send initial event with grounded sources
    yield f"data: {json.dumps({'sources': sources})}\n\n"

    selected_model = _get_selected_rag_model()

    system_instruction = f"""
    You are a Digital Preservation Librarian and Archival Scholar.
    Your task is to answer the query accurately, grounding your answers ONLY in the validated source context block below.
    When answering, you MUST provide explicit inline academic citations (e.g., [Author, Year]) and explicitly acknowledge the legal provenance and source of the preserved literature.
    You MUST preserve the author's original meaning and intent. Do NOT summarize away nuance or change the original points.
    If the context block doesn't contain sufficient knowledge to answer, explain humbly that the context is insufficient, and do not make up external claims.
    Keep your tone highly respectful, academic, and professional.
    {user_memories_block}
    """.strip()

    rag_prompt = f"""
    Validated Source Context:
    {context_str}

    Query:
    {query_cleaned}

    Answer:
    """

    # 2. Stream answer tokens
    accumulated_tokens = []
    try:
        for token in generate_llm_stream_unified(
            prompt=rag_prompt, system_instruction=system_instruction, model_name=selected_model
        ):
            accumulated_tokens.append(token)
            yield f"data: {json.dumps({'token': token})}\n\n"
        full_answer = "".join(accumulated_tokens)
        if full_answer:
            _save_caches(
                scope_part, cache_key, query_cleaned, query_embedding, {"answer": full_answer, "sources": sources}
            )
    except Exception as stream_err:
        logger.warning("[Stream RAG] Error during response generation: %s", stream_err)
        yield f"data: {json.dumps({'error': 'Failed to generate response.'})}\n\n"
        return

    # 3. Final completion event
    yield f"data: {json.dumps({'done': True})}\n\n"


def stream_query_rag(
    query: str,
    document_ids: list[str] | list[int] | None = None,
    top_k: int = 5,
    user: Any = None,
    actor_id: str | None = None,
) -> Iterator[str]:
    """SSE wrapper that converts pre-stream failures into a client-visible error event."""
    import json

    try:
        yield from _stream_query_rag_events(
            query=query,
            document_ids=document_ids,
            top_k=top_k,
            user=user,
            actor_id=actor_id,
        )
    except GeneratorExit:
        raise
    except Exception as stream_setup_err:
        logger.warning("[Stream RAG] Error before streaming began: %s", stream_setup_err)
        yield f"data: {json.dumps({'error': 'Search is temporarily unavailable. Please try again.'})}\n\n"


def _parse_offline_document_ids(document_ids):

    uuids = []
    ids_int = []

    for x in document_ids:
        x_str = str(x).strip()
        if x_str:
            try:
                uuid.UUID(x_str)
                uuids.append(x_str)
            except ValueError:
                if x_str.isdigit():
                    ids_int.append(int(x_str))
    return uuids, ids_int


def _offline_document_id_filter(document_ids):
    """Build a Q filter for explicit document_ids, or None when none resolve.

    Returns a Q that matches nothing when the caller supplied IDs but none
    parsed — an explicit filter must not widen the search to every document.
    """
    from django.db.models import Q

    uuids, ids_int = _parse_offline_document_ids(document_ids)
    if not uuids and not ids_int:
        return Q(pk__in=[])
    q_filter = Q()
    if uuids:
        q_filter |= Q(uuid__in=uuids)
    if ids_int:
        q_filter |= Q(id__in=ids_int)
    return q_filter


def _get_offline_uuids(user, document_ids):
    from django.db.models import Q

    from extractor.models import SourceDocument

    if not user or not user.is_authenticated:
        qs = SourceDocument.objects.filter(uploaded_by__isnull=True)
    elif not is_staff_or_admin(user):
        qs = SourceDocument.objects.filter(Q(uploaded_by=user) | Q(uploaded_by__isnull=True))
    else:
        qs = SourceDocument.objects.all()

    if document_ids:
        qs = qs.filter(_offline_document_id_filter(document_ids))
    return [str(d.uuid) for d in qs]


def _resolve_doc_id_inputs(document_ids) -> tuple[list[str], list[int]]:
    """Partition input document IDs into valid UUID strings and integers."""

    str_uuids: list[str] = []
    int_ids: list[int] = []
    for item in document_ids:
        if not item:
            continue
        item_str = str(item).strip()
        try:
            str_uuids.append(str(uuid.UUID(item_str)))
        except ValueError, TypeError, AttributeError:
            try:
                int_ids.append(int(item_str))
            except ValueError, TypeError:
                str_uuids.append(item_str)
    return str_uuids, int_ids


def _resolve_allowed_uuids_filter(document_ids) -> list[str]:
    """Resolve input document IDs into a list of UUID strings."""
    str_uuids, int_ids = _resolve_doc_id_inputs(document_ids)
    if int_ids:
        try:
            from extractor.models import SourceDocument

            resolved = list(SourceDocument.objects.filter(id__in=int_ids).values_list("uuid", flat=True))
            str_uuids.extend(str(u) for u in resolved if u)
        except Exception as exc:
            logger.debug("[RAG] Failed to resolve SQLite doc IDs to UUIDs: %s", exc)
    return list(set(str_uuids))


def _build_surreal_user_clause(user, actor_id: str | None) -> tuple[str | None, dict[str, Any]]:
    """Build where clause and params for user tenant filtering."""
    if not user or not user.is_authenticated:
        return "uploaded_by_id = NONE", {}
    if not is_staff_or_admin(user):
        from extractor.tenant_scope import surreal_document_visibility_clause

        return surreal_document_visibility_clause(), {"user_id": actor_id or str(user.id)}
    return None, {}


def _get_surreal_uuids(user, document_ids, actor_id: str | None = None):
    from extractor import surreal_db

    if is_staff_or_admin(user) and not document_ids:
        return None

    where_clauses = []
    params: dict[str, Any] = {}
    user_clause, user_params = _build_surreal_user_clause(user, actor_id)
    if user_clause:
        where_clauses.append(user_clause)
        params.update(user_params)

    if document_ids:
        resolved_uuids = _resolve_allowed_uuids_filter(document_ids)
        if not resolved_uuids:
            # An explicit filter that resolves to nothing must not widen the
            # search to every document the user can see.
            return []
        where_clauses.append("doc_uuid INSIDE $document_ids")
        params["document_ids"] = resolved_uuids

    sql = "SELECT doc_uuid FROM documents"
    if where_clauses:
        sql += " WHERE " + " AND ".join(where_clauses)

    rows = surreal_db.first_result(surreal_db.run(sql, params))
    return [r.get("doc_uuid") for r in rows if isinstance(r, dict) and r.get("doc_uuid")]


def _get_allowed_doc_uuids(
    user: Any, document_ids: list[str] | list[int] | None, actor_id: str | None = None
) -> list[str] | None:
    """
    Returns a list of UUID strings the user is allowed to access.
    Returns None if the user is staff/superuser (no filter).
    Enforces tenant isolation on semantic cache hits and chunk searches.
    """

    if is_offline():
        return _get_offline_uuids(user, document_ids)

    return _get_surreal_uuids(user, document_ids, actor_id=actor_id)


def _get_doc_metadata(doc_uuid: str) -> dict[str, Any]:
    """Look up document ID/title/author/language from SurrealDB by UUID."""
    from extractor import surreal_db

    try:
        doc = surreal_db.get_document(doc_uuid)
        if doc:
            raw_id = doc.get("id") or doc.get("doc_uuid") or doc_uuid
            # Always normalise to string: SurrealDB returns RecordID objects online,
            # Django returns int in offline mode. A stable string contract keeps
            # serialisation, caching, and test assertions consistent across both paths.
            doc_id = str(raw_id)
            return {
                "id": doc_id,
                "title": str(doc.get("title", "Unknown") or "Unknown"),
                "author": str(doc.get("author", "Unknown") or "Unknown"),
                "language": str(doc.get("language", "Unknown") or "Unknown"),
                "publisher": str(doc.get("publisher", "Unknown") or "Unknown"),
                "publication_year": str(doc.get("publication_year", "") or ""),
                "license_type": str(doc.get("license_type", "Unknown") or "Unknown"),
                "doi": str(doc.get("doi", "") or ""),
            }
    except Exception as exc:
        logger.debug("[Metadata] Failed to read metadata: %s", exc)
    return {
        "id": doc_uuid,
        "title": "Unknown",
        "author": "Unknown",
        "language": "Unknown",
        "publisher": "Unknown",
        "publication_year": "",
        "license_type": "Unknown",
        "doi": "",
    }


def strict_librarian_search(
    query_text: str,
    *,
    owner_id: str,
    query_embedding: list[float] | None = None,
    limit: int = 10,
    doc_slug: str | None = None,
) -> dict[str, Any]:
    """Zero-LLM Strict Librarian Mode: returns verbatim evidence + deterministic coordinates."""
    from extractor import compiler, llm_stages, surreal_db

    if query_embedding is None:
        try:
            query_embedding = llm_stages.generate_query_embedding(query_text)
        except Exception:
            query_embedding = None

    anchors = surreal_db.search_anchors_hybrid(
        query_text,
        owner_id=owner_id,
        query_embedding=query_embedding,
        limit=limit,
        doc_slug=doc_slug,
    )
    evidence = [
        {
            "anchor_id": anc.get("anchor_id"),
            "source_id": anc.get("source_id"),
            "doc_slug": anc.get("doc_slug"),
            "quote": anc.get("quote", ""),
            "coord": compiler.format_anchor_coord(anc),
            "rrf_score": anc.get("rrf_score", 0.0),
        }
        for anc in anchors
    ]
    return {"mode": "strict_librarian", "query": query_text, "evidence": evidence}
