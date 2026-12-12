from __future__ import annotations

import logging

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.shortcuts import redirect
from django.views import View

import extractor.views.view_common as view_common
from extractor import surreal_db
from extractor.models import AuditAction, DocumentStatus
from extractor.request_utils import APPLICATION_JSON
from extractor.task_state import (
    CANCEL_REQUESTED,
    PENDING_OPERATION,
    PROCESS_DOCUMENT_TASK,
    REEMBED_DOCUMENT_TASK,
)
from extractor.utils import HEADER_X_REQUESTED_WITH, VALUE_XML_HTTP_REQUEST, broadcast_status_change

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
