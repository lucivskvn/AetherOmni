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

"""Chunk lifecycle guard for RAG retrieval.

Owns on-demand chunk regeneration for COMPLETED documents whose chunks are
missing at query time. The query/retrieval path lives in ``core.py``.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from typing import Any

from extractor.document_record import DocumentRecord
from extractor.task_state import CLOUD_TASK_NAME, PENDING_OP_REEMBED, PENDING_OPERATION, REEMBED_DOCUMENT_TASK

logger = logging.getLogger(__name__)


def _regen_marker_key(doc_uuid_str: str) -> str:
    return f"regen_enqueued:{doc_uuid_str}"


def _release_regen_claim(doc_uuid_str: str, surreal_db: Any) -> None:
    """Best-effort release of the pre-enqueue claim so a later query can retry."""
    try:
        surreal_db.kv_cache_delete(_regen_marker_key(doc_uuid_str))
    except Exception:
        logger.debug("[Surreal Sync] Regen claim release failed for %s", doc_uuid_str)


def _regenerate_chunks_for_doc(doc: DocumentRecord, doc_uuid_str: str, surreal_db: Any) -> None:
    """Queue chunk+embedding regeneration for a COMPLETED document missing chunks.

    Regeneration runs through the re-embed task (Cloud Task in production,
    daemon thread in DEBUG) so the budget gate, cancellation fencing, and task
    identity checks apply. Doing it synchronously inside a search request
    multiplied spend and could exceed the request timeout (AUD-348).
    """
    from extractor.models import DocumentStatus

    if doc.get("status") != DocumentStatus.COMPLETED or not (doc.get("refined_markdown") or "").strip():
        logger.warning("[Surreal Sync] Document %s is status %s, skipping sync.", doc_uuid_str, doc.get("status"))
        return
    if doc.get(PENDING_OPERATION) == PENDING_OP_REEMBED:
        return  # A re-embed is already queued or in flight for this document.
    try:
        if surreal_db.kv_cache_get(_regen_marker_key(doc_uuid_str)):
            return  # Recently enqueued; avoid a task per concurrent query.
    except Exception as exc:
        logger.debug("[Surreal Sync] Regen marker lookup failed for %s: %s", doc_uuid_str, exc)
    logger.info("[Surreal Sync] JSON missing for COMPLETED document %s. Enqueueing re-embed...", doc_uuid_str)
    try:
        import extractor.tasks.cloud_tasks as cloud_tasks

        # Claim the enqueue right BEFORE any side effect: the KV unique-index
        # INSERT is atomic cross-instance, while the pending_operation CAS only
        # guards document status — without the claim, concurrent queries on a
        # chunk-missing doc all pass both checks and each dispatches its own
        # REEMBED task, duplicating embedding spend for every chunk.
        try:
            # The claim value MUST be a per-attempt unique token, not a
            # constant: kv_cache_add resolves an ambiguous-commit collision by
            # comparing the stored value with ours — two concurrent queries
            # both writing True would EACH read the holder's "true", see it
            # equal to their own, and both conclude they own the claim,
            # duplicating the REEMBED dispatch and its embedding spend (audit
            # round 13 S-F1).
            claimed = surreal_db.kv_cache_add(
                _regen_marker_key(doc_uuid_str), secrets.token_urlsafe(16), ttl_seconds=900
            )
        except Exception as exc:
            # An indeterminate claim must not enqueue either: a false positive
            # merely defers regeneration to a later query, a duplicated task
            # spends real money.
            logger.debug("[Surreal Sync] Regen claim indeterminate for %s: %s", doc_uuid_str, exc)
            return
        if not claimed:
            return

        # Mark the doc as awaiting re-embed BEFORE dispatch so a dead run is
        # reaped as reembed (never full pipeline, which would destroy edits).
        # CAS on COMPLETED: if the doc changed state, skip the enqueue.
        # The minted task identity rides the same mutation as the marker
        # (P2-3): the row carries the dispatch identity atomically, so the
        # fenced persist can never mistake this re-dispatch for a superseded
        # one — a COMPLETED doc still wears the identity of its original
        # processing run, which an unfenced rotation-free write would either
        # clobber (re-opening the orphaned-claim window) or trip over.
        task_identity = cloud_tasks.mint_document_task_identity()
        marked = surreal_db.update_document_cas(
            doc_uuid_str,
            {PENDING_OPERATION: PENDING_OP_REEMBED, CLOUD_TASK_NAME: task_identity},
            allowed_statuses=[DocumentStatus.COMPLETED],
        )
        if marked is None:
            _release_regen_claim(doc_uuid_str, surreal_db)
            return
        try:
            cloud_tasks.enqueue(
                REEMBED_DOCUMENT_TASK, {"document_uuid": doc_uuid_str}, preassigned_task_name=task_identity
            )
        except Exception:
            # A COMPLETED doc carrying pending_operation="reembed" is skipped
            # by this guard forever; clear the marker so a later query can
            # retry the regeneration enqueue. The rollback is fenced on the
            # identity this flow wrote: a concurrent rotation that already
            # overwrote it owns the document now and must not be clobbered.
            try:
                surreal_db.update_document_cas(
                    doc_uuid_str,
                    {PENDING_OPERATION: "", CLOUD_TASK_NAME: ""},
                    allowed_statuses=[DocumentStatus.COMPLETED],
                    allowed_cloud_task_names=[task_identity],
                )
            except Exception:
                logger.debug("[Surreal Sync] Failed to clear reembed marker for %s", doc_uuid_str)
            _release_regen_claim(doc_uuid_str, surreal_db)
            raise
        # The pre-side-effect claim already holds the marker for the full TTL —
        # no post-enqueue write is needed.
    except Exception as exc:
        logger.warning("[Surreal Sync] Failed to enqueue chunk regeneration for %s: %s", doc_uuid_str, exc)


def _normalize_doc_uuid_list(doc_uuids: Any) -> list[str]:
    """Convert any UUID input (single value, iterable, or None) to a non-empty list of strings."""
    if doc_uuids is None:
        return []
    if isinstance(doc_uuids, str | uuid.UUID):
        return [str(doc_uuids)]
    try:
        return [str(u) for u in doc_uuids if str(u)]
    except TypeError:
        return [str(doc_uuids)]


def _reload_missing_chunks(missing_uuids: list[str], surreal_db: Any) -> None:
    """Regenerate chunks for documents that are present in SurrealDB but have no chunks."""
    for doc_uuid_str in missing_uuids:
        try:
            doc = surreal_db.get_document(doc_uuid_str)
            if not doc:
                continue
        except (OSError, ValueError, RuntimeError) as doc_err:
            logger.debug("[Surreal Sync] Skipping %s: %s", doc_uuid_str, doc_err)
            continue
        try:
            _regenerate_chunks_for_doc(doc, doc_uuid_str, surreal_db)
        except Exception as exc:
            logger.warning("[Surreal Sync] Failed to ensure chunks for %s: %s", doc_uuid_str, exc)


def ensure_document_chunks_loaded(doc_uuids: Any) -> None:
    """
    Checks if chunks for doc_uuids exist in SurrealDB.
    If they are missing and the document is COMPLETED, this function regenerates the chunks
    and embeddings on-the-fly.
    """
    from extractor import surreal_db

    doc_uuid_strs = _normalize_doc_uuid_list(doc_uuids)
    if not doc_uuid_strs:
        return

    try:
        counts = surreal_db.count_documents_chunks(doc_uuid_strs)
    except Exception as exc:
        # Cannot distinguish "chunks missing" from "count query failed";
        # treating every doc as missing would convert a read outage into a
        # re-embed enqueue storm (staff scope can span the whole corpus).
        # Skip regeneration this pass — retrieval degrades gracefully and
        # the next query retries the count.
        logger.warning("[Surreal Sync] Failed to check chunks count for list; skipping regeneration pass: %s", exc)
        return

    missing_uuids = [u for u in doc_uuid_strs if counts.get(u, 0) == 0]
    if missing_uuids:
        _reload_missing_chunks(missing_uuids, surreal_db)
