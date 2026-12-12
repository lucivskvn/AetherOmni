from __future__ import annotations

import logging
import uuid
from typing import Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

import extractor.views.view_common as view_common
from extractor import surreal_db
from extractor.currency import format_localized_cost, get_locale_currency_details
from extractor.models import AuditAction, DocumentStatus
from extractor.request_utils import APPLICATION_JSON, get_client_ip, is_staff_or_admin, is_superuser_only
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import (
    CANCEL_REQUESTED,
    IN_FLIGHT_STATUSES,
    PENDING_OPERATION,
    PROCESS_DOCUMENT_TASK,
    REEMBED_DOCUMENT_TASK,
)
from extractor.utils import HEADER_X_REQUESTED_WITH, VALUE_XML_HTTP_REQUEST, broadcast_status_change

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

CANCEL_PERM_DENIED_MSG = "Permission denied to cancel this document."
DOCUMENT_DELETE_FAILURE_MSG = "Document deletion could not be completed. Please try again later."
DOCUMENT_CANCEL_FAILURE_MSG = "Document processing could not be stopped. Please try again later."


@method_decorator(never_cache, name="dispatch")
class DocumentDetailView(LoginRequiredMixin, View):
    """
    Renders details for a single document, incorporating a dual-screen Markdown Split-Editor
    and interactive Q&A dataset panels.
    """

    def get(self, request, doc_uuid):
        if not doc_uuid or len(str(doc_uuid)) > 128:
            from django.http import Http404

            raise Http404(view_common.DOCUMENT_NOT_FOUND_MSG)

        try:
            raw_doc, doc, is_authorized, _ = view_common.get_authorized_wrapped_doc(
                request, doc_uuid, allow_unowned=True
            )
        except RuntimeError:
            logger.warning("[Detail View] Knowledge store unreachable for doc %s; rendering 503 page.", doc_uuid)
            return render(request, "extractor/service_unavailable.html", status=503)
        if not raw_doc:
            from django.http import Http404

            raise Http404(view_common.DOCUMENT_NOT_FOUND_MSG)

        if not is_authorized:
            messages.error(request, "Permission denied to view this document.")
            return redirect("dashboard")

        currency_details = get_locale_currency_details(request)

        # Render markdown to HTML for presentation (sanitized via Bleach inside render_markdown_to_html)
        rendered_raw = view_common.render_sanitized_markdown(doc.raw_markdown) if doc.raw_markdown else ""
        rendered_refined = view_common.render_sanitized_markdown(doc.refined_markdown) if doc.refined_markdown else ""

        # Live cost localization formatting
        formatted_cost = format_localized_cost(doc.cost_usd, currency_details)

        parsed_yaml = {}
        if doc.yaml_metadata:
            try:
                import yaml

                from extractor.tasks.tasks_parsing import sanitise_yaml_block

                try:
                    meta_raw = yaml.safe_load(doc.yaml_metadata)
                except yaml.YAMLError:
                    meta_raw = yaml.safe_load(sanitise_yaml_block(doc.yaml_metadata))
                if isinstance(meta_raw, dict):
                    parsed_yaml = {str(k).strip().lower(): v for k, v in meta_raw.items()}
                    parsed_yaml["source_link"] = view_common.safe_metadata_source_link(parsed_yaml.get("source_link"))
            except Exception as e:
                logger.debug("[Detail View] Failed to parse document YAML metadata: %s", e)

        context = {
            "document": doc,
            "rendered_raw": rendered_raw,
            "rendered_refined": rendered_refined,
            "formatted_cost": formatted_cost,
            "currency_details": currency_details,
            "parsed_yaml": parsed_yaml,
        }
        return render(request, "extractor/document_detail.html", context)


