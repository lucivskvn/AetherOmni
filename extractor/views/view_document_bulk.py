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

from __future__ import annotations

import logging
import uuid
from typing import Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.views import View

import extractor.views.view_common as view_common
from extractor import surreal_db
from extractor.models import AuditAction, DocumentStatus
from extractor.request_utils import get_client_ip, is_staff_or_admin, is_superuser_only
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import (
    CANCEL_REQUESTED,
    IN_FLIGHT_STATUSES,
    PENDING_OPERATION,
    PROCESS_DOCUMENT_TASK,
    REEMBED_DOCUMENT_TASK,
)
from extractor.utils import broadcast_status_change

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)


class DocumentPurgeAllView(LoginRequiredMixin, UserPassesTestMixin, View):
    """
    Enables instant GDPR 'Right to be Forgotten' data minimization.
    Deletes all records and physically flushes matching files cleanly.
    """

    def test_func(self):
        return is_superuser_only(getattr(self.request, "user", None))

    @staticmethod
    def _delete_physical_files(raw_docs):
        """Delete the physical file on storage for each document record."""
        from django.core.files.storage import default_storage

        for doc in raw_docs:
            file_path = doc.get("file")
            if file_path:
                try:
                    if default_storage.exists(file_path):
                        default_storage.delete(file_path)
                except Exception as e:
                    logger.warning("[Purge All] Failed to delete file for %s: %s", doc.get("title"), e)
                    raise RuntimeError("Storage cleanup failed. Document records were retained for retry.") from e

    @staticmethod
    def _abort_inflight_docs(raw_docs):
        """Broadcast FAILED to any in-flight workers before wiping SurrealDB."""
        for doc in raw_docs:
            doc_uuid = view_common.extract_clean_doc_uuid(doc)
            if doc_uuid:
                _abort_inflight_processing(doc, doc_uuid, document=doc)

    def post(self, request: HttpRequest) -> HttpResponse:
        # The RESET confirmation is enforced server-side; the template gate is
        # only a UX affordance and cannot be trusted to protect a global wipe.
        if request.POST.get("confirm") != "RESET":
            messages.error(request, "Type RESET in the confirmation field to permanently wipe all data.")
            return redirect("dashboard")

        raw_docs = surreal_db.list_documents()
        ip = get_client_ip(request)

        try:
            self._abort_inflight_docs(raw_docs)
            self._delete_physical_files(raw_docs)
            surreal_db.purge_all()
            # purge_all preserves kv_cache; drop rag_search_cache entries so
            # cached answers cannot survive the reset (post_delete hooks no
            # longer run for the raw-deleted rows).
            surreal_db.kv_cache_delete_pattern(surreal_db.RAG_SEARCH_CACHE_PREFIX)
            try:
                from extractor.models import AuditLog, MonthlySpendLog, SourceDocument, UserMemory

                # Detach audit rows, then raw-delete: per-row delete() would
                # fire post_delete N times — N Surreal delete_document calls
                # after purge_all() already wiped them, plus N cache purges.
                AuditLog.objects.update(document=None)
                SourceDocument.objects.all()._raw_delete(using="default")
                UserMemory.objects.all().delete()
                if is_offline():
                    MonthlySpendLog.objects.all().delete()
            except Exception as sqlite_err:
                raise RuntimeError("Local record cleanup failed; purge requires retry.") from sqlite_err
        except Exception as exc:
            logger.exception("[Purge All] Reset could not be completed: %s", exc)
            messages.error(
                request,
                "Reset incomplete. Some files may already be removed; retry after resolving the storage or database error.",
            )
            return redirect("dashboard")

        view_common.record_view_audit(
            request,
            AuditAction.PURGE_ALL,
            f"Purged all documents and associated semantic memory vector embeddings. Count: {len(raw_docs)}.",
            ip=ip,
        )

        try:
            from django.core.files.storage import default_storage

            _dirs, files = default_storage.listdir("chunks")
            for f in files:
                default_storage.delete(f"chunks/{f}")
            logger.info("[Purge All] Cleaned all chunk JSON files from storage.")
        except Exception as storage_err:
            logger.warning("[Purge All] Failed to clean chunks folder: %s", storage_err)
            messages.warning(
                request,
                "Document reset completed, but backup chunk cleanup failed. Retry cleanup before claiming full erasure.",
            )
            return redirect("dashboard")

        messages.success(request, "Reset Memory Complete: Purged all documents and vector embeddings.")
        return redirect("dashboard")


