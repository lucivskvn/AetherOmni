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

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.views import View

import extractor.views.view_common as view_common
from extractor import surreal_db
from extractor.models import AuditAction, DocumentStatus
from extractor.task_state import (
    CANCEL_REQUESTED,
    PENDING_OPERATION,
    PROCESS_DOCUMENT_TASK,
    REEMBED_DOCUMENT_TASK,
)
from extractor.utils import broadcast_status_change

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

CANCEL_PERM_DENIED_MSG = "Permission denied to cancel this document."
DOCUMENT_CANCEL_FAILURE_MSG = "Document processing could not be stopped. Please try again later."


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
        is_restart = doc.status in [DocumentStatus.COMPLETED, DocumentStatus.PENDING]
        retry_cnt = doc.retry_count

        # Refuse to re-queue a document that is actively in mid-flight (EXTRACTING, REFINING, EMBEDDING)
        # to prevent two concurrent workers on the same document from racing.
        _ACTIVE_PROCESSING = {DocumentStatus.EXTRACTING, DocumentStatus.REFINING, DocumentStatus.EMBEDDING}
        if doc.status in _ACTIVE_PROCESSING:
            return "Document is currently being processed. Stop it first before retrying.", 409, is_restart, retry_cnt

        if not is_restart and retry_cnt >= 3:
            return "Maximum retry limit of 3 exceeded for this document.", 400, is_restart, retry_cnt

        return None, None, is_restart, retry_cnt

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
            shared_corpus=bool(getattr(doc_wrapped, "is_public", False)),
        )

    @staticmethod
    def _requeue_spend_gate(request, is_ajax):
        """Budget + rate-limit gate for re-enqueueing the full pipeline."""
        actor_id = view_common.get_request_actor_id(request)
        if view_common.is_budget_exceeded(request.user):
            return view_common.error_redirect_response(
                request, view_common.ERR_BUDGET_EXCEEDED, status=402, is_ajax=is_ajax
            )
        rl_key = f"doc_retry:{actor_id}"
        if not view_common.enforce_distributed_rate_limit(rl_key, rl_key, max_requests=10, window_seconds=300):
            return view_common.error_redirect_response(request, view_common.ERR_RATE_LIMIT, status=429, is_ajax=is_ajax)
        return None

    def post(self, request: HttpRequest, doc_uuid: str) -> HttpResponse:
        is_ajax = view_common.is_ajax_request(request)

        authorized = view_common.get_authorized_wrapped_doc(request, doc_uuid)
        if not authorized.raw_doc:
            return view_common.document_not_found_response(request, is_ajax=is_ajax)

        if not authorized.is_authorized:
            err_msg, status_code = "Permission denied to retry this document.", 403
            is_restart = retry_cnt = None
        else:
            err_msg, status_code, is_restart, retry_cnt = self._handle_retry_status_limits(authorized.doc)
        if err_msg:
            return view_common.error_redirect_response(request, err_msg, status=status_code, is_ajax=is_ajax)

        # Retry/restart of terminal-state documents is not bounded by
        # retry_count, so gate re-enqueue spend and task volume explicitly.
        gate_response = self._requeue_spend_gate(request, is_ajax)
        if gate_response is not None:
            return gate_response

        return self._apply_retry_requeue(
            request, doc_uuid, authorized.raw_doc, authorized.doc, authorized.users_map, is_ajax, is_restart, retry_cnt
        )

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
            return view_common.error_redirect_response(
                request, "Document changed state while retrying. Refresh and try again.", status=409, is_ajax=is_ajax
            )
        doc_wrapped = view_common.wrap_surreal_doc(doc_ref, users_map)

        self._requeue_document_task(doc_wrapped, doc_uuid, request, reembed_only=pending_reembed)
        broadcast_status_change(str(doc_uuid), DocumentStatus.PENDING, owner_id=view_common.doc_owner_id(doc_ref))

        if is_ajax:
            return JsonResponse({"status": "success", "message": "Curation pipeline re-enqueued."})

        messages.success(request, f"Re-enqueued curation pipeline for document: {doc.title or doc.original_filename}")
        return redirect("dashboard")


def _cancel_guard_response(request: HttpRequest, raw_doc, doc, is_ajax: bool, *, is_authorized: bool):
    """Return an early HttpResponse if the cancel preconditions are not met, else None."""
    if not raw_doc:
        return view_common.document_not_found_response(request, is_ajax=is_ajax)

    if not is_authorized:
        return view_common.error_redirect_response(request, CANCEL_PERM_DENIED_MSG, status=403, is_ajax=is_ajax)

    if doc.status == DocumentStatus.COMPLETED or (
        doc.status == DocumentStatus.FAILED and not raw_doc.get(CANCEL_REQUESTED)
    ):
        return view_common.error_redirect_response(
            request, f"Cannot cancel document in terminal state '{doc.status}'.", status=400, is_ajax=is_ajax
        )

    return None


class DocumentCancelView(LoginRequiredMixin, View):
    """
    Cancels an in-flight or pending document processing task,
    marking its status as FAILED with an explicit cancellation message.
    """

    def post(self, request: HttpRequest, doc_uuid: str) -> HttpResponse:
        is_ajax = view_common.is_ajax_request(request)
        authorized = view_common.get_authorized_wrapped_doc(request, doc_uuid)
        guard = _cancel_guard_response(
            request, authorized.raw_doc, authorized.doc, is_ajax, is_authorized=authorized.is_authorized
        )
        if guard is not None:
            return guard
        raw_doc = authorized.raw_doc
        doc = authorized.doc
        if raw_doc is None or doc is None:
            return view_common.document_not_found_response(request, is_ajax=is_ajax)

        from extractor.tasks.cloud_tasks import cancel_document_task

        try:
            cancelled_doc = cancel_document_task(doc_uuid, raw_doc)
        except RuntimeError:
            logger.exception("Document task cancellation failed for %s", doc_uuid)
            return view_common.error_redirect_response(
                request, DOCUMENT_CANCEL_FAILURE_MSG, status=503, is_ajax=is_ajax
            )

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