def _build_document_save_payload(request, sanitized_markdown: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "refined_markdown": sanitized_markdown,
        "status": DocumentStatus.PENDING,
        # Marks the pending state as awaiting re-embed (not full pipeline) so
        # the stale-task reaper re-enqueues the right task type if the
        # reembed delivery is lost (AUD-318).
        PENDING_OPERATION: "reembed",
        CANCEL_REQUESTED: False,
    }
    field_limits = {
        "title": 255,
        "author": 255,
        "language": 50,
        "publisher": 255,
        "publication_year": 20,
        "license_type": 100,
        "doi": 100,
    }
    for field, max_len in field_limits.items():
        val = request.POST.get(field)
        if val is not None:
            payload[field] = val.strip()[:max_len]
    return payload


class DocumentSaveView(LoginRequiredMixin, View):
    """
    Saves edited Markdown text straight from the split pane editor
    and refreshes the physical file back to storage.
    """

    def post(self, request, doc_uuid):
        if not doc_uuid or len(str(doc_uuid)) > 128:
            messages.error(request, view_common.DOCUMENT_NOT_FOUND_MSG)
            return redirect("dashboard")

        raw_doc, _doc, is_authorized, users_map = view_common.get_authorized_wrapped_doc(request, doc_uuid)
        if not raw_doc:
            messages.error(request, view_common.DOCUMENT_NOT_FOUND_MSG)
            return redirect("dashboard")

        if not is_authorized:
            messages.error(request, "Permission denied to modify this document.")
            return redirect("dashboard")

        doc_status = raw_doc.get("status") if isinstance(raw_doc, dict) else getattr(raw_doc, "status", "")
        if doc_status in IN_FLIGHT_STATUSES:
            messages.error(
                request,
                "Document is currently being processed. Stop processing or wait for completion before editing.",
            )
            return redirect(view_common.ROUTE_DOCUMENT_DETAIL, doc_uuid=doc_uuid)

        new_markdown = request.POST.get("refined_markdown", "")
        if len(new_markdown) > 5 * 1024 * 1024:
            messages.error(request, "Edited markdown exceeds maximum 5MB size limit.")
            return redirect(view_common.ROUTE_DOCUMENT_DETAIL, doc_uuid=doc_uuid)

        # Every save enqueues a re-embed Cloud Task; bound save frequency so
        # repeated edits cannot flood the queue with embedding spend.
        save_rl_key = f"doc_save:{view_common.get_request_actor_id(request)}"
        if not view_common.enforce_distributed_rate_limit(save_rl_key, save_rl_key, max_requests=30, window_seconds=60):
            messages.error(request, view_common.ERR_RATE_LIMIT)
            return redirect(view_common.ROUTE_DOCUMENT_DETAIL, doc_uuid=doc_uuid)

        # Strip control null bytes and normalize unicode without destroying raw Markdown link/comparison syntax
        cleaned_markdown = new_markdown.replace("\x00", "").strip()
        payload = _build_document_save_payload(request, cleaned_markdown)

        # CAS on terminal states: a concurrent retry/restart could move the
        # document back into an active status between the read above and this
        # write; an unconditional update would clobber it back to PENDING and
        # overwrite in-flight pipeline output (AUD-433).
        doc_ref = surreal_db.update_document_cas(
            doc_uuid, payload, allowed_statuses=[DocumentStatus.COMPLETED, DocumentStatus.FAILED]
        )
        if doc_ref is None:
            # raw_doc is a pre-write snapshot; a stop/restart landing between
            # the read and the rejected CAS would leave its cancel flag stale.
            current_doc = surreal_db.get_document(doc_uuid) or {}
            if current_doc.get(CANCEL_REQUESTED):
                messages.error(
                    request,
                    "This document was stopped and cannot be edited. Retry processing first.",
                )
            else:
                messages.error(
                    request,
                    "Document state changed while saving (it may be processing now). Please retry.",
                )
            return redirect(view_common.ROUTE_DOCUMENT_DETAIL, doc_uuid=doc_uuid)
        doc_wrapped = view_common.wrap_surreal_doc(doc_ref, users_map)
        _finalize_document_save(request, doc_uuid, doc_wrapped)
        return redirect(view_common.ROUTE_DOCUMENT_DETAIL, doc_uuid=doc_uuid)