def _enqueue_restarted_document(doc: dict, doc_uuid: str, cloud_tasks: Any, *, reembed_only: bool = False) -> None:

    task_name = REEMBED_DOCUMENT_TASK if reembed_only else PROCESS_DOCUMENT_TASK
    cloud_tasks.enqueue_document_task(task_name, doc, doc_uuid)
    broadcast_status_change(doc_uuid, DocumentStatus.PENDING, owner_id=doc.get("uploaded_by_id"))


def _restart_single_document(doc, request, cloud_tasks):
    doc_uuid = view_common.extract_clean_doc_uuid(doc)
    if not doc_uuid or not view_common.is_doc_owner_or_staff(request, doc):
        return False

    status = doc.get("status")
    retry_cnt = int(doc.get("retry_count") or 0)
    if status == DocumentStatus.FAILED and retry_cnt >= 3:
        return False
    if status not in [DocumentStatus.PENDING, DocumentStatus.FAILED, DocumentStatus.COMPLETED]:
        return False

    # A doc marked pending_operation="reembed" carries unsaved user edits in
    # refined_markdown; routing it through full re-extraction would silently
    # destroy them (AUD-355). Keep the marker and re-enqueue only the re-embed.
    pending_reembed = (doc.get(PENDING_OPERATION) or "") == "reembed"

    # Spend fields are intentionally not reset: cost_usd/tokens record
    # already-incurred spend and zeroing them would erase it from budget
    # accounting (AUD-311). The worker accumulates the new run's cost on top.
    # CAS on the non-active statuses admitted above so a doc that entered
    # processing between the read and this write is not clobbered (AUD-433).
    doc_ref = surreal_db.update_document_cas(
        doc_uuid,
        {
            "status": DocumentStatus.PENDING,
            PENDING_OPERATION: "reembed" if pending_reembed else "",
            "retry_count": retry_cnt + 1 if status == DocumentStatus.FAILED else retry_cnt,
            "error_message": "",
            CANCEL_REQUESTED: False,
            "updated_at": view_common.format_datetime(timezone.now()),
        },
        allowed_statuses=[DocumentStatus.PENDING, DocumentStatus.FAILED, DocumentStatus.COMPLETED],
        # A save that lands between the read and this write flips the doc to
        # PENDING with pending_operation="reembed"; matching only on status
        # would clobber that marker and queue full re-extraction over the
        # user's edits. Require the marker to be unchanged too.
        allowed_pending_operations=[doc.get(PENDING_OPERATION) or ""],
    )
    if doc_ref is None:
        return False

    _enqueue_restarted_document(doc, doc_uuid, cloud_tasks, reembed_only=pending_reembed)
    # Reprocessing may change refined content; drop cached answers derived
    # from the previous pipeline output for this document's owner.
    view_common.invalidate_doc_rag_caches(
        str(doc_uuid), doc.get("uploaded_by_id"), shared_corpus=bool(doc.get("is_public"))
    )
    doc_title = doc.get("title") or doc.get("original_filename") or doc_uuid
    view_common.record_view_audit(
        request,
        AuditAction.DOCUMENT_REQUEUED,
        f"User re-enqueued pipeline processing for document '{doc_title}'.",
    )
    return True


def _handle_bulk_restart(request, document_ids):

    from extractor.tasks import cloud_tasks

    restarted_count = 0
    failed_count = 0
    if is_offline():
        from extractor.surreal_db import model_to_dict

        docs = [model_to_dict(d) for d in _get_offline_docs_for_delete(request, document_ids)]
    else:
        clean_ids = [view_common.extract_clean_doc_uuid(i) for i in document_ids if i]
        docs = surreal_db.get_documents(clean_ids)

    for doc in docs:
        try:
            if _restart_single_document(doc, request, cloud_tasks):
                restarted_count += 1
        except Exception:
            # One enqueue/update failure must not abort the whole batch;
            # matches _handle_bulk_delete's per-document isolation.
            failed_count += 1
            logger.exception(
                "[Bulk Restart] Failed to restart document %s",
                view_common.extract_clean_doc_uuid(doc),
            )
    if restarted_count:
        messages.success(request, f"Successfully queued {restarted_count} tasks for reprocessing.")
    if failed_count:
        messages.warning(request, f"{failed_count} documents could not be re-enqueued.")


