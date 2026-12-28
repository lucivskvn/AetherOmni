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

"""Embedding generation for RAG chunk indexing and query vectors.

Owns provider embedding fetch with SurrealDB cache reuse, deterministic
offline fallbacks, and the failed-embedding sentinel contract. The
query/retrieval path lives in ``core.py``.
"""

from __future__ import annotations

import hashlib
import logging
import math
from typing import Any

from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)


class EmbeddingPassHalted(Exception):
    """Raised inside the embedding pass when the pipeline's halt predicate
    fires — the document was cancelled, deleted, or superseded mid-pass.
    Distinct from provider failures so the fallback/sentinel paths never
    swallow it: halting abandons the pass rather than poisoning the
    remaining chunks with sentinels the persistence fence would discard."""


def _fallback_batch_embeddings(batch: list[str], err: Exception, is_offline: bool) -> list[Any]:
    if is_offline:
        logger.warning("[Embeddings] Batch embedding API failed, falling back to deterministic embeddings: %s", err)
        return [generate_deterministic_embedding(text) for text in batch]

    logger.warning("[Embeddings] Batch embedding API failed, storing sentinel value: %s", err)
    return [_EMBEDDING_FAILED_SENTINEL for _ in batch]


def _fetch_missing_embeddings(
    missing_indices: list[int],
    missing_texts: list[str],
    model_name: str,
    halt_check: Any = None,
) -> dict[int, list[float] | None]:
    """Batch-fetch embeddings for texts not found in the SurrealDB cache."""

    from extractor.llm.llm_gateway import enforce_monthly_budget, execute_embed_content_with_fallback

    offline_mode = is_offline()
    logger.info("[Embeddings] Fetching %s new embeddings from API...", len(missing_texts))
    batch_size = 20
    result: dict[int, list[float] | None] = {}
    for i in range(0, len(missing_texts), batch_size):
        if halt_check is not None and halt_check():
            raise EmbeddingPassHalted("pipeline halted mid embedding pass")
        # Per-batch budget gate, mirroring the stage-2 per-chunk contract: the
        # stage-level gate fires once before hundreds of batches, and a large
        # document can cross the monthly cap dozens of batches into the loop —
        # without this check nothing stops the remaining spend.
        # BudgetExceededException propagates: the cap-hit contract is pinned by
        # the batch-cap test and handled upstream. A RuntimeError ledger fault
        # is different — it is an infrastructure failure, not a cap verdict, and
        # escaping here would fail the whole document even though extraction and
        # refinement already completed. Stop spend immediately (fail-closed —
        # no further provider calls) but return what accumulated with sentinels
        # for the remainder: the exact shape the provider-failure fallback
        # already produces, which the healing sweep backfills once the ledger
        # recovers.
        try:
            enforce_monthly_budget()
        except RuntimeError as ledger_err:
            logger.warning(
                "[Embeddings] Spend ledger unreadable mid-batch (%s); halting embedding spend, sentinel-filling remainder.",
                ledger_err,
            )
            for remaining_idx in missing_indices[i:]:
                result.setdefault(remaining_idx, _EMBEDDING_FAILED_SENTINEL)
            break
        batch = missing_texts[i : i + batch_size]
        batch_indices = missing_indices[i : i + batch_size]
        try:
            response = execute_embed_content_with_fallback(model_name=model_name, contents=batch)
            values = [
                _dim_validated_or_sentinel(embedding_obj.values, context="batch") if embedding_obj.values else None
                for embedding_obj in response.embeddings
            ]
        except Exception as e:
            values = _fallback_batch_embeddings(batch, e, offline_mode)
        # Align within each batch: a short provider response must not shift
        # later batches' vectors onto the wrong chunk indices.
        result.update(zip(batch_indices, values))
    return result


def _resolve_cached_vector(
    text: str, cached_map: dict[str, list[float]], batch_performed: bool, *, scope_owner_id: str | None
):
    """Resolve one text's cached vector, falling back to the single-row lookup
    only when the batch lookup never ran (avoids N+1 when it did). Keys are
    raw text — the reuse identity is raw-content equality (see the batch
    call-site comment)."""
    from extractor import surreal_db

    cached_vector = cached_map.get(text)
    if not cached_vector and text.strip() and not batch_performed:
        try:
            cached_vector = surreal_db.find_chunk_embedding(text, scope_owner_id=scope_owner_id)
        except Exception as e:
            logger.debug("[Embeddings Cache] Failed fallback lookup of chunk embedding: %s", e)
    return cached_vector