def _finalize_document_save(request, doc_uuid, doc_wrapped) -> None:
    """Invalidate caches, enqueue the re-embed, broadcast, audit, and confirm a save."""

    from extractor.tasks import cloud_tasks

    # Invalidate cached RAG answers derived from the pre-edit content.
    view_common.invalidate_doc_rag_caches(str(doc_uuid), view_common.get_request_actor_id(request))

    # Re-embed after edit to keep SurrealDB HNSW memory in sync with editor changes
    cloud_tasks.enqueue_document_task(REEMBED_DOCUMENT_TASK, doc_wrapped, doc_uuid)
    broadcast_status_change(str(doc_uuid), DocumentStatus.PENDING, owner_id=view_common.doc_owner_id(doc_wrapped))

    # Audit only after the re-embed enqueue succeeds; otherwise the audit
    # row would claim "re-indexing queued" for a save whose enqueue failed.
    view_common.record_view_audit(
        request,
        AuditAction.DOCUMENT_EDITED,
        f"Document '{doc_wrapped.original_filename}' content modified and re-embedding queued.",
        document=doc_wrapped,
    )

    messages.success(request, "Changes saved and re-indexing queued successfully!")


class DocumentDeleteView(LoginRequiredMixin, View):
    """
    Reference-counted document deletion.
    If multiple DB entries point to the same content address (SHA-256),
    the GCS file is preserved. Otherwise, it is deleted cleanly.
    """

    def _count_shared_references(self, doc_uuid, file_path):
        # Refcount is keyed on the storage path, not the content hash:
        # identical uploads by different tenants occupy distinct blobs, so a
        # hash-wide count would pin files no surviving document references.
        if not file_path:
            return 0
        return surreal_db.count_documents_with_path_excluding(file_path, str(doc_uuid))

    @staticmethod
    def _purge_physical_file(file_rel_path: str, file_hash: str, shared_references: int) -> None:
        if shared_references != 0:
            logger.info(
                "[De-duplication Delete] Preserved file hash %s (Shared with %s entries).", file_hash, shared_references
            )
            return
        try:
            from django.core.files.storage import default_storage

            path_str = str(file_rel_path or "").strip()
            if path_str and default_storage.exists(path_str):
                default_storage.delete(path_str)
            logger.info("[De-duplication Delete] Purged file hash %s physically.", file_hash)
        except Exception as e:
            logger.warning("[De-duplication Delete] Failed to physically delete file for hash %s: %s", file_hash, e)
            raise RuntimeError("Stored file could not be deleted. The document was retained; retry deletion.") from e

    @staticmethod
    def _purge_orphaned_file_if_unreferenced(file_rel_path: str, file_hash: str) -> None:
        """Best-effort sweep for the shared-path delete race.

        The reference count is taken before the record delete, so a concurrent
        delete of another document sharing this storage path can leave the
        blob with zero referrers after both rows are gone. Re-count now that
        our row is deleted and remove the file only when nothing references
        it. Runs after the record delete, so failures are logged rather than
        failing the already-completed delete.
        """
        try:
            remaining = surreal_db.count_documents_by_file_path([file_rel_path]).get(file_rel_path, 0)
            if remaining == 0:
                DocumentDeleteView._purge_physical_file(file_rel_path, file_hash, 0)
        except Exception:
            logger.warning(
                "[De-duplication Delete] Post-delete orphan sweep failed for hash %s.", file_hash, exc_info=True
            )

    @staticmethod
    def _abort_active_processing(doc, doc_uuid) -> None:
        if getattr(doc, "status", None) not in IN_FLIGHT_STATUSES:
            return
        from extractor.tasks.cloud_tasks import cancel_document_task

        cancel_document_task(doc_uuid, surreal_db.get_document(doc_uuid) or {})
        broadcast_status_change(str(doc_uuid), DocumentStatus.FAILED, owner_id=view_common.doc_owner_id(doc))

    def post(self, request, doc_uuid):
        is_ajax = (
            request.headers.get(HEADER_X_REQUESTED_WITH) == VALUE_XML_HTTP_REQUEST
            or request.headers.get("accept") == APPLICATION_JSON
        )
        raw_doc, doc, is_authorized, _ = view_common.get_authorized_wrapped_doc(request, doc_uuid)
        if not raw_doc:
            if is_ajax:
                return JsonResponse({"error": view_common.DOCUMENT_NOT_FOUND_MSG}, status=404)
            messages.error(request, view_common.DOCUMENT_NOT_FOUND_MSG)
            return redirect("dashboard")

        if not is_authorized:
            if is_ajax:
                return JsonResponse({"error": "Permission denied to delete this document."}, status=403)
            messages.error(request, "Permission denied to delete this document.")
            return redirect("dashboard")

        file_hash = doc.file_hash
        orig_name = doc.original_filename
        file_path = str(raw_doc.get("file") or "").strip()
        shared_references = self._count_shared_references(doc_uuid, file_path)

        try:
            self._abort_active_processing(doc, doc_uuid)
            self._purge_physical_file(file_path, file_hash, shared_references)
        except RuntimeError:
            logger.exception("Document deletion failed for %s", doc_uuid)
            if is_ajax:
                return JsonResponse({"error": DOCUMENT_DELETE_FAILURE_MSG}, status=503)
            messages.error(request, DOCUMENT_DELETE_FAILURE_MSG)
            return redirect("dashboard")
        try:
            surreal_db.delete_document(doc_uuid)
        except Exception:
            logger.exception("SurrealDB record deletion failed for %s", doc_uuid)
            if is_ajax:
                return JsonResponse({"error": DOCUMENT_DELETE_FAILURE_MSG}, status=503)
            messages.error(request, DOCUMENT_DELETE_FAILURE_MSG)
            return redirect("dashboard")

        response = self._post_delete_cleanup(
            request, doc_uuid, doc, raw_doc, file_hash, file_path, shared_references, is_ajax, orig_name
        )
        return response or redirect("dashboard")

    def _post_delete_cleanup(
        self, request, doc_uuid, doc, raw_doc, file_hash, file_path, shared_references, is_ajax, orig_name
    ):
        """Audit, mirror cleanup, orphan sweep, and broadcast after the record delete."""
        view_common.record_view_audit(
            request,
            AuditAction.DELETE,
            f"Deleted document '{orig_name}' (Title: {doc.title}). Shared references remaining: {shared_references}.",
            ip=get_client_ip(request),
        )

        try:
            from extractor.models import SourceDocument

            SourceDocument.objects.filter(uuid=doc_uuid).delete()
        except Exception as sqlite_cleanup_err:
            logger.warning("[Delete] SQLite cleanup for doc_uuid=%s skipped: %s", doc_uuid, sqlite_cleanup_err)

        if shared_references != 0:
            self._purge_orphaned_file_if_unreferenced(file_path, file_hash)

        broadcast_status_change(str(doc_uuid), "DELETED", owner_id=raw_doc.get("uploaded_by_id"))

        if is_ajax:
            return JsonResponse({"status": "success", "message": f"Document '{orig_name}' deleted successfully."})

        messages.success(request, f"Document '{orig_name}' deleted successfully.")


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
        _IN_FLIGHT = set(IN_FLIGHT_STATUSES)
        for doc in raw_docs:
            if doc.get("status", "") not in _IN_FLIGHT:
                continue
            doc_uuid = doc.get("doc_uuid") or doc.get("id")
            if not doc_uuid:
                continue
            from extractor.tasks.cloud_tasks import abort_inflight_document

            abort_inflight_document(doc_uuid, doc, owner_id=doc.get("uploaded_by_id"))

    def post(self, request):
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
    if not doc_uuid or not view_common.is_doc_owner_or_staff(doc, request):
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
    view_common.invalidate_doc_rag_caches(str(doc_uuid), doc.get("uploaded_by_id"))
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