def _cleanup_file_storage(file_rel_path, shared_references: int, default_storage) -> None:
    if shared_references == 0:
        try:
            path_str = str(file_rel_path or "").strip()
            if path_str and default_storage.exists(path_str):
                default_storage.delete(path_str)
        except Exception as e:
            logger.warning("[Bulk Delete] Failed to physically delete file: %s", e)
            raise RuntimeError("Stored file could not be deleted. The document was retained; retry deletion.") from e


def _abort_inflight_processing(doc, doc_uuid, *, document=None) -> None:
    """Cancel queued work and broadcast FAILED for an in-flight document.

    Single abort contract for bulk delete and purge-all: ``doc`` may be an ORM
    row or mapping and supplies the status gate plus broadcast owner, while
    ``document`` is an optional mapping forwarded to ``abort_inflight_document``
    as the fetch fallback. Abort failures are logged and swallowed — the
    record is being destroyed either way and late worker writes are fenced on
    document existence, so one bad abort must not fail a batch or a RESET.
    """
    if view_common.doc_field(doc, "status") not in IN_FLIGHT_STATUSES:
        return
    try:
        from extractor.tasks.cloud_tasks import abort_inflight_document

        abort_inflight_document(
            doc_uuid,
            document,
            owner_id=view_common.doc_owner_id(doc),
            db=surreal_db,
        )
    except Exception as abort_err:
        logger.warning("Could not cancel in-flight document %s before deletion: %s", doc_uuid, abort_err)


def _delete_db_record(doc, doc_uuid) -> None:
    surreal_db.delete_document_with_mirror(doc, doc_uuid)


def _doc_storage_path(doc) -> str | None:
    """Normalize a document's stored blob path across ORM/Surreal shapes."""
    path = str(getattr(doc, "file", None) or "").strip()
    return path or None


def _sweep_bulk_orphaned_path(file_path, default_storage) -> None:
    """Re-count path references after the record delete; a concurrent same-path
    delete may have left the blob with zero referrers. Best-effort: the
    document record is already gone, so failures are logged, not raised."""
    try:
        if surreal_db.count_documents_by_file_path([file_path]).get(file_path, 0) == 0:
            _cleanup_file_storage(file_path, 0, default_storage)
    except Exception:
        logger.warning("[Bulk Delete] Post-delete orphan sweep failed for path %s.", file_path, exc_info=True)


def _delete_single_document(doc, path_ref_counts, request, default_storage, skipped_paths):
    file_path = _doc_storage_path(doc)
    orig_name = getattr(doc, "original_filename", "Unknown")
    doc_uuid = view_common.extract_clean_doc_uuid(doc)

    total_refs = path_ref_counts.get(file_path, 0)
    shared_references = max(0, total_refs - 1)

    _abort_inflight_processing(doc, doc_uuid)
    _cleanup_file_storage(file_path, shared_references, default_storage)

    if file_path in path_ref_counts:
        path_ref_counts[file_path] = shared_references

    _delete_db_record(doc, doc_uuid)

    # Physical delete was skipped while siblings still referenced the path;
    # record the candidate so _handle_bulk_delete can re-count once per path
    # after the batch — a concurrent same-path delete may have left the blob
    # with zero referrers (dedup clones share one storage path).
    if shared_references != 0 and file_path:
        skipped_paths.add(file_path)

    view_common.record_view_audit(
        request,
        AuditAction.DELETE,
        f"Bulk Deleted document '{orig_name}' (Title: {getattr(doc, 'title', orig_name)}). Shared references remaining: {shared_references}.",
    )

    if doc_uuid:
        broadcast_status_change(str(doc_uuid), "DELETED", owner_id=view_common.doc_owner_id(doc))


def _get_offline_docs_for_delete(request, document_ids):

    from extractor.models import SourceDocument

    int_ids = []
    uuid_strs = []
    for item in document_ids:
        try:
            int_ids.append(int(item))
            continue
        except ValueError, TypeError:
            pass
        clean_str = view_common.extract_clean_doc_uuid(item)
        if not clean_str:
            continue
        # Invalid UUID strings make the ORM raise ValidationError for the
        # whole IN clause — one bad selection must not 500 the bulk action.
        try:
            uuid_strs.append(str(uuid.UUID(clean_str)))
        except ValueError, TypeError, AttributeError:
            continue

    qs = SourceDocument.objects.filter(Q(id__in=int_ids) | Q(uuid__in=uuid_strs))
    if not is_staff_or_admin(request.user):
        qs = qs.filter(uploaded_by=request.user)
    return list(qs)


