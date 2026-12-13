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
from typing import Any

from django.contrib import messages
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect

from extractor import surreal_db
from extractor.currency import CurrencyDetails, format_localized_cost
from extractor.documents.document_projection import (  # noqa: F401
    DocumentView,
    build_synthetic_surreal_doc,
    build_users_map,
    doc_field,
    doc_owner_id,
    extract_clean_doc_uuid,
    get_offline_surreal_doc,
    parse_user_query_ids,
    render_sanitized_markdown,
    wrap_surreal_doc,
)
from extractor.request_utils import APPLICATION_JSON, get_client_ip
from extractor.utils import (
    HEADER_X_REQUESTED_WITH,
    ISO_8601_FORMAT as ISO_8601_FORMAT,
    VALUE_XML_HTTP_REQUEST,
    format_datetime as format_datetime,
)
from extractor.views import VIEWS_LOGGER_NAME
from extractor.views.view_authz import (  # noqa: F401
    AuthorizedDocument,
    get_authorized_wrapped_doc,
    get_request_actor_id,
    is_doc_owner_or_staff,
)
from extractor.views.view_guards import (  # noqa: F401
    enforce_distributed_rate_limit,
    is_budget_exceeded,
    safe_metadata_source_link,
)
from extractor.views.view_json import (  # noqa: F401
    ERR_BUDGET_EXCEEDED,
    ERR_INVALID_JSON_PAYLOAD,
    ERR_RATE_LIMIT,
    ERR_SERVICE_UNAVAILABLE,
    MAX_JSON_BODY_BYTES,
    AetherJSONEncoder,
    parse_datetime,
    parse_json_dict_body,
    parse_positive_int,
)

logger = logging.getLogger(VIEWS_LOGGER_NAME)

DOCUMENT_NOT_FOUND_MSG = "Document not found."

ROUTE_DOCUMENT_DETAIL = "document_detail"
ROUTE_DEPLOYMENT_CONTROLLER = "deployment_controller"


def invalidate_doc_rag_caches(doc_uuid: str, actor_id: str | None = None) -> None:
    """Purge cached RAG answers derived from a document's prior content.

    Production document writes go through SurrealDB, so the Django post_save
    cache-invalidation signal cannot fire; callers must invoke this explicitly
    after content changes (edit, retry, restart). Failure-isolated: cache
    purge errors are logged, never raised into the request path.
    """
    # Each leg is isolated: a failure purging document-scoped RAG entries must
    # not skip the actor-scoped KV invalidation (and vice versa), or stale
    # answers stay eligible for reuse until their TTL expires.
    try:
        surreal_db.delete_rag_cache_for_document(str(doc_uuid))
    except Exception as exc:
        logger.warning("[RAGCache] Document cache purge failed for %s: %s", doc_uuid, exc)
    if actor_id:
        try:
            surreal_db.kv_cache_delete_pattern(f"{surreal_db.RAG_SEARCH_CACHE_PREFIX}{actor_id}:")
        except Exception as exc:
            logger.warning("[RAGCache] Actor cache purge failed for %s: %s", actor_id, exc)


def is_ajax_request(request: HttpRequest) -> bool:
    """True when the client expects a JSON response (XHR header or JSON Accept)."""
    x_requested_with: str | None = request.headers.get(HEADER_X_REQUESTED_WITH)
    accept: str | None = request.headers.get("accept")
    return x_requested_with == VALUE_XML_HTTP_REQUEST or accept == APPLICATION_JSON


def error_redirect_response(request: HttpRequest, message: str, *, status: int, is_ajax: bool) -> HttpResponse:
    """Return a JsonResponse for AJAX clients, else queue an error message and redirect to the dashboard."""
    if is_ajax:
        return JsonResponse({"error": message}, status=status)
    messages.error(request, message)
    return redirect("dashboard")


def document_not_found_response(request: HttpRequest, *, is_ajax: bool) -> HttpResponse:
    """Standard missing-document outcome: JSON 404 for AJAX, message + redirect otherwise."""
    return error_redirect_response(request, DOCUMENT_NOT_FOUND_MSG, status=404, is_ajax=is_ajax)


def document_row_display_fields(document: Any, currency_details: CurrencyDetails) -> dict[str, Any]:
    """Shared display fields for document list/status rows.

    Keeps ``formatted_cost`` and ``created_at_local`` computation in one
    place so template and JSON row shaping cannot diverge.
    """
    return {
        "formatted_cost": format_localized_cost(document.cost_usd, currency_details),
        "created_at_local": document.created_at.strftime("%Y-%m-%d %H:%M"),
    }


def record_view_audit(
    request: HttpRequest, action: str, details: str, document: Any = None, ip: str | None = None
) -> None:
    """Helper to record standardized view-level audit trail events without repetitive boilerplate."""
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
