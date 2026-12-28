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

"""Bulk document restart and purge-all views."""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

import extractor.views.view_common as view_common
from extractor import surreal_db
from extractor.document_record import DocumentRecord
from extractor.documents import document_teardown
from extractor.documents.document_lifecycle import requeue_document_for_reprocessing
from extractor.documents.document_projection import DocumentLike, DocumentView
from extractor.log_security import logsafe
from extractor.models import AuditAction, DocumentStatus
from extractor.request_utils import get_client_ip, is_staff_or_admin, is_superuser_only
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import (
    PROCESS_DOCUMENT_TASK,
    REEMBED_DOCUMENT_TASK,
)
from extractor.utils import broadcast_status_change

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

_BULK_DELETE_LOG_PREFIX = "[Bulk Delete]"

if TYPE_CHECKING:
    from extractor.models import SourceDocument


class DocumentPurgeAllView(LoginRequiredMixin, UserPassesTestMixin, View):
    """
    Enables instant GDPR 'Right to be Forgotten' data minimization.
    Deletes all records and physically flushes matching files cleanly.
    """

    def test_func(self) -> bool:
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
                    logger.warning("[Purge All] Failed to delete file for %s: %s", logsafe(doc.get("title")), e)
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

        ip = get_client_ip(request)

        try:
            raw_docs = surreal_db.list_documents()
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
                # Actionable failure guidance: the user must retry before the
                # erasure claim is honest, so the card must survive until they
                # read it — not evaporate on the passive-dismissal clock
                # (CodeRabbit on #598).
                extra_tags="persistent",
            )
            return redirect("dashboard")

        messages.success(request, "Reset Memory Complete: Purged all documents and vector embeddings.")
        return redirect("dashboard")


def _enqueue_restarted_document(
    doc: DocumentRecord,
    doc_uuid: str,
    cloud_tasks: Any,
    *,
    reembed_only: bool = False,
    task_identity: str | None = None,
) -> None:

    task_name = REEMBED_DOCUMENT_TASK if reembed_only else PROCESS_DOCUMENT_TASK
    cloud_tasks.enqueue_document_task(
        task_name, offline_doc=doc, surreal_uuid=doc_uuid, preassigned_task_name=task_identity
    )
    broadcast_status_change(doc_uuid, DocumentStatus.PENDING, owner_id=doc.get("uploaded_by_id"))


def _restart_single_document(doc: DocumentRecord, request: HttpRequest, cloud_tasks: Any) -> bool:
    doc_uuid = view_common.extract_clean_doc_uuid(doc)
    if not doc_uuid or not view_common.request_is_doc_owner_or_staff(request, doc):
        return False

    status = doc.get("status")
    retry_cnt = int(doc.get("retry_count") or 0)
    if status == DocumentStatus.FAILED and retry_cnt >= 3:
        return False
    # PENDING is excluded for parity with the single-retry gate (round-11 T5):
    # a still-queued document is live work the reaper already recovers when its
    # delivery is genuinely lost — a second enqueue only mints a doomed
    # duplicate delivery and resets retry_count on a row that consumed no
    # attempt.
    if status not in [DocumentStatus.FAILED, DocumentStatus.COMPLETED]:
        return False

    # The CAS write, pending-reembed preservation, and retry-count policy
    # live in document_lifecycle so this path cannot diverge from the single
    # retry view (AUD-355/AUD-433). Spend fields are not reset (AUD-311);
    # retry_count resets on a manual restart and increments on FAILED retry.
    is_restart = status == DocumentStatus.COMPLETED
    # Mint before the CAS so the identity rotates atomically with the status
    # flip — the interleaving that stranded documents mid-pipeline (P2-3).
    task_identity = cloud_tasks.mint_document_task_identity()
    outcome = requeue_document_for_reprocessing(
        doc_uuid, doc, retry_count=retry_cnt, is_restart=is_restart, new_cloud_task_name=task_identity
    )
    if outcome is None:
        return False

    _enqueue_restarted_document(
        doc, doc_uuid, cloud_tasks, reembed_only=outcome.reembed_only, task_identity=task_identity
    )
    # Reprocessing may change refined content; drop cached answers derived
    # from the previous pipeline output for this document's owner.
    view_common.invalidate_doc_rag_caches(str(doc_uuid))
    doc_title = doc.get("title") or doc.get("original_filename") or doc_uuid
    view_common.record_view_audit(
        request,
        AuditAction.DOCUMENT_REQUEUED,
        f"User re-enqueued pipeline processing for document '{doc_title}'.",
    )
    return True


