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
KORDA SurrealDB User-Memory Adapter

Semantic user memory helpers split out of ``surreal_db.py``.
Infrastructure resolves through ``extractor.surreal_db`` at call time to
preserve mock.patch semantics.
"""

from __future__ import annotations

import hashlib
import logging
from typing import cast

from extractor.document_record import UserMemorySearchRecord
from extractor.surreal.surreal_embedding_identity import EMBEDDING_MODEL_FIELD, current_embedding_model

logger = logging.getLogger(__name__)


# Memories are personal preference data; retain them on a bounded TTL rather
# than forever. Legacy rows written before expires_at existed carry NONE and
# are treated as expired by both search and purge. The TTL reads through the
# Django settings layer — never os.environ directly — so the single tolerant
# parse in core/settings.py governs every consumer uniformly (round-11 D3).
def _memory_ttl_days() -> int:
    from django.conf import settings

    return int(settings.USER_MEMORY_TTL_DAYS)


# ── User memory helpers ───────────────────────────────────────────────────────


def add_user_memory(user_id: str, memory_text: str, embedding: list[float], *, dedupe_seed: str | None = None) -> None:
    """Persist a new user memory vector with a bounded retention window."""
    # Deterministic record id makes the write idempotent: concurrent or retried
    # calls UPSERT the same row instead of passing a check-then-insert dedupe
    # race and accumulating duplicates (AUD-370). When the memory text is a
    # nondeterministic distillate, callers pass the delivery-stable source text
    # as dedupe_seed — otherwise a redelivery that re-distills to different
    # wording keys a second row for the same preference (round-11 T4).
    from extractor import surreal_db
    from extractor.provenance_state import EMBEDDING_DIMENSION

    # Round-21 VEC-F2: the HNSW DIMENSION-typed table rejects wrong-dimensional
    # writes engine-side, which the mirror-sync path then swallows as a per-row
    # warning — a malformed mirror row silently never syncs. Reject at the
    # boundary like the chunk reuse path does.
    if not isinstance(embedding, list) or len(embedding) != EMBEDDING_DIMENSION:
        raise ValueError(
            f"user memory embedding must be a {EMBEDDING_DIMENSION}-dimensional vector; "
            f"got {'non-list' if not isinstance(embedding, list) else len(embedding)}"
        )

    mem_key = hashlib.sha256(f"{user_id}\x00{dedupe_seed or memory_text}".encode()).hexdigest()
    sql = (
        "LET $rec = type::record('user_memories', $mem_key);"
        "UPSERT $rec SET"
        "  user_id = $user_id,"
        "  memory_text = $memory_text,"
        "  embedding = $embedding,"
        "  embedding_model = $embedding_model,"
        # A fresh write always carries a current-model vector, so the row is
        # definitionally not pending — without this an adoption-cleared row
        # re-stated by the user would keep a stale true marker forever.
        "  embedding_pending = false,"
        "  expires_at = time::now() + type::duration(string::concat(<string> $ttl_days, 'd'));"
    )
    # Route through the conflict-retrying write primitive: the UPSERT is
    # idempotent by deterministic key, so replay is exact, while a bare run()
    # converts engine write conflicts (concurrent memories for the same user,
    # or HNSW index-page contention) into spurious failures despite the write
    # being safely retryable — the same vocabulary gap the deletion paths had
    # (round-9 batch-1 review); the mainline CI flake of
    # test_memory_upsert_live_clears_stale_pending_marker was this class.
    res = surreal_db.execute_write_transaction(
        sql,
        {
            "mem_key": mem_key,
            "user_id": user_id,
            "memory_text": memory_text,
            "embedding": embedding,
            EMBEDDING_MODEL_FIELD: current_embedding_model(),
            "ttl_days": _memory_ttl_days(),
        },
    )
    # Surface statement-level ERR entries so a rejected memory write is not
    # acknowledged as a durable outcome (task callers rely on the raise).
    surreal_db.check_surreal_error(res)


def search_user_memories(user_id: str, query_embedding: list[float], *, limit: int = 5) -> list[UserMemorySearchRecord]:
    """Find the closest unexpired user memories using the HNSW index via the KNN operator."""
    from extractor import surreal_db

    knn_k = min(max(int(limit), 1) * 3, 50)
    # knn_k is a bounded integer derived from limit; never user-controlled text.
    sql = (
        "SELECT memory_text, "  # nosec B608 # noqa: S608 -- knn_k is a bounded integer; values are bound params
        "vector::distance::knn() AS score "
        "FROM user_memories "
        "WHERE user_id = $user_id AND embedding != NONE "
        "AND embedding_model = $emb_model "
        "AND expires_at != NONE AND expires_at > time::now() "
        f"AND embedding <|{knn_k},40|> $query_embedding "
        "ORDER BY score ASC "
        "LIMIT $limit;"
    )
    return cast(
        list[UserMemorySearchRecord],
        surreal_db.first_result(
            surreal_db.run(
                sql,
                {
                    "user_id": user_id,
                    "query_embedding": query_embedding,
                    "emb_model": current_embedding_model(),
                    "limit": limit,
                },
            )
        ),
    )


def count_user_memories(user_id: str) -> int:
    """Count unexpired user memories in SurrealDB."""
    from extractor import surreal_db

    sql = (
        "SELECT count() AS n FROM user_memories "
        "WHERE user_id = $user_id AND expires_at != NONE AND expires_at > time::now() GROUP ALL;"
    )
    results = surreal_db.first_result(surreal_db.run(sql, {"user_id": user_id}))
    if results:
        return cast(int, results[0].get("n", 0))
    return 0


def clear_user_memories(user_id: str) -> None:
    """Clear all memories for a user in SurrealDB."""
    from extractor import surreal_db

    sql = "DELETE FROM user_memories WHERE user_id = $user_id;"
    # DELETE is idempotent (absent rows are already deleted), so the
    # conflict-retrying primitive applies exactly like the upsert above.
    res = surreal_db.execute_write_transaction(sql, {"user_id": user_id})
    surreal_db.check_surreal_error(res)


def purge_expired_user_memories() -> int:
    """Delete expired user memories, including legacy rows with no expires_at.

    Delegates to the shared transactional purge (AUD-375): count and delete
    run in one transaction so the reported count matches the deleted set's
    snapshot, and rows written concurrently cannot skew the result.
    """
    from extractor.surreal import surreal_cache

    return surreal_cache.purge_expired_table("user_memories", reap_null_expires_at=True)
