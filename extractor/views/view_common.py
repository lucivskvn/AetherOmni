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

"""Shared view helpers: logger name, route/doc constants, cache invalidation,
and the view audit recorder.

Request guards live in ``view_guards`` and actor/authorization helpers in
``view_authz``; both are re-exported here so ``view_common.X`` call and
``mock.patch("extractor.views.view_common.X")`` sites keep working.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.contrib import messages
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect

from extractor.documents.document_projection import (  # noqa: F401
    DocumentLike,
    DocumentView,
    build_users_map,
    doc_field,
    doc_owner_id,
    extract_clean_doc_uuid,
    render_sanitized_markdown,
    split_document_ids,
    wrap_surreal_doc,
)
from extractor.request_utils import APPLICATION_JSON, get_client_ip

if TYPE_CHECKING:
    from extractor.models import SourceDocument
    from extractor.task_state import AuditActionValue
from extractor.currency import CurrencyDetails, format_localized_cost
from extractor.utils import (
    HEADER_X_REQUESTED_WITH,
    ISO_8601_FORMAT as ISO_8601_FORMAT,
    format_datetime as format_datetime,
    parse_datetime as parse_datetime,
)

# The extractor.views.view_* re-exports below are deliberate test-compat
# shims: mock.patch("extractor.views.view_common.X") targets keep resolving
# after the view split. Canonical ownership lives in the sibling modules —
# do not add new symbols here; import them from the owning module instead.
from extractor.views.view_authz import (  # noqa: F401
    get_authorized_wrapped_doc,
    get_request_actor_id,
    request_is_doc_owner_or_staff,
)
from extractor.views.view_guards import (  # noqa: F401
    budget_gate_verdict,
    consume_distributed_rate_limit_slot,
    is_budget_exceeded,
    safe_metadata_source_link,
)
from extractor.views.view_json import (  # noqa: F401
    ERR_BUDGET_EXCEEDED,
    ERR_BUDGET_UNREADABLE,
    ERR_INVALID_JSON_PAYLOAD,
    ERR_RATE_LIMIT,
    ERR_SERVICE_UNAVAILABLE,
    KordaJSONEncoder,
    parse_json_dict_body,
    parse_positive_int,
)
from extractor.views.view_logging import VIEWS_LOGGER_NAME

logger = logging.getLogger(VIEWS_LOGGER_NAME)

DOCUMENT_NOT_FOUND_MSG = "Document not found."

ROUTE_DOCUMENT_DETAIL = "document_detail"
ROUTE_DEPLOYMENT_CONTROLLER = "deployment_controller"


def invalidate_doc_rag_caches(doc_uuid: str) -> None:
    """Purge cached RAG answers derived from a document's prior content.

    Production document writes go through SurrealDB, so the Django post_save
    cache-invalidation signal cannot fire; callers must invoke this explicitly
    after content changes (edit, retry, restart). The KV purge is global —
    staff-visible private documents and mutator/owner divergence make
    actor-scoped purges incorrect; see the store-level helper. Failure-isolated
    inside the store-level helper: cache purge errors are logged, never raised.
    """
    from extractor import surreal_db

    surreal_db.invalidate_document_rag_caches(str(doc_uuid))


def is_ajax_request(request: HttpRequest) -> bool:
    """True when the client expects a JSON response (XHR header or JSON Accept).

    Presence-based on the XHR header rather than value-equality: spend-gated
    lanes deliberately mark with the lane-specific value 'fetch' (the RAG
    endpoints require exactly that value for the spend gate), so equality
    against XMLHttpRequest misclassified the very scripted lanes the marker
    exists for into browser-navigation handling — redirects that fetch()
    follows into login HTML misread as success. Browsers never set the header
    on navigation, so any value is a scripted-request truth.
    """
    x_requested_with: str | None = request.headers.get(HEADER_X_REQUESTED_WITH)
    accept: str | None = request.headers.get("accept")
    return bool(x_requested_with) or accept == APPLICATION_JSON


def error_redirect_response(request: HttpRequest, message: str, *, status: int, is_ajax: bool) -> HttpResponse:
    """Return a JsonResponse for AJAX clients, else queue an error message and redirect to the dashboard."""
    if is_ajax:
        return JsonResponse({"error": message}, status=status)
    messages.error(request, message)
    return redirect("dashboard")


def document_not_found_response(request: HttpRequest, *, is_ajax: bool) -> HttpResponse:
    """Standard missing-document outcome: JSON 404 for AJAX, message + redirect otherwise."""
    return error_redirect_response(request, DOCUMENT_NOT_FOUND_MSG, status=404, is_ajax=is_ajax)


def store_outage_response(request: HttpRequest, *, is_ajax: bool) -> HttpResponse:
    """Uniform knowledge-store outage answer for mutation endpoints.

    Round-16 APICON-F2: the read paths translate a SurrealDB transport
    failure into the 503 contract, but the mutation siblings let the
    RuntimeError escape into a bare 500 HTML page — for AJAX callers that
    breaks the endpoint's own {error} JSON contract (the client's .json()
    throws and the user reads a generic failure instead of the transient-
    outage truth)."""
    return error_redirect_response(request, ERR_SERVICE_UNAVAILABLE, status=503, is_ajax=is_ajax)


def fetch_authorized_or_outage(request: HttpRequest, doc_uuid, log_tag: str, *, is_ajax: bool | None = None):
    """Resolve the authorized document or answer with the outage contract.

    Single owner of the mutation-endpoint degradation shape: every sibling
    (save/delete/retry/cancel) previously copy-pasted the same try/except
    RuntimeError block, and the copies are exactly the kind of drift surface
    the duplication gate exists for. Returns ``(authorized, None)`` when the
    document resolved, or ``(None, response)`` when the store is
    unreachable — the caller returns the response immediately.
    """
    if is_ajax is None:
        is_ajax = is_ajax_request(request)
    try:
        return get_authorized_wrapped_doc(request, doc_uuid), None
    except RuntimeError:
        logger.warning("[%s] Knowledge store unreachable for doc %s; returning 503.", log_tag, doc_uuid)
        return None, store_outage_response(request, is_ajax=is_ajax)


def run_bulk_op_or_outage_copy(request: HttpRequest, log_tag: str, op) -> None:
    """Run a bulk mutation, converting store outages into user-facing copy.

    Bulk lanes mutate through RuntimeError-raising store calls; an escaping
    error became a bare 500 where the user should read that the action did
    not apply and is safe to retry.
    """
    try:
        op()
    except RuntimeError:
        logger.warning("[%s] Knowledge store unreachable; returning outage copy.", log_tag)
        messages.error(request, ERR_SERVICE_UNAVAILABLE)


def document_row_display_fields(
    document: SourceDocument | DocumentView, currency_details: CurrencyDetails
) -> dict[str, str]:
    """Shared display fields for document list/status rows.

    Keeps ``formatted_cost`` and ``created_at_utc`` computation in one
    place so template and JSON row shaping cannot diverge.
    """
    return {
        "formatted_cost": format_localized_cost(document.cost_usd, currency_details),
        # Round-17 DASHPOLL-F5: the field was named *_local but emitted
        # wall-clock UTC — a mislabeled contract for any future consumer.
        # ISO 8601 with the Z designator is unambiguous and localizes
        # correctly through initializeLocalTimezones if a consumer appears.
        "created_at_utc": document.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def record_view_audit(
    request: HttpRequest, action: AuditActionValue, details: str, document: DocumentLike = None, ip: str | None = None
) -> None:
    """Record a standardized view-level audit trail event without repetitive boilerplate."""
    from extractor.utils import AuditEvent, log_audit_event

    log_audit_event(
        AuditEvent(
            action=action,
            user=request.user,
            actor_id=get_request_actor_id(request),
            document=document,
            details=details,
            ip_address=ip or get_client_ip(request),
        )
    )