def _abort_inflight_processing(doc, doc_uuid) -> None:
    if getattr(doc, "status", None) in IN_FLIGHT_STATUSES:
        try:
            from extractor.tasks.cloud_tasks import abort_inflight_document

            abort_inflight_document(doc_uuid, owner_id=view_common.doc_owner_id(doc), db=surreal_db)
        except Exception as abort_err:
            logger.debug("[Bulk Delete] Could not cancel in-flight doc %s: %s", doc_uuid, abort_err)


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
        if not view_common.is_doc_owner_or_staff(raw_doc, request):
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

    def post(self, request):
        action = request.POST.get("action")
        raw_ids = [d.strip() for d in request.POST.getlist("selected_documents") if d.strip()]
        document_ids = list(dict.fromkeys(raw_ids))[:100]
        if not document_ids:
            messages.error(request, "No documents selected.")
            return redirect("dashboard")
        if action == "restart":
            actor_id = view_common.get_request_actor_id(request)
            if view_common.is_budget_exceeded(request.user):
                messages.error(request, view_common.ERR_BUDGET_EXCEEDED)
                return redirect("dashboard")
            rl_key = f"bulk_restart:{actor_id}"
            if not view_common.enforce_distributed_rate_limit(rl_key, rl_key, max_requests=5, window_seconds=300):
                messages.error(request, view_common.ERR_RATE_LIMIT)
                return redirect("dashboard")
            _handle_bulk_restart(request, document_ids)
        elif action == "delete":
            _handle_bulk_delete(request, document_ids)
        else:
            messages.error(request, "Invalid bulk action requested.")
        return redirect("dashboard")