def _canon_document_identity(text: str) -> str:
    """Canonicalize one document identity the way split_document_ids does.

    UUID-parseable values (including undashed 32-hex spellings) normalize to
    dashed lowercase form, integer-lookalikes drop leading zeros, everything
    else keeps its cleaned spelling. Without this a selection of "05" or
    undashed hex counts as unresolved against the very row it resolved to
    (CodeRabbit PRRT_kwDOTRHqtc7H57EH)."""
    uuid_strs, int_ids, unparsed = view_common.split_document_ids([text])
    if uuid_strs:
        return uuid_strs[0]
    if int_ids:
        return str(int_ids[0])
    return unparsed[0] if unparsed else text


def _resolved_document_keys(docs: Collection) -> set[str]:
    """Build the canonical identity-key set a fetched document collection answers to."""
    resolved_keys: set[str] = set()
    for doc in docs:
        uuid_text = view_common.extract_clean_doc_uuid(doc)
        if uuid_text:
            resolved_keys.add(_canon_document_identity(uuid_text))
        raw_id = doc.get("id") if isinstance(doc, dict) else getattr(doc, "id", None)
        if raw_id is not None:
            # Normalize through the same cleaner so a ``documents:``-prefixed
            # surreal record id and an offline integer pk both land in the
            # same key shape the selection side produces.
            resolved_keys.add(_canon_document_identity(view_common.extract_clean_doc_uuid(str(raw_id))))
    return resolved_keys


def _count_unresolved_selections(document_ids: list[str], docs: Collection) -> int:
    """Count distinct selected document identities that resolved to nothing.

    Raw-string dedupe misses equivalent forms of the same row — ``UUID`` and
    ``documents:UUID`` survive as separate entries, and offline an integer id
    plus the same row's uuid do too — so naive ``len(ids) - len(docs)``
    subtraction reports a failure on selections that fully succeeded
    (CodeRabbit PRRT_kwDOTRHqtc7H1GdI)."""
    resolved_keys = _resolved_document_keys(docs)
    seen: set[str] = set()
    unresolved = 0
    for raw in document_ids:
        if not raw:
            continue
        key = _canon_document_identity(view_common.extract_clean_doc_uuid(raw) or str(raw).strip())
        if key in seen:
            continue
        seen.add(key)
        if key not in resolved_keys:
            unresolved += 1
    return unresolved


def _handle_bulk_restart(request: HttpRequest, document_ids: list[str]) -> None:

    import extractor.tasks.cloud_tasks as cloud_tasks

    restarted_count = 0
    failed_count = 0
    if is_offline():
        from extractor.surreal_db import model_to_dict

        docs = [model_to_dict(d) for d in _get_offline_docs_for_bulk(request, document_ids)]
    else:
        clean_ids = [view_common.extract_clean_doc_uuid(i) for i in document_ids if i]
        docs = surreal_db.get_documents(clean_ids)

    # Requested ids that resolved to no processable document — nonexistent,
    # or excluded by the owner-or-staff scope filter — are silent no-ops
    # unless they surface in the failure tally: the user selected them and
    # the feedback must reflect the partial/no-op outcome (AUD-H3).
    failed_count += _count_unresolved_selections(document_ids, docs)
    for doc in docs:
        try:
            if _restart_single_document(doc, request, cloud_tasks):
                restarted_count += 1
            else:
                # Authorization rejections, in-flight statuses, and exhausted
                # retry caps all return False — every one is a document the
                # user selected that did not re-enqueue, and silence here was
                # the zero-feedback no-op the audit flagged.
                failed_count += 1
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


