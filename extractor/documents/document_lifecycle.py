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

"""Document lifecycle transitions shared by the view retry/restart paths.

Owns the compare-and-swap contract for returning a document to PENDING:
pending ``reembed`` markers are preserved so user edits in
``refined_markdown`` are never destroyed by a full re-extraction (AUD-355),
the write is fenced on non-active statuses and the observed marker so a
concurrent transition cannot be clobbered (AUD-433), and spend fields are
intentionally left untouched because they record already-incurred spend
(AUD-311).
"""

from __future__ import annotations

from typing import NamedTuple

from extractor.document_record import DocumentRecord, DocumentWritePayload
from extractor.task_state import (
    CANCEL_REQUESTED,
    CLOUD_TASK_NAME,
    PENDING_OP_REEMBED,
    PENDING_OPERATION,
    DocumentStatusValue,
)


class RequeueOutcome(NamedTuple):
    """Result of a successful requeue CAS.

    ``doc_ref`` is the post-write document row; ``reembed_only`` tells the
    caller to enqueue the re-embed task instead of full re-extraction.
    """

    doc_ref: DocumentRecord
    reembed_only: bool


def requeue_document_for_reprocessing(
    doc_uuid: str,
    raw_doc: DocumentRecord,
    *,
    retry_count: int,
    is_restart: bool,
    allowed_statuses: list[DocumentStatusValue] | None = None,
    new_cloud_task_name: str | None = None,
) -> RequeueOutcome | None:
    """CAS a document back to PENDING, preserving a pending re-embed marker.

    ``retry_count``/``is_restart`` describe the validated row the caller
    already authorized; the CAS fences on the non-active status set and the
    observed ``pending_operation`` marker. ``allowed_statuses`` narrows the
    status fence for callers whose semantics demand a stricter gate (the
    upload retry path only resurrects FAILED rows). Spend fields
    (``cost_usd``, token counts) are deliberately absent from the payload so
    incurred spend is never erased (AUD-311). ``retry_count`` resets to 0 on
    a manual restart (COMPLETED/PENDING) and increments on a FAILED retry.
    Returns ``None`` when the CAS guard rejected the write — the document
    changed state concurrently and the caller must surface a conflict.
    """
    from django.utils import timezone

    from extractor import surreal_db
    from extractor.models import DocumentStatus
    from extractor.utils import format_datetime

    pending_reembed = (raw_doc.get(PENDING_OPERATION) or "") == PENDING_OP_REEMBED

    write_payload: DocumentWritePayload = {
        "status": DocumentStatus.PENDING,
        PENDING_OPERATION: PENDING_OP_REEMBED if pending_reembed else "",
        "error_message": "",
        "retry_count": 0 if is_restart else retry_count + 1,
        CANCEL_REQUESTED: False,
        "updated_at": format_datetime(timezone.now()),
    }
    if new_cloud_task_name is not None:
        # Atomic identity rotation (P2-3): the task identity rides the same
        # mutation as the status CAS, so no interleaving exists in which a
        # superseded delivery claims the document after the status flip but
        # before the identity write — the window that stranded documents with
        # a live-looking claim and burned retry budget to a false FAILED.
        write_payload[CLOUD_TASK_NAME] = new_cloud_task_name
    doc_ref = surreal_db.update_document_cas(
        doc_uuid,
        write_payload,
        allowed_statuses=(
            allowed_statuses
            if allowed_statuses is not None
            else [DocumentStatus.PENDING, DocumentStatus.FAILED, DocumentStatus.COMPLETED]
        ),
        # A save that lands between the read and this write flips the doc to
        # PENDING with pending_operation="reembed"; matching only on status
        # would clobber that marker and queue full re-extraction over the
        # user's edits. Require the marker to be unchanged too.
        allowed_pending_operations=[raw_doc.get(PENDING_OPERATION) or ""],
        # Double-producer fencing: two concurrent requeues both observe the
        # same identity; the loser's CAS must fail once the winner rotates it
        # or both dispatch and the document double-spends the pipeline.
        allowed_cloud_task_names=([raw_doc.get(CLOUD_TASK_NAME) or ""] if new_cloud_task_name is not None else None),
    )
    if doc_ref is None:
        return None
    return RequeueOutcome(doc_ref=doc_ref, reembed_only=pending_reembed)
