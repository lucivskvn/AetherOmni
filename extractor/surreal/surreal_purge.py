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

"""Cross-domain data-lifecycle operations.

Owns destructive whole-corpus operations that span every SurrealDB table
rather than a single domain — currently ``purge_all``, the user-triggered
"reset memory" path. Infrastructure resolves through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.
"""

from __future__ import annotations

import logging

from extractor.surreal import surreal_offline_store
from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)


def purge_all() -> None:
    """Delete all user-derived knowledge records, retaining financial and audit data.

    Covers the full derived corpus — documents, chunks, rag_cache, sources,
    source-version counters, anchors, crystals, exam items/attempts (including their tests and
    attempted_on graph edges), entity graph, context cache, user
    memories, and the OCR/refinement content entries of kv_cache — while
    preserving monthly_spend_ledger,
    document_spend_reconciliations, audit_logs, system_settings, and the
    operational rows of kv_cache (rate-limit buckets, reference pricing,
    transient locks — none of which carry document content).
    """
    from extractor import surreal_db
    from extractor.surreal import surreal_audit

    if is_offline():
        from extractor.models import SourceDocument

        SourceDocument.objects.all().delete()
        surreal_offline_store.clear_all()
        return

    documents = surreal_db.list_documents()
    if not all(surreal_audit.flush_document_cost(document) for document in documents):
        raise RuntimeError("Document costs could not be recorded; purge aborted.")
    # Atomic purge: an unchecked multi-statement run can leave a partial
    # corpus (documents gone, chunks/caches orphaned) while reporting success.
    # The conflict-retrying primitive is mandatory here, not optional: this
    # transaction writes to every content table at once, so ANY concurrent
    # pipeline or user write collides with it — a raw run reports the
    # transient snapshot conflict as a hard Reset Memory failure even though
    # the DELETEs are trivially replay-safe (CI flake on #577 exposed the
    # production gap).
    surreal_db.execute_write_transaction(
        "BEGIN TRANSACTION;"
        "DELETE FROM documents; DELETE FROM chunks; DELETE FROM rag_cache; DELETE FROM user_memories; "
        "DELETE FROM source; DELETE FROM source_version; DELETE FROM anchor; DELETE FROM anchored_in; "
        "DELETE FROM crystal; DELETE FROM grounded_in; "
        "DELETE FROM exam_item; DELETE FROM attempt; DELETE FROM tests; DELETE FROM attempted_on; "
        "DELETE FROM entities; DELETE FROM chunk_references; DELETE FROM entity_relations; "
        "DELETE FROM context_cache;"
        "COMMIT TRANSACTION;",
        {},
    )
    # GDPR content erasure (audit round 9 R9-2): OCR/refine kv entries carry
    # full document text. The preserve-kv_cache justification covers only
    # operational rows (rate-limit buckets, reference pricing, locks) — never
    # document content — so the content prefixes are erased here while
    # operational keys stay. Best-effort per keyspace: the 24h TTL bounds any
    # leak, and a kv failure must not roll back the completed corpus purge.
    try:
        # rag_search_cache rows cache full generated answers — document-
        # derived content, not operational metadata — so the preserve-kv
        # justification does not cover them either; without erasure up to
        # 24h of erased-corpus answers survive Reset Memory (audit round 13
        # S-F7).
        from extractor.surreal.surreal_kv import RAG_SEARCH_CACHE_PREFIX

        for content_prefix in ("ocr:", "refine:", RAG_SEARCH_CACHE_PREFIX):
            surreal_db.kv_cache_delete_pattern(content_prefix)
    except Exception:
        logger.exception("[Purge] kv-cache content-prefix erasure failed")
