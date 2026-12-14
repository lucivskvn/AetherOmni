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

"""Document teardown mechanics shared by the delete views and expiry sweep.

Owns the physical blob purge (with shared-reference skip), path
refcounting, the in-flight abort, the post-delete orphan sweep, the
record+mirror delete dispatch, and the DELETED broadcast that were
triplicated across ``DocumentDeleteView``, bulk delete, and
``cleanup_expired_documents_task``. Callers keep their own audit writes,
record-delete ordering, and authorization; these helpers take the derived
values plus an explicit error policy so each site keeps its contract
(fail-closed 503 for single delete, per-document failure for bulk, retain
record for the GDPR sweep).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from extractor.documents.document_projection import DocumentLike
    from extractor.documents.document_record import DocumentRecord

logger = logging.getLogger(__name__)


def count_path_references(file_path: str, *, excluding_doc_uuid: str | None = None, surreal_db: Any = None) -> int:
    """Count documents referencing a storage path, optionally excluding one.

    Refcounts key on the storage path, not the content hash: identical
    uploads by different tenants occupy distinct blobs, so a hash-wide
    count would pin files no surviving document references.
    """
    if surreal_db is None:
        from extractor import surreal_db as _surreal_db

        surreal_db = _surreal_db
    if excluding_doc_uuid is not None:
        return int(surreal_db.count_documents_with_path_excluding(file_path, str(excluding_doc_uuid)))
    return int(surreal_db.count_documents_by_file_path([file_path]).get(file_path, 0))


def shared_references(total_including_self: int) -> int:
    """Siblings still referencing a path when the total count includes self."""
    return max(0, total_including_self - 1)


def purge_document_blob(
    file_path: str,
    *,
    file_hash: str = "",
    shared_references: int = 0,
    storage: Any = None,
    file_obj: Any = None,
    log_prefix: str = "[Delete]",
) -> bool:
    """Physically delete a document blob when no sibling references remain.

    Returns True when the blob is removed or intentionally preserved by a
    nonzero ``shared_references`` count; False when deletion was attempted
    and failed so the caller can retain the record and allow retry.
    """
    if shared_references != 0:
        logger.info(
            "%s Preserved file %s (shared with %s entries).",
            log_prefix,
            file_hash or file_path,
            shared_references,
        )
        return True
    try:
        if file_obj is not None:
            file_obj.delete(save=False)
        else:
            from django.core.files.storage import default_storage

            file_store = storage if storage is not None else default_storage
            path_str = str(file_path or "").strip()
            if path_str and file_store.exists(path_str):
                file_store.delete(path_str)
        logger.info("%s Purged file %s physically.", log_prefix, file_hash or file_path)
        return True
    except Exception as exc:
        logger.warning("%s Failed to physically delete file %s: %s", log_prefix, file_hash or file_path, exc)
        return False


def sweep_orphaned_blob(
    file_path: str,
    *,
    file_hash: str = "",
    storage: Any = None,
    surreal_db: Any = None,
    log_prefix: str = "[Delete]",
) -> None:
    """Re-count references for ``file_path`` and purge the blob if orphaned.

    Best-effort: the document record is already gone, so failures are logged
    rather than raised. Covers the shared-path delete race where concurrent
    deletes of sibling documents can leave a blob with zero referrers.
    """
    try:
        if surreal_db is None:
            from extractor import surreal_db as _surreal_db

            surreal_db = _surreal_db
        remaining = surreal_db.count_documents_by_file_path([file_path]).get(file_path, 0)
        if remaining == 0:
            purge_document_blob(
                file_path, file_hash=file_hash, shared_references=0, storage=storage, log_prefix=log_prefix
            )
    except Exception:
        logger.warning("%s Post-delete orphan sweep failed for path %s.", log_prefix, file_path, exc_info=True)


def abort_inflight_for_delete(
    doc_uuid: str,
    doc_status: str | None,
    owner_id: str | None = None,
    *,
    document: DocumentRecord | None = None,
    surreal_db: Any = None,
    swallow_errors: bool = True,
    log_level: int = logging.WARNING,
    log_prefix: str = "[Delete]",
) -> None:
    """Cancel queued work for an in-flight document before its record is deleted.

    ``doc_status`` is the caller's already-resolved status; non-in-flight
    statuses return immediately. Abort failures are logged and swallowed by
    default so one bad abort cannot fail a batch or a sweep; callers that
    must fail closed pass ``swallow_errors=False`` and the cron sweep
    downgrades expected abort noise via ``log_level``.
    """
    from extractor.task_state import IN_FLIGHT_STATUSES

    if doc_status not in IN_FLIGHT_STATUSES:
        return
    try:
        from extractor.tasks.cloud_tasks import abort_inflight_document

        abort_inflight_document(doc_uuid, document, owner_id=owner_id, surreal_db=surreal_db)
    except Exception as exc:
        if not swallow_errors:
            raise
        logger.log(
            log_level,
            "%s Could not cancel in-flight document %s before deletion: %s",
            log_prefix,
            doc_uuid,
            exc,
        )


def delete_document_record(doc_uuid: str, *, doc: DocumentLike = None, surreal_db: Any = None) -> None:
    """Delete the Surreal document record, mirror-aware when ``doc`` is supplied.

    ``doc`` may be a SurrealDB-shaped mapping or ORM row; passing it selects
    ``delete_document_with_mirror`` so the Django mirror row is removed in
    the same best-effort leg. Omit it for record-only deletion when the
    caller performs mirror cleanup itself.
    """
    if surreal_db is None:
        from extractor import surreal_db as _surreal_db

        surreal_db = _surreal_db
    if doc is not None:
        surreal_db.delete_document_with_mirror(doc_uuid, doc)
    else:
        surreal_db.delete_document(doc_uuid)


def broadcast_document_deleted(doc_uuid: str, owner_id: Any = None, *, swallow_errors: bool = False) -> None:
    """Broadcast the DELETED status transition for a removed document."""
    from extractor.utils import broadcast_status_change

    try:
        broadcast_status_change(str(doc_uuid), "DELETED", owner_id=owner_id)
    except Exception:
        if not swallow_errors:
            raise
        logger.debug("[Delete] Failed to broadcast DELETED for %s", doc_uuid, exc_info=True)