def _get_surreal_docs_for_delete(request, document_ids, users_map=None):
    clean_ids = [view_common.extract_clean_doc_uuid(i) for i in document_ids if i]
    raw_docs = surreal_db.get_documents(clean_ids)
    if users_map is None:
        user_ids = {d.get("uploaded_by_id") for d in raw_docs if d and d.get("uploaded_by_id")}
        users_map = view_common.build_users_map(user_ids, fallback_user=request.user)
    docs = []
    for raw_doc in raw_docs:
        if not view_common.is_doc_owner_or_staff(request, raw_doc):
            continue
        docs.append(view_common.wrap_surreal_doc(raw_doc, users_map))
    return docs


def _get_docs_for_delete(request, document_ids, users_map=None):

    if is_offline():
        return _get_offline_docs_for_delete(request, document_ids)
    return _get_surreal_docs_for_delete(request, document_ids, users_map=users_map)


def _get_path_ref_counts(file_paths):

    path_ref_counts = surreal_db.count_documents_by_file_path(list(file_paths)) if file_paths else {}
    for file_path in file_paths:
        if file_path not in path_ref_counts:
            path_ref_counts[file_path] = 0

    return path_ref_counts


def _handle_bulk_delete(request, document_ids):
    from django.core.files.storage import default_storage

    docs = _get_docs_for_delete(request, document_ids)
    file_paths = {_doc_storage_path(doc) for doc in docs}
    file_paths.discard(None)
    path_ref_counts = _get_path_ref_counts(file_paths)

    deleted_count = 0
    failed_count = 0
    skipped_paths: set[str] = set()
    for doc in docs:
        try:
            _delete_single_document(doc, path_ref_counts, request, default_storage, skipped_paths)
            deleted_count += 1
        except Exception as exc:
            failed_count += 1
            logger.exception(
                "[Bulk Delete] Failed to delete document %s: %s", view_common.extract_clean_doc_uuid(doc), exc
            )

    for file_path in skipped_paths:
        _sweep_bulk_orphaned_path(file_path, default_storage)

    if failed_count:
        messages.warning(request, f"Deleted {deleted_count} documents; {failed_count} could not be removed.")
    elif deleted_count:
        messages.success(request, f"Successfully deleted {deleted_count} documents from the repository.")
    else:
        messages.warning(request, "No selected documents could be deleted.")


class BulkDocumentActionView(LoginRequiredMixin, View):
    """
    Handles bulk operations (Delete or Reprocess/Restart) on selected documents.
    """

    def get(self, request):
        return redirect("dashboard")

    def post(self, request: HttpRequest) -> HttpResponse:
        action = request.POST.get("action")
        raw_ids = [d.strip() for d in request.POST.getlist("selected_documents") if d.strip()]
        document_ids = list(dict.fromkeys(raw_ids))[:100]
        if not document_ids:
            messages.error(request, "No documents selected.")
            return redirect("dashboard")
        actor_id = view_common.get_request_actor_id(request)
        if action == "restart":
            if view_common.is_budget_exceeded(request.user):
                messages.error(request, view_common.ERR_BUDGET_EXCEEDED)
                return redirect("dashboard")
            rl_key = f"bulk_restart:{actor_id}"
            if not view_common.enforce_distributed_rate_limit(rl_key, rl_key, max_requests=5, window_seconds=300):
                messages.error(request, view_common.ERR_RATE_LIMIT)
                return redirect("dashboard")
            _handle_bulk_restart(request, document_ids)
        elif action == "delete":
            rl_key = f"bulk_delete:{actor_id}"
            if not view_common.enforce_distributed_rate_limit(rl_key, rl_key, max_requests=5, window_seconds=300):
                messages.error(request, view_common.ERR_RATE_LIMIT)
                return redirect("dashboard")
            _handle_bulk_delete(request, document_ids)
        else:
            messages.error(request, "Invalid bulk action requested.")
        return redirect("dashboard")