def _lookup_cached_embeddings(
    chunks_list: list[str], surreal_db: Any, *, scope_owner_id: str | None = None
) -> tuple[list[list[float] | None], list[int], list[str]]:
    if not chunks_list:
        return [], [], []

    final_embeddings: list[list[float] | None] = [None] * len(chunks_list)
    missing_indices: list[int] = []
    missing_texts: list[str] = []

    # Reuse lookups must key on the RAW text: chunk rows store unstripped
    # content (build_chunk_payload persists chunk_text verbatim) and the
    # embedding itself is computed on the raw text below, so identity in this
    # cache is raw-text equality. The pre-fix shape queried and resolved by
    # stripped text while storage stayed raw — any chunk with leading or
    # trailing whitespace could never hit and was re-embedded at provider cost
    # on every reprocess pass, deterministically (audit round 13 RAG-3). The
    # strip survives only as the whitespace-only gate: whitespace chunks embed
    # nothing.
    cleaned_texts = [text.strip() for text in chunks_list]
    cached_map: dict[str, list[float]] = {}
    batch_performed = False
    try:
        cached_map = surreal_db.find_chunk_embeddings_batch(chunks_list, scope_owner_id=scope_owner_id)
        batch_performed = True
    except Exception as e:
        logger.debug("[Embeddings Cache] Failed batch lookup of chunk embeddings: %s", e)

    for idx, text in enumerate(chunks_list):
        cleaned_text = cleaned_texts[idx]
        cached_vector = _resolve_cached_vector(text, cached_map, batch_performed, scope_owner_id=scope_owner_id)
        # Cached rows are not inherently width-safe: the schema constrains
        # element type, not dimension, so a pre-guard write or restore can
        # hold a wrong-width vector stamped with the current model — and
        # recreate_chunks preserves that stamp, making the poisoned row
        # invisible to the cross-model adoption sweep forever.
        validated = _dim_validated_or_sentinel(cached_vector, context=f"cache chunk {idx}") if cached_vector else None
        if validated:
            final_embeddings[idx] = validated
        elif cleaned_text:
            missing_indices.append(idx)
            missing_texts.append(text)
        # Whitespace-only chunks skip the embedding API entirely; they stay
        # None and are treated as failed sentinels by _fill_missing_fallbacks.
    return final_embeddings, missing_indices, missing_texts


def generate_deterministic_embedding(text: str, dimension: int = 768) -> list[float]:
    """
    Generate a normalized deterministic pseudo-embedding vector for a given text chunk.
    Used during offline mode (SURREALDB_OFFLINE=True) or when no Vertex/Gemini API keys are configured,
    guaranteeing HNSW 768 cosine compatibility without outbound API calls.
    """
    if not text:
        return [0.0] * dimension

    vec: list[float] = []
    text_bytes = text.encode("utf-8")
    blocks_needed = (dimension + 7) // 8
    for i in range(blocks_needed):
        block_hash = hashlib.sha256(text_bytes + i.to_bytes(4, "big")).digest()
        for j in range(0, len(block_hash), 4):
            if len(vec) < dimension:
                val = int.from_bytes(block_hash[j : j + 4], "big", signed=True) / (2**31)
                vec.append(val)

    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 0:
        return [x / norm for x in vec]
    return [0.0] * dimension


# Sentinel value stored in place of a failed embedding so HNSW queries can
# exclude it rather than silently returning the wrong results (EDGE-01 fix).
_EMBEDDING_FAILED_SENTINEL = None


def _dim_validated_or_sentinel(vec: object, *, context: str) -> list[float] | None:
    """Reject wrong-dimension vectors to the failed sentinel.

    The HNSW indexes are fixed-width (schema.surql DIMENSION 768); a model or
    output_dimensionality change emitting any other width would otherwise write
    rows the vector leg silently can never serve — invisible to vector search
    while BM25 masks the outage. The sentinel keeps the row re-embeddable.
    """
    from extractor.provenance_state import EMBEDDING_DIMENSION

    if isinstance(vec, list) and len(vec) == EMBEDDING_DIMENSION:
        return vec
    logger.warning(
        "[Embeddings] Rejecting %s vector of dimension %s (expected %s) — storing sentinel instead.",
        context,
        len(vec) if isinstance(vec, list) else type(vec).__name__,
        EMBEDDING_DIMENSION,
    )
    return _EMBEDDING_FAILED_SENTINEL