class DocumentRetryView(LoginRequiredMixin, View):
    """
    Resets the document status, costs, and token spent metrics,
    and re-queues the process_document_task background job.

    Response contract:
    - AJAX/JSON requests (detected via X-Requested-With: XMLHttpRequest or
      Accept: application/json headers) receive a JsonResponse.
    - Standard form POST requests receive a HTTP redirect to the dashboard view.
    """

    def _handle_retry_status_limits(self, doc):
        # Refuse to re-queue a document that is actively in mid-flight (EXTRACTING, REFINING, EMBEDDING)
        # to prevent two concurrent workers on the same document from racing.
        _ACTIVE_PROCESSING = {DocumentStatus.EXTRACTING, DocumentStatus.REFINING, DocumentStatus.EMBEDDING}
        if doc.status in _ACTIVE_PROCESSING:
            return "Document is currently being processed. Stop it first before retrying.", 409

        is_restart = doc.status in [DocumentStatus.COMPLETED, DocumentStatus.PENDING]
        retry_cnt = doc.retry_count

        if not is_restart and retry_cnt >= 3:
            return "Maximum retry limit of 3 exceeded for this document.", 400

        return None, None

    def _requeue_document_task(self, doc_wrapped, doc_uuid, request, *, reembed_only: bool = False):
        from extractor.tasks import cloud_tasks

        task_name = REEMBED_DOCUMENT_TASK if reembed_only else PROCESS_DOCUMENT_TASK
        cloud_tasks.enqueue_document_task(task_name, doc_wrapped, str(doc_uuid))
        view_common.record_view_audit(
            request,
            AuditAction.DOCUMENT_REQUEUED,
            f"User re-enqueued pipeline processing for document '{doc_wrapped.title or doc_wrapped.original_filename}'.",
            document=doc_wrapped,
        )

        # Reprocessing may produce different refined content; drop cached
        # answers derived from the previous pipeline output.
        view_common.invalidate_doc_rag_caches(
            str(doc_uuid),
            getattr(doc_wrapped, "uploaded_by_id", None) or view_common.get_request_actor_id(request),
        )

    @staticmethod
    def _requeue_spend_gate(request, is_ajax):
        """Budget + rate-limit gate for re-enqueueing the full pipeline."""
        actor_id = view_common.get_request_actor_id(request)
        if view_common.is_budget_exceeded(request.user):
            if is_ajax:
                return JsonResponse({"error": view_common.ERR_BUDGET_EXCEEDED}, status=402)
            messages.error(request, view_common.ERR_BUDGET_EXCEEDED)
            return redirect("dashboard")
        rl_key = f"doc_retry:{actor_id}"
        if not view_common.enforce_distributed_rate_limit(rl_key, rl_key, max_requests=10, window_seconds=300):
            if is_ajax:
                return JsonResponse({"error": view_common.ERR_RATE_LIMIT}, status=429)
            messages.error(request, view_common.ERR_RATE_LIMIT)
            return redirect("dashboard")
        return None

    def post(self, request, doc_uuid):
        is_ajax = (
            request.headers.get(HEADER_X_REQUESTED_WITH) == VALUE_XML_HTTP_REQUEST
            or request.headers.get("accept") == APPLICATION_JSON
        )

        raw_doc, doc, is_authorized, users_map = view_common.get_authorized_wrapped_doc(request, doc_uuid)
        if not raw_doc:
            if is_ajax:
                return JsonResponse({"error": view_common.DOCUMENT_NOT_FOUND_MSG}, status=404)
            messages.error(request, view_common.DOCUMENT_NOT_FOUND_MSG)
            return redirect("dashboard")

        if not is_authorized:
            err_msg, status_code = "Permission denied to retry this document.", 403
        else:
            err_msg, status_code = self._handle_retry_status_limits(doc)
        if err_msg:
            if is_ajax:
                return JsonResponse({"error": err_msg}, status=status_code)
            messages.error(request, err_msg)
            return redirect("dashboard")

        # Retry/restart of terminal-state documents is not bounded by
        # retry_count, so gate re-enqueue spend and task volume explicitly.
        gate_response = self._requeue_spend_gate(request, is_ajax)
        if gate_response is not None:
            return gate_response

        is_restart = doc.status in [DocumentStatus.COMPLETED, DocumentStatus.PENDING]
        retry_cnt = doc.retry_count
        return self._apply_retry_requeue(request, doc_uuid, raw_doc, doc, users_map, is_ajax, is_restart, retry_cnt)

    def _apply_retry_requeue(self, request, doc_uuid, raw_doc, doc, users_map, is_ajax, is_restart, retry_cnt):
        # Preserve a pending re-embed marker: clearing it and running full
        # re-extraction would overwrite the user's refined_markdown edits
        # (AUD-355). Re-enqueue only the re-embed in that case.
        pending_reembed = (raw_doc.get(PENDING_OPERATION) or "") == "reembed"

        # Spend fields are not reset — see _restart_single_document (AUD-311).
        # CAS on non-active statuses so a concurrent transition between the
        # permission/status read and this write cannot be clobbered (AUD-433).
        doc_ref = surreal_db.update_document_cas(
            doc_uuid,
            {
                "status": DocumentStatus.PENDING,
                PENDING_OPERATION: "reembed" if pending_reembed else "",
                "error_message": "",
                "retry_count": 0 if is_restart else retry_cnt + 1,
                CANCEL_REQUESTED: False,
            },
            allowed_statuses=[DocumentStatus.PENDING, DocumentStatus.FAILED, DocumentStatus.COMPLETED],
            allowed_pending_operations=[(raw_doc.get(PENDING_OPERATION) or "")],
        )
        if doc_ref is None:
            err_msg = "Document changed state while retrying. Refresh and try again."
            if is_ajax:
                return JsonResponse({"error": err_msg}, status=409)
            messages.error(request, err_msg)
            return redirect("dashboard")
        doc_wrapped = view_common.wrap_surreal_doc(doc_ref, users_map)

        self._requeue_document_task(doc_wrapped, doc_uuid, request, reembed_only=pending_reembed)
        broadcast_status_change(str(doc_uuid), DocumentStatus.PENDING, owner_id=view_common.doc_owner_id(doc_ref))

        if is_ajax:
            return JsonResponse({"status": "success", "message": "Curation pipeline re-enqueued."})

        messages.success(request, f"Re-enqueued curation pipeline for document: {doc.title or doc.original_filename}")
        return redirect("dashboard")


