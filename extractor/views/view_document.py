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

"""Document detail, save, and delete views with YAML metadata parsing."""

from __future__ import annotations

import logging
from typing import Any, NamedTuple, cast

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

import extractor.views.view_common as view_common
from extractor import surreal_db
from extractor.currency import format_localized_cost, get_locale_currency_details
from extractor.document_record import DocumentWritePayload
from extractor.documents import document_teardown
from extractor.models import AuditAction, DocumentStatus
from extractor.request_utils import get_client_ip
from extractor.task_state import (
    CANCEL_REQUESTED,
    CLOUD_TASK_NAME,
    IN_FLIGHT_STATUSES,
    PENDING_OP_REEMBED,
    PENDING_OPERATION,
    REEMBED_DOCUMENT_TASK,
)
from extractor.utils import broadcast_status_change
from extractor.views.view_authz import AuthorizedDocument

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

_DEDUP_DELETE_LOG_PREFIX = "[De-duplication Delete]"

DOCUMENT_DELETE_FAILURE_MSG = "Document deletion could not be completed. Please try again later."


class DeleteCleanupContext(NamedTuple):
    """Derived values the post-delete cleanup needs beyond the authorized doc."""

    file_hash: str
    file_path: str
    shared_references: int
    is_ajax: bool
    orig_name: str


def _parse_yaml_metadata(yaml_metadata: str | None) -> dict[str, Any]:
    if not yaml_metadata:
        return {}
    try:
        from extractor.documents.file_markup import parse_yaml_mapping

        parsed_yaml = parse_yaml_mapping(yaml_metadata)
        if parsed_yaml is not None:
            parsed_yaml["source_link"] = view_common.safe_metadata_source_link(parsed_yaml.get("source_link"))
            return parsed_yaml
    except Exception as e:
        logger.debug("[Detail View] Failed to parse document YAML metadata: %s", e)
    return {}


@method_decorator(never_cache, name="dispatch")
class DocumentDetailView(LoginRequiredMixin, View):
    """
    Renders details for a single document, incorporating a dual-screen Markdown Split-Editor
    and interactive Q&A dataset panels.
    """

    def get(self, request: HttpRequest, doc_uuid: str) -> HttpResponse:
        if not doc_uuid or len(str(doc_uuid)) > 128:
            raise Http404(view_common.DOCUMENT_NOT_FOUND_MSG)

        try:
            authorized = view_common.get_authorized_wrapped_doc(request, doc_uuid, allow_public=True)
        except RuntimeError:
            logger.warning("[Detail View] Knowledge store unreachable for doc %s; rendering 503 page.", doc_uuid)
            return render(request, "extractor/service_unavailable.html", status=503)
        if not authorized.raw_doc or authorized.doc is None:
            raise Http404(view_common.DOCUMENT_NOT_FOUND_MSG)

        if not authorized.is_authorized:
            messages.error(request, "Permission denied to view this document.")
            return redirect("dashboard")

        doc = authorized.doc

        currency_details = get_locale_currency_details(request)

        # Render markdown to HTML for presentation (sanitized via nh3 inside render_markdown_to_html)
        rendered_refined = view_common.render_sanitized_markdown(doc.refined_markdown) if doc.refined_markdown else ""

        # Live cost localization formatting
        formatted_cost = format_localized_cost(doc.cost_usd, currency_details)

        parsed_yaml = _parse_yaml_metadata(doc.yaml_metadata)

        # Mutation affordances are owner-or-staff only — the exact predicate
        # the save/delete/retry views enforce. Shared-corpus viewers (public
        # documents are viewable through allow_public) must not be offered
        # controls whose submissions the backend correctly rejects: rendering
        # them was a UX deception indistinguishable from a working editor.
        can_modify = view_common.request_is_doc_owner_or_staff(request, doc)

        context = {
            "document": doc,
            "rendered_refined": rendered_refined,
            "formatted_cost": formatted_cost,
            "currency_details": currency_details,
            "parsed_yaml": parsed_yaml,
            "can_modify": can_modify,
        }
        return render(request, "extractor/document_detail.html", context)