def _abort_inflight_processing(
    doc: DocumentLike, doc_uuid: str | None, *, document: DocumentRecord | None = None
) -> None:
    """Cancel queued work and broadcast FAILED for an in-flight document.

    Single abort contract for bulk delete and purge-all: ``doc`` may be an ORM
    row or mapping and supplies the status gate plus broadcast owner, while
    ``document`` is an optional record forwarded to ``abort_inflight_document``
    as the fetch fallback. Abort failures are logged and swallowed — the
    record is being destroyed either way and late worker writes are fenced on
    document existence, so one bad abort must not fail a batch or a RESET.
    """
    if not doc_uuid:
        return
    document_teardown.abort_inflight_for_delete(
        doc_uuid,
        view_common.doc_field(doc, "status"),
        owner_id=view_common.doc_owner_id(doc),
        document=document,
        log_prefix=_BULK_DELETE_LOG_PREFIX,
    )


def _doc_storage_path(doc: DocumentLike) -> str | None:
    """Normalize a document's stored blob path across ORM/Surreal shapes."""
    path = str(getattr(doc, "file", None) or "").strip()
    return path or None


def _delete_single_document(
    doc: DocumentLike,
    path_ref_counts: dict[str, int],
    request: HttpRequest,
    default_storage: Any,
    skipped_paths: set[str],
) -> None:
    file_path = _doc_storage_path(doc)
    orig_name = getattr(doc, "original_filename", "Unknown")
    doc_uuid = view_common.extract_clean_doc_uuid(doc)

    total_refs = path_ref_counts.get(file_path, 0) if file_path is not None else 0
    shared_references = document_teardown.shared_references(total_refs)

    _abort_inflight_processing(doc, doc_uuid)
    if not document_teardown.purge_document_blob(
        file_path or "",
        shared_references=shared_references,
        storage=default_storage,
        log_prefix=_BULK_DELETE_LOG_PREFIX,
    ):
        raise RuntimeError("Stored file could not be deleted. The document was retained; retry deletion.")

    if file_path in path_ref_counts:
        path_ref_counts[file_path] = shared_references

    document_teardown.delete_document_record(doc_uuid, doc=doc)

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
        document_teardown.broadcast_document_deleted(doc_uuid, owner_id=view_common.doc_owner_id(doc))


def _get_offline_docs_for_bulk(request: HttpRequest, document_ids: list[str]) -> list[SourceDocument]:

    from extractor.models import SourceDocument

    # Invalid UUID strings make the ORM raise ValidationError for the whole
    # IN clause — split_document_ids drops them so one bad selection cannot
    # 500 the bulk action.
    uuid_strs, int_ids, _unparsed = view_common.split_document_ids(document_ids)

    qs = SourceDocument.objects.filter(Q(id__in=int_ids) | Q(uuid__in=uuid_strs))
    if not is_staff_or_admin(request.user):
        qs = qs.filter(uploaded_by=request.user)
    return list(qs)


def _get_surreal_docs_for_bulk(
    request: HttpRequest, document_ids: list[str], users_map: dict[str, Any] | None = None
) -> list[SourceDocument | DocumentView]:
    clean_ids = [view_common.extract_clean_doc_uuid(i) for i in document_ids if i]
    raw_docs = surreal_db.get_documents(clean_ids)
    if users_map is None:
        user_ids = {d.get("uploaded_by_id") for d in raw_docs if d and d.get("uploaded_by_id")}
        users_map = view_common.build_users_map(user_ids, fallback_user=request.user)
    docs = []
    for raw_doc in raw_docs:
        if not view_common.request_is_doc_owner_or_staff(request, raw_doc):
            continue
        wrapped = view_common.wrap_surreal_doc(raw_doc, users_map)
        if wrapped is not None:
            docs.append(wrapped)
    return docs


def _get_docs_for_bulk(
    request: HttpRequest, document_ids: list[str], users_map: dict[str, Any] | None = None
) -> Sequence[SourceDocument | DocumentView]:

    if is_offline():
        return _get_offline_docs_for_bulk(request, document_ids)
    return _get_surreal_docs_for_bulk(request, document_ids, users_map=users_map)


