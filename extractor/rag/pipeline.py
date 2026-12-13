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

"""Shared RAG preparation pipeline for the sync and SSE query paths.

``prepare_rag_plan`` owns the scope -> KV-cache -> embedding -> memory
enqueue -> semantic-cache -> memories -> chunk-retrieval -> context
sequence that ``query_semantic_knowledge_rag`` and
``_stream_query_rag_events`` previously duplicated. The two public
entry points differ only in how they render the plan: the sync path
returns a result dict (or raises), while the streaming path yields SSE
events. Helper lookups go through ``extractor.rag.core`` at call time
so existing ``mock.patch("extractor.rag.core.*")`` seams keep working.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Literal

from extractor.rag import rag_memory
from extractor.rag.rag_record import RagAnswerRecord, RagSourceRecord

logger = logging.getLogger(__name__)

RagPlanStatus = Literal["ready", "cache_hit", "embedding_failed", "unavailable", "no_context"]


@dataclass
class RagPlan:
    """Outcome of the shared RAG preparation sequence.

    ``status`` is one of:
      - ``"cache_hit"``: a KV or semantic cache answer is in ``result``
      - ``"embedding_failed"``: embedding generation raised; ``error`` holds it
      - ``"unavailable"``: the retrieval backend is unreachable
      - ``"no_context"``: retrieval succeeded but found no relevant chunks
      - ``"ready"``: all inputs for answer generation are populated
    """

    status: RagPlanStatus = "ready"
    result: RagAnswerRecord | None = None
    # Correlation invariant: error is set iff status == "embedding_failed";
    # result is set iff status == "cache_hit". Callers rely on the pairing.
    error: Exception | None = None
    query_cleaned: str = ""
    scope_part: str = ""
    cache_key: str = ""
    allowed_uuids: list[str] | None = None
    query_embedding: list[float] = field(default_factory=list)
    user_memories_block: str = ""
    context_str: str = ""
    sources: list[RagSourceRecord] = field(default_factory=list)
    selected_model: str = ""


def _core() -> Any:
    from extractor.rag import core

    return core


def prepare_rag_plan(
    query: str,
    document_ids: list[str] | list[int] | None = None,
    top_k: int = 5,
    user: Any = None,
    actor_id: str | None = None,
) -> RagPlan:
    """Run the shared RAG preparation sequence and return a renderable plan."""
    core = _core()
    plan = RagPlan()

    plan.query_cleaned, plan.scope_part, plan.cache_key, plan.allowed_uuids = core._rag_request_context(
        query, document_ids, user, actor_id
    )

    # 1. Exact-match KV cache lookup (SurrealDB)
    kv_hit = core._lookup_kv_cache(
        plan.cache_key, user, document_ids, actor_id=actor_id, allowed_uuids=plan.allowed_uuids
    )
    if kv_hit:
        plan.status = "cache_hit"
        plan.result = kv_hit
        return plan

    # 2. Fetch query embedding — failures are surfaced to the caller so the
    #    sync path can propagate and the stream path can emit its error event.
    try:
        plan.query_embedding = core._get_query_embedding(plan.query_cleaned)
    except Exception as exc:
        plan.status = "embedding_failed"
        plan.error = exc
        return plan

    # 3. User preference memory enqueue (async, fire-and-forget). Runs on the
    #    streaming path too — SSE is the primary dashboard path.
    rag_memory.enqueue_user_preference_memory(user, actor_id, plan.query_cleaned)

    # 4. Semantic cache lookup (SurrealDB HNSW)
    semantic_hit = core._lookup_semantic_cache(
        plan.scope_part,
        plan.cache_key,
        plan.query_embedding,
        user,
        document_ids,
        actor_id=actor_id,
        allowed_uuids=plan.allowed_uuids,
    )
    if semantic_hit:
        plan.status = "cache_hit"
        plan.result = semantic_hit
        return plan

    # 5. Fetch user memories from SurrealDB
    plan.user_memories_block = rag_memory.fetch_user_memories_block(user, plan.query_embedding, actor_id=actor_id)

    # 6-7. Hybrid Dense-Sparse chunk search + grounded context assembly
    matching_chunks, plan.context_str, plan.sources = core._retrieve_grounded_context(
        plan.query_embedding, plan.query_cleaned, plan.allowed_uuids, top_k
    )
    if matching_chunks is None:
        plan.status = "unavailable"
        return plan
    if not matching_chunks:
        plan.status = "no_context"
        return plan

    plan.selected_model = core._get_selected_rag_model()
    return plan