def _build_document_save_payload(request, sanitized_markdown: str) -> DocumentWritePayload:
    payload: dict[str, Any] = {
        "refined_markdown": sanitized_markdown,
        "status": DocumentStatus.PENDING,
        # Marks the pending state as awaiting re-embed (not full pipeline) so
        # the stale-task reaper re-enqueues the right task type if the
        # reembed delivery is lost (AUD-318).
        PENDING_OPERATION: PENDING_OP_REEMBED,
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
    # field_limits keys are all writable document fields; the runtime
    # VALID_DOCUMENT_FIELDS allowlist re-checks them at the store boundary.
    return cast(DocumentWritePayload, payload)


class DocumentSaveView(LoginRequiredMixin, View):
    """
    Saves edited Markdown text straight from the split pane editor
    and refreshes the physical file back to storage.
    """

    def post(self, request: HttpRequest, doc_uuid: str) -> HttpResponse:
        if not doc_uuid or len(str(doc_uuid)) > 128:
            messages.error(request, view_common.DOCUMENT_NOT_FOUND_MSG)
            return redirect("dashboard")

        authorized, outage = view_common.fetch_authorized_or_outage(request, doc_uuid, "Save")
        if outage is not None:
            return outage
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
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=save_rl_key, cache_key=save_rl_key, max_requests=30, window_seconds=60
        ):
            messages.error(request, view_common.ERR_RATE_LIMIT)
            return redirect(view_common.ROUTE_DOCUMENT_DETAIL, doc_uuid=doc_uuid)

        # Strip NUL control bytes and outer whitespace without destroying raw Markdown link/comparison syntax
        cleaned_markdown = new_markdown.replace("\x00", "").strip()
        payload = _build_document_save_payload(request, cleaned_markdown)

        # CAS on terminal states: a concurrent retry/restart could move the
        # document back into an active status between the read above and this
        # write; an unconditional update would clobber it back to PENDING and
        # overwrite in-flight pipeline output (AUD-433).
        # The re-embed task identity rotates inside this same mutation (P2-3):
        # the superseded delivery can never claim in a window between the
        # status flip and a separate identity write, and a concurrent
        # producer's rotation fails this CAS rather than double-dispatching.
        import extractor.tasks.cloud_tasks as cloud_tasks

        task_identity = cloud_tasks.mint_document_task_identity()
        payload[CLOUD_TASK_NAME] = task_identity
        # Concurrent-editor conflict detection (audit round 9 R9-12): the
        # identity precondition comes from the editor's RENDER-TIME base, not
        # the just-re-read value. Every successful save rotates the identity,
        # so a second writer landing since this editor loaded rotates it too
        # — the CAS then fails atomically instead of clobbering the first
        # writer's edits in silence. Pipeline re-dispatches rotate the same
        # identity, so content churned mid-edit is rejected by the same gate.
        base_task_name = request.POST.get("base_task_name", "")
        try:
            doc_ref = surreal_db.update_document_cas(
                doc_uuid,
                payload,
                allowed_statuses=[DocumentStatus.COMPLETED, DocumentStatus.FAILED],
                allowed_cloud_task_names=[base_task_name],
                # A stop marker is terminal-editorial intent: the save must not
                # silently clobber cancel_requested back to False and resurrect a
                # document the user explicitly stopped (DOCLIFE-F2). The rejection
                # surfaces as the "stopped and cannot be edited" message below.
                require_not_cancelled=True,
            )
            if doc_ref is None:
                # raw_doc is a pre-write snapshot; a stop/restart landing between
                # the read and the rejected CAS would leave its cancel flag stale.
                current_doc = surreal_db.get_document(doc_uuid) or {}
        except RuntimeError:
            # Round-17 review-thread completion: authorization was outage-wrapped
            # but the CAS write and follow-up read escaped bare-500 when the
            # store dropped mid-mutation — same honest outage contract.
            logger.warning("[Save] Knowledge store unreachable during save write for doc %s; returning 503.", doc_uuid)
            return view_common.store_outage_response(request, is_ajax=view_common.is_ajax_request(request))
        if doc_ref is None:
            if current_doc.get(CANCEL_REQUESTED):
                messages.error(
                    request,
                    "This document was stopped and cannot be edited. Retry processing first.",
                )
            else:
                messages.error(
                    request,
                    "This document changed while you were editing — another save or processing run completed first. "
                    "Your edits are preserved in the editor draft; review the current content before saving again.",
                )
            return redirect(view_common.ROUTE_DOCUMENT_DETAIL, doc_uuid=doc_uuid)
        doc_wrapped = view_common.wrap_surreal_doc(doc_ref, authorized.users_map)
        _finalize_document_save(request, doc_uuid, doc_wrapped, task_identity=task_identity)
        return redirect(view_common.ROUTE_DOCUMENT_DETAIL, doc_uuid=doc_uuid)