def _get_path_ref_counts(file_paths: Collection[str]) -> dict[str, int]:

    path_ref_counts = surreal_db.count_documents_by_file_path(list(file_paths)) if file_paths else {}
    for file_path in file_paths:
        if file_path not in path_ref_counts:
            path_ref_counts[file_path] = 0

    return path_ref_counts


def _handle_bulk_delete(request: HttpRequest, document_ids: list[str]) -> None:
    from django.core.files.storage import default_storage

    docs = _get_docs_for_bulk(request, document_ids)
    file_paths = {path for doc in docs if (path := _doc_storage_path(doc)) is not None}
    path_ref_counts = _get_path_ref_counts(file_paths)

    deleted_count = 0
    # The doc fetch re-checks ownership per document: non-owned (and
    # nonexistent) selections never reach the loop below. Counting them as
    # failures keeps bulk delete consistent with bulk restart — a partial
    # selection must read as a partial outcome, not a full success (AUD-H3).
    failed_count = _count_unresolved_selections(document_ids, docs)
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
        document_teardown.sweep_orphaned_blob(file_path, storage=default_storage, log_prefix=_BULK_DELETE_LOG_PREFIX)

    if failed_count:
        messages.warning(request, f"Deleted {deleted_count} documents; {failed_count} could not be removed.")
    elif deleted_count:
        messages.success(request, f"Successfully deleted {deleted_count} documents from the repository.")
    else:
        messages.warning(request, "No selected documents could be deleted.")


@method_decorator(never_cache, name="dispatch")
class BulkDocumentActionView(LoginRequiredMixin, View):
    """
    Handles bulk operations (Delete or Reprocess/Restart) on selected documents.
    """

    def get(self, request: HttpRequest) -> HttpResponse:
        return redirect("dashboard")

    def post(self, request: HttpRequest) -> HttpResponse:
        action = request.POST.get("action")
        raw_ids = [d.strip() for d in request.POST.getlist("selected_documents") if d.strip()]
        deduped_ids = list(dict.fromkeys(raw_ids))
        if len(deduped_ids) > 100:
            # Reject rather than truncate, matching the export posture: silent
            # truncation on a destructive action reports a partial mutation as
            # a full success — the user believes the whole selection was
            # processed when a tail slice was silently dropped.
            messages.error(request, "Too many documents selected (maximum 100). Narrow the selection and retry.")
            return redirect("dashboard")
        document_ids = deduped_ids
        if not document_ids:
            messages.error(request, "No documents selected.")
            return redirect("dashboard")
        actor_id = view_common.get_request_actor_id(request)
        if action == "restart":
            if view_common.is_budget_exceeded(request.user):
                messages.error(request, view_common.ERR_BUDGET_EXCEEDED)
                return redirect("dashboard")
            rl_key = f"bulk_restart:{actor_id}"
            if not view_common.consume_distributed_rate_limit_slot(
                surreal_key=rl_key, cache_key=rl_key, max_requests=5, window_seconds=300
            ):
                messages.error(request, view_common.ERR_RATE_LIMIT)
                return redirect("dashboard")
            try:
                _handle_bulk_restart(request, document_ids)
            except RuntimeError:
                logger.warning("[Bulk Restart] Knowledge store unreachable; returning outage copy.")
                messages.error(request, view_common.ERR_SERVICE_UNAVAILABLE)
        elif action == "delete":
            rl_key = f"bulk_delete:{actor_id}"
            if not view_common.consume_distributed_rate_limit_slot(
                surreal_key=rl_key, cache_key=rl_key, max_requests=5, window_seconds=300
            ):
                messages.error(request, view_common.ERR_RATE_LIMIT)
                return redirect("dashboard")
            try:
                _handle_bulk_delete(request, document_ids)
            except RuntimeError:
                logger.warning("[Bulk Delete] Knowledge store unreachable; returning outage copy.")
                messages.error(request, view_common.ERR_SERVICE_UNAVAILABLE)
        else:
            messages.error(request, "Invalid bulk action requested.")
        return redirect("dashboard")
