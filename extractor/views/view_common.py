"""Shared view helpers: logger name, route/doc constants, cache invalidation,
and the view audit recorder.

Request guards live in ``view_guards`` and actor/authorization helpers in
``view_authz``; both are re-exported here so ``view_common.X`` call and
``mock.patch("extractor.view_common.X")`` sites keep working.
"""

from __future__ import annotations

import logging

from extractor import surreal_db
from extractor.request_utils import get_client_ip
from extractor.utils import ISO_8601_FORMAT as ISO_8601_FORMAT, format_datetime as format_datetime
from extractor.views.view_authz import (  # noqa: F401
    _get_authorized_wrapped_doc,
    _is_doc_owner_or_staff,
    get_request_actor_id,
)
from extractor.views.view_doc_projection import (  # noqa: F401
    _build_synthetic_surreal_doc,
    _build_users_map,
    _doc_owner_id,
    _extract_clean_doc_uuid,
    _get_offline_surreal_doc,
    _parse_user_query_ids,
    _render_sanitized_markdown,
    _wrap_surreal_doc,
)
from extractor.views.view_guards import (  # noqa: F401
    _enforce_distributed_rate_limit,
    _is_budget_exceeded,
    _safe_metadata_source_link,
)
from extractor.views.view_json import (  # noqa: F401
    ERR_BUDGET_EXCEEDED,
    ERR_INVALID_JSON_PAYLOAD,
    ERR_RATE_LIMIT,
    ERR_SERVICE_UNAVAILABLE,
    MAX_JSON_BODY_BYTES,
    AetherJSONEncoder,
    _parse_json_dict_body,
    _parse_positive_int,
    parse_datetime,
)

VIEWS_LOGGER_NAME = "extractor.views"
logger = logging.getLogger(VIEWS_LOGGER_NAME)

DOCUMENT_NOT_FOUND_MSG = "Document not found."

ROUTE_DOCUMENT_DETAIL = "document_detail"
ROUTE_DEPLOYMENT_CONTROLLER = "deployment_controller"


def _invalidate_doc_rag_caches(doc_uuid: str, actor_id: str | None = None) -> None:
    """Purge cached RAG answers derived from a document's prior content.

    Production document writes go through SurrealDB, so the Django post_save
    cache-invalidation signal cannot fire; callers must invoke this explicitly
    after content changes (edit, retry, restart). Failure-isolated: cache
    purge errors are logged, never raised into the request path.
    """
    try:
        surreal_db.delete_rag_cache_for_document(str(doc_uuid))
        if actor_id:
            surreal_db.kv_cache_delete_pattern(f"{surreal_db.RAG_SEARCH_CACHE_PREFIX}{actor_id}:")
    except Exception as exc:
        logger.warning("[RAGCache] Invalidation failed for %s: %s", doc_uuid, exc)


def _record_view_audit(request, action, details: str, document=None, ip: str | None = None) -> None:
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