def _cancel_guard_response(request, raw_doc, doc, is_ajax, *, is_authorized: bool):
    """Return an early HttpResponse if the cancel preconditions are not met, else None."""
    if not raw_doc:
        if is_ajax:
            return JsonResponse({"error": view_common.DOCUMENT_NOT_FOUND_MSG}, status=404)
        messages.error(request, view_common.DOCUMENT_NOT_FOUND_MSG)
        return redirect("dashboard")

    if not is_authorized:
        if is_ajax:
            return JsonResponse({"error": CANCEL_PERM_DENIED_MSG}, status=403)
        messages.error(request, CANCEL_PERM_DENIED_MSG)
        return redirect("dashboard")

    if doc.status == DocumentStatus.COMPLETED or (
        doc.status == DocumentStatus.FAILED and not raw_doc.get(CANCEL_REQUESTED)
    ):
        msg = f"Cannot cancel document in terminal state '{doc.status}'."
        if is_ajax:
            return JsonResponse({"error": msg}, status=400)
        messages.error(request, msg)
        return redirect("dashboard")

    return None


class DocumentCancelView(LoginRequiredMixin, View):
    """
    Cancels an in-flight or pending document processing task,
    marking its status as FAILED with an explicit cancellation message.
    """

    def post(self, request, doc_uuid):
        is_ajax = (
            request.headers.get(HEADER_X_REQUESTED_WITH) == VALUE_XML_HTTP_REQUEST
            or request.headers.get("accept") == APPLICATION_JSON
        )
        raw_doc, doc, is_authorized, _ = view_common.get_authorized_wrapped_doc(request, doc_uuid)
        guard = _cancel_guard_response(request, raw_doc, doc, is_ajax, is_authorized=is_authorized)
        if guard is not None:
            return guard

        from extractor.tasks.cloud_tasks import cancel_document_task

        try:
            cancelled_doc = cancel_document_task(doc_uuid, raw_doc)
        except RuntimeError:
            logger.exception("Document task cancellation failed for %s", doc_uuid)
            if is_ajax:
                return JsonResponse({"error": DOCUMENT_CANCEL_FAILURE_MSG}, status=503)
            messages.error(request, DOCUMENT_CANCEL_FAILURE_MSG)
            return redirect("dashboard")

        # The guarded status write may have lost a race to a terminal state
        # (e.g. the pipeline completed first); report the real outcome rather
        # than claiming a stop that never landed.
        final_status = (
            cancelled_doc.get("status") if isinstance(cancelled_doc, dict) else None
        ) or DocumentStatus.FAILED
        broadcast_status_change(str(doc_uuid), final_status, owner_id=raw_doc.get("uploaded_by_id"))

        if final_status != DocumentStatus.FAILED:
            noop_msg = f"Document already reached state '{final_status}'; nothing to stop."
            if is_ajax:
                return JsonResponse({"status": "noop", "document_status": final_status, "message": noop_msg})
            messages.info(request, noop_msg)
            return redirect("dashboard")

        view_common.record_view_audit(
            request,
            AuditAction.DOCUMENT_CANCELLED,
            f"User manually stopped curation for document '{doc.original_filename}'.",
            document=doc,
        )

        if is_ajax:
            return JsonResponse({"status": "success", "message": "Document processing stopped."})

        messages.info(request, f"Stopped processing for document: {doc.title or doc.original_filename}")
        return redirect("dashboard")