def _budget_allows_embedding(idx: int) -> bool:
    """Per-call budget fence for the embedding loop.

    One upfront gate cannot stop a per-chunk loop from overshooting the cap
    mid-flight. A False result means the chunk — and by iteration every later
    chunk — stores the sentinel without spending.
    """
    from extractor.llm.llm_gateway import BudgetExceededException, enforce_monthly_budget

    try:
        enforce_monthly_budget()
    except BudgetExceededException:
        logger.warning(
            "[Embeddings] Monthly budget exhausted mid-pass at chunk %s — remaining chunks store sentinels.",
            idx,
        )
        return False
    except Exception as budget_read_exc:
        # The fail-closed RuntimeError means the spend snapshot is unreadable —
        # and by this point the paid extraction/refinement legs have ALREADY
        # completed for this document. Propagating fails the whole task, and
        # every redelivery re-spends those legs while the ledger is the broken
        # component. Degrade instead: sentinel chunks are exactly what the
        # hourly null-chunk backfill sweep heals once the ledger recovers, so
        # the document completes once and the vectors converge later. No spend
        # is skipped — the embedding calls simply never happen.
        logger.warning(
            "[Embeddings] Budget check unavailable mid-pass at chunk %s (%s) — remaining chunks store sentinels.",
            idx,
            budget_read_exc,
        )
        return False
    return True


def _attempt_live_embedding(idx: int, chunk_text: str, model_name: str) -> list[float] | None:
    """One budget-fenced provider embedding attempt for a single chunk.

    Returns the vector on success, the failed sentinel on budget exhaustion or
    any provider/transport failure — matching the batch contract that one bad
    chunk never aborts the document's embedding pass.
    """
    from extractor.llm.llm_gateway import execute_embed_content_with_fallback

    if not _budget_allows_embedding(idx):
        return _EMBEDDING_FAILED_SENTINEL
    try:
        response = execute_embed_content_with_fallback(model_name=model_name, contents=[chunk_text])
        if not response.embeddings:
            raise ValueError("Embedding provider returned no embeddings.")
        raw_vec = response.embeddings[0].values
        return _dim_validated_or_sentinel(raw_vec, context=f"chunk {idx}") if raw_vec else _EMBEDDING_FAILED_SENTINEL
    except Exception as exc:
        logger.warning(
            "[Embeddings] Live embedding failed for chunk %s (%s) — storing sentinel value to exclude from HNSW queries.",
            idx,
            exc,
        )
        return _EMBEDDING_FAILED_SENTINEL


def _fill_missing_fallbacks(final_embeddings, chunks_list, model_name, halt_check=None):

    offline_mode = is_offline()

    consecutive_failures = 0
    max_consecutive_failures = 10
    for idx, emb in enumerate(final_embeddings):
        if emb is not None:
            continue
        if not str(chunks_list[idx]).strip():
            # Whitespace-only chunk: no provider call; remains a failed sentinel.
            final_embeddings[idx] = _EMBEDDING_FAILED_SENTINEL
            continue
        if offline_mode:
            final_embeddings[idx] = generate_deterministic_embedding(chunks_list[idx])
            continue
        if consecutive_failures >= max_consecutive_failures:
            # Provider outage on a large document: stop after a bounded run of
            # failures instead of issuing one call per remaining chunk (AUD-350).
            final_embeddings[idx] = _EMBEDDING_FAILED_SENTINEL
            continue

        if halt_check is not None and halt_check():
            raise EmbeddingPassHalted("pipeline halted during fallback embedding fills")

        final_embeddings[idx] = _attempt_live_embedding(idx, chunks_list[idx], model_name)
        if final_embeddings[idx] is None:
            # Any sentinel outcome — provider failure, dimension rejection, or
            # budget exhaustion — counts toward the bounded-failure circuit breaker.
            consecutive_failures += 1
        else:
            consecutive_failures = 0


def generate_surreal_embeddings(
    chunks_list: list[str],
    model_name: str | None = None,
    halt_check: Any = None,
    *,
    reuse_scope_owner_id: str | None = None,
) -> list[list[float] | None]:
    """
    Fetch 768-dimension text embeddings from Google Vertex AI / AI Studio for a list of text chunks.
    Replaces the old generate_pgvector_embeddings function.
    Results are stored in SurrealDB chunks via surreal_db.recreate_chunks.
    Reuse existing vectors from SurrealDB if they exist to avoid Gemini costs.
    """
    from django.conf import settings as django_settings

    from extractor import surreal_db

    if model_name is None:
        # The selector is deployment-wide state, resolved at call time so an
        # env change never leaves producer/consumer paths in divergent spaces.
        model_name = django_settings.GEMINI_EMBEDDING_MODEL

    logger.info("[Embeddings] Fetching embeddings for %s chunks...", len(chunks_list))

    final_embeddings, missing_indices, missing_texts = _lookup_cached_embeddings(
        chunks_list, surreal_db, scope_owner_id=reuse_scope_owner_id
    )

    if missing_texts:
        fetched = _fetch_missing_embeddings(missing_indices, missing_texts, model_name, halt_check)
        for idx, emb in fetched.items():
            if idx < len(final_embeddings):
                final_embeddings[idx] = emb

    _fill_missing_fallbacks(final_embeddings, chunks_list, model_name, halt_check)

    return final_embeddings