def _finalize_document_save(request, doc_uuid, doc_wrapped, task_identity: str | None = None) -> None:
    """Invalidate caches, enqueue the re-embed, broadcast, audit, and confirm a save."""

    import extractor.tasks.cloud_tasks as cloud_tasks

    # Invalidate cached RAG answers derived from the pre-edit content.
    view_common.invalidate_doc_rag_caches(str(doc_uuid))

    # Re-embed after edit to keep SurrealDB HNSW memory in sync with editor changes
    cloud_tasks.enqueue_document_task(
        REEMBED_DOCUMENT_TASK, offline_doc=doc_wrapped, surreal_uuid=doc_uuid, preassigned_task_name=task_identity
    )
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
    If multiple DB entries reference the same storage path, the GCS
    object is preserved. Otherwise, it is deleted cleanly. Refcounting is
    path-keyed (not content-addressed) so identical content uploaded under
    different paths never shares a physical object across tenants.
    """

    @staticmethod
    def _abort_active_processing(doc, doc_uuid) -> None:
        document_teardown.abort_inflight_for_delete(
            doc_uuid,
            getattr(doc, "status", None),
            owner_id=view_common.doc_owner_id(doc),
            swallow_errors=False,
            log_prefix=_DEDUP_DELETE_LOG_PREFIX,
        )

    def post(self, request: HttpRequest, doc_uuid: str) -> HttpResponse:
        is_ajax = view_common.is_ajax_request(request)
        authorized, outage = view_common.fetch_authorized_or_outage(request, doc_uuid, "Delete", is_ajax=is_ajax)
        if outage is not None:
            return outage
        if not authorized.raw_doc or authorized.doc is None:
            return view_common.document_not_found_response(request, is_ajax=is_ajax)

        if not authorized.is_authorized:
            return view_common.error_redirect_response(
                request, "Permission denied to delete this document.", status=403, is_ajax=is_ajax
            )

        doc = authorized.doc
        raw_doc = authorized.raw_doc

        file_hash = doc.file_hash or ""
        orig_name = doc.original_filename or ""
        file_path = str(raw_doc.get("file") or "").strip()
        try:
            shared_references = (
                document_teardown.count_path_references(file_path, exclude_doc_uuid=doc_uuid) if file_path else 0
            )
        except RuntimeError:
            # Round-17 review-thread completion: the reference-count query sat
            # outside every guard — a store drop here escaped bare-500 despite
            # the endpoint's outage contract.
            logger.warning(
                "[Delete] Knowledge store unreachable during reference count for doc %s; returning 503.", doc_uuid
            )
            return view_common.store_outage_response(request, is_ajax=is_ajax)

        try:
            self._abort_active_processing(doc, doc_uuid)
            if not document_teardown.purge_document_blob(
                file_path,
                file_hash=file_hash,
                shared_references=shared_references,
                log_prefix=_DEDUP_DELETE_LOG_PREFIX,
            ):
                raise RuntimeError("Stored file could not be deleted. The document was retained; retry deletion.")
        except Exception:
            logger.exception("Document deletion failed for %s", doc_uuid)
            return view_common.error_redirect_response(
                request, DOCUMENT_DELETE_FAILURE_MSG, status=503, is_ajax=is_ajax
            )
        try:
            document_teardown.delete_document_record(doc_uuid, doc=raw_doc)
        except Exception:
            logger.exception("SurrealDB record deletion failed for %s", doc_uuid)
            return view_common.error_redirect_response(
                request, DOCUMENT_DELETE_FAILURE_MSG, status=503, is_ajax=is_ajax
            )

        response = self._post_delete_cleanup(
            request,
            doc_uuid,
            authorized,
            DeleteCleanupContext(
                file_hash=file_hash,
                file_path=file_path,
                shared_references=shared_references,
                is_ajax=is_ajax,
                orig_name=orig_name,
            ),
        )
        return response or redirect("dashboard")

    def _post_delete_cleanup(self, request, doc_uuid, authorized: AuthorizedDocument, context: DeleteCleanupContext):
        """Audit, mirror cleanup, orphan sweep, and broadcast after the record delete."""
        doc = authorized.doc
        raw_doc = authorized.raw_doc
        if doc is None or raw_doc is None:
            return None
        view_common.record_view_audit(
            request,
            AuditAction.DELETE,
            f"Deleted document '{context.orig_name}' (Title: {doc.title}). Shared references remaining: {context.shared_references}.",
            ip=get_client_ip(request),
        )

        if context.shared_references != 0:
            document_teardown.sweep_orphaned_blob(
                context.file_path, file_hash=context.file_hash, log_prefix=_DEDUP_DELETE_LOG_PREFIX
            )

        document_teardown.broadcast_document_deleted(doc_uuid, owner_id=raw_doc.get("uploaded_by_id"))

        if context.is_ajax:
            return JsonResponse(
                {"status": "success", "message": f"Document '{context.orig_name}' deleted successfully."}
            )

        messages.success(request, f"Document '{context.orig_name}' deleted successfully.")
