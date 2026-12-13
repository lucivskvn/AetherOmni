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
from typing import Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

import extractor.views.view_common as view_common
from extractor import surreal_db
from extractor.models import AuditAction, DocumentStatus
from extractor.request_utils import get_client_ip
from extractor.task_state import (
    CANCEL_REQUESTED,
    IN_FLIGHT_STATUSES,
    PENDING_OPERATION,
    REEMBED_DOCUMENT_TASK,
)
from extractor.utils import broadcast_status_change
from extractor.views.currency import format_localized_cost, get_locale_currency_details

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

DOCUMENT_DELETE_FAILURE_MSG = "Document deletion could not be completed. Please try again later."


def _parse_yaml_metadata(yaml_metadata: str | None) -> dict[str, Any]:
    if not yaml_metadata:
        return {}
    parsed_yaml: dict[str, Any] = {}
    try:
        import yaml

        from extractor.tasks.tasks_parsing import sanitize_yaml_block

        try:
            meta_raw = yaml.safe_load(yaml_metadata)
        except yaml.YAMLError:
            meta_raw = yaml.safe_load(sanitize_yaml_block(yaml_metadata))
        if isinstance(meta_raw, dict):
            parsed_yaml = {str(k).strip().lower(): v for k, v in meta_raw.items()}
            parsed_yaml["source_link"] = view_common.safe_metadata_source_link(parsed_yaml.get("source_link"))
    except Exception as e:
        logger.debug("[Detail View] Failed to parse document YAML metadata: %s", e)
    return parsed_yaml


@method_decorator(never_cache, name="dispatch")
class DocumentDetailView(LoginRequiredMixin, View):
    """
    Renders details for a single document, incorporating a dual-screen Markdown Split-Editor
    and interactive Q&A dataset panels.
    """

    def get(self, request: HttpRequest, doc_uuid: str) -> HttpResponse:
        if not doc_uuid or len(str(doc_uuid)) > 128:
            from django.http import Http404

            raise Http404(view_common.DOCUMENT_NOT_FOUND_MSG)

        try:
            authorized = view_common.get_authorized_wrapped_doc(request, doc_uuid, allow_public=True)
        except RuntimeError:
            logger.warning("[Detail View] Knowledge store unreachable for doc %s; rendering 503 page.", doc_uuid)
            return render(request, "extractor/service_unavailable.html", status=503)
        if not authorized.raw_doc or authorized.doc is None:
            from django.http import Http404

            raise Http404(view_common.DOCUMENT_NOT_FOUND_MSG)

        if not authorized.is_authorized:
            messages.error(request, "Permission denied to view this document.")
            return redirect("dashboard")

        doc = authorized.doc

        currency_details = get_locale_currency_details(request)

        # Render markdown to HTML for presentation (sanitized via nh3 inside render_markdown_to_html)
        rendered_raw = view_common.render_sanitized_markdown(doc.raw_markdown) if doc.raw_markdown else ""
        rendered_refined = view_common.render_sanitized_markdown(doc.refined_markdown) if doc.refined_markdown else ""

        # Live cost localization formatting
        formatted_cost = format_localized_cost(doc.cost_usd, currency_details)

        parsed_yaml = _parse_yaml_metadata(doc.yaml_metadata)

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

    def post(self, request: HttpRequest, doc_uuid: str) -> HttpResponse:
        if not doc_uuid or len(str(doc_uuid)) > 128:
            messages.error(request, view_common.DOCUMENT_NOT_FOUND_MSG)
            return redirect("dashboard")

        authorized = view_common.get_authorized_wrapped_doc(request, doc_uuid)
        if not authorized.raw_doc:
            messages.error(request, view_common.DOCUMENT_NOT_FOUND_MSG)
            return redirect("dashboard")

        if not authorized.is_authorized:
            messages.error(request, "Permission denied to modify this document.")
            return redirect("dashboard")

        raw_doc = authorized.raw_doc

        doc_status = raw_doc.get("status", "")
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
        doc_wrapped = view_common.wrap_surreal_doc(doc_ref, authorized.users_map)
        _finalize_document_save(request, doc_uuid, doc_wrapped)
        return redirect(view_common.ROUTE_DOCUMENT_DETAIL, doc_uuid=doc_uuid)


def _finalize_document_save(request, doc_uuid, doc_wrapped) -> None:
    """Invalidate caches, enqueue the re-embed, broadcast, audit, and confirm a save."""

    from extractor.tasks import cloud_tasks

    # Invalidate cached RAG answers derived from the pre-edit content.
    view_common.invalidate_doc_rag_caches(
        str(doc_uuid),
        view_common.get_request_actor_id(request),
        shared_corpus=bool(getattr(doc_wrapped, "is_public", False)),
    )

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

    def post(self, request: HttpRequest, doc_uuid: str) -> HttpResponse:
        is_ajax = view_common.is_ajax_request(request)
        authorized = view_common.get_authorized_wrapped_doc(request, doc_uuid)
        if not authorized.raw_doc or authorized.doc is None:
            return view_common.document_not_found_response(request, is_ajax=is_ajax)

        if not authorized.is_authorized:
            return view_common.error_redirect_response(
                request, "Permission denied to delete this document.", status=403, is_ajax=is_ajax
            )

        doc = authorized.doc
        raw_doc = authorized.raw_doc

        file_hash = doc.file_hash
        orig_name = doc.original_filename
        file_path = str(raw_doc.get("file") or "").strip()
        shared_references = self._count_shared_references(doc_uuid, file_path)

        try:
            self._abort_active_processing(doc, doc_uuid)
            self._purge_physical_file(file_path, file_hash, shared_references)
        except RuntimeError:
            logger.exception("Document deletion failed for %s", doc_uuid)
            return view_common.error_redirect_response(
                request, DOCUMENT_DELETE_FAILURE_MSG, status=503, is_ajax=is_ajax
            )
        try:
            surreal_db.delete_document(doc_uuid)
        except Exception:
            logger.exception("SurrealDB record deletion failed for %s", doc_uuid)
            return view_common.error_redirect_response(
                request, DOCUMENT_DELETE_FAILURE_MSG, status=503, is_ajax=is_ajax
            )

        response = self._post_delete_cleanup(
            request,
            doc_uuid,
            doc,
            raw_doc,
            file_hash=file_hash,
            file_path=file_path,
            shared_references=shared_references,
            is_ajax=is_ajax,
            orig_name=orig_name,
        )
        return response or redirect("dashboard")

    def _post_delete_cleanup(
        self,
        request,
        doc_uuid,
        doc,
        raw_doc,
        *,
        file_hash,
        file_path,
        shared_references,
        is_ajax,
        orig_name,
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
