from __future__ import annotations

import ipaddress
import logging
from urllib.parse import urlparse

from django.conf import settings

from extractor import surreal_db
from extractor.request_utils import get_client_ip
from extractor.utils import ISO_8601_FORMAT as ISO_8601_FORMAT, format_datetime as format_datetime
from extractor.view_doc_projection import (  # noqa: F401
    _build_synthetic_surreal_doc,
    _build_users_map,
    _doc_owner_id,
    _extract_clean_doc_uuid,
    _get_offline_surreal_doc,
    _parse_user_query_ids,
    _render_sanitized_markdown,
    _wrap_surreal_doc,
)
from extractor.view_json import (  # noqa: F401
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


def _is_budget_exceeded(user, actor_id: str | None = None) -> bool:
    """
    Pre-flight budget gate mirroring the worker-side check in llm_gateway:
    live document spend + monthly spend ledger + deleted-document
    reconciliations vs the configured cap (cap <= 0 halts all spend).
    Staff / superusers are never budget-gated. Fails closed in production.
    Returns True when the budget is exhausted.
    """
    if user.is_staff or user.is_superuser:
        return False
    try:
        from decimal import Decimal

        from django.utils import timezone

        from extractor.models import MonthlySpendLog, SystemSettings

        settings_obj = SystemSettings.get_settings()
        # `or` would treat a configured 0 cap as unset; only None defaults.
        raw_cap = settings_obj.monthly_budget_usd
        budget_cap = Decimal(str(10.0 if raw_cap is None else raw_cap))
        # Mirror the worker gate: a configured cap of 0 halts all spend; only a
        # missing value defaults to the fallback cap.
        if budget_cap <= 0:
            return True

        now = timezone.now()
        monthly_logged = MonthlySpendLog.total_for_month(now.year, now.month)

        # Add live spend from active SurrealDB documents if available, plus
        # spend of deleted documents (document_spend_reconciliations) so the
        # pre-check cannot under-report what the worker-side gate enforces.
        monthly_live = Decimal(0)
        try:
            from datetime import UTC, datetime

            from extractor import surreal_db as _sdb

            first_of_month = datetime(now.year, now.month, 1, tzinfo=UTC)
            # The worker gate sums live spend across ALL documents (global
            # monthly cap), so the pre-check must use the same unscoped total —
            # a per-user sum would admit requests the worker will reject.
            monthly_live = _sdb.get_user_total_spend(None, since=first_of_month)
            deleted_total = _sdb.deleted_document_spend_total(now.year, now.month)
            if deleted_total is None:
                raise RuntimeError("deleted-document spend read failed")
            monthly_live += Decimal(str(deleted_total))
            # MonthlySpendLog.total_for_month treats a failed ledger read as
            # zero spend; mirror the worker gate and fail closed (AUD-402).
            if _sdb.monthly_spend_ledger_total(now.year, now.month) is None:
                raise RuntimeError("monthly spend ledger read failed")
        except Exception as err:
            # Fail closed in production: an unreadable spend source must not
            # let uploads/quiz generation slip past the budget pre-check.
            # The worker-side gate remains the authoritative enforcement.
            if not getattr(settings, "SURREALDB_OFFLINE", False):
                logger.warning("[Budget Check] SurrealDB live-spend read failed; denying request: %s", err)
                return True
            logger.debug("[Budget Check] SurrealDB query bypassed, relying on MonthlySpendLog: %s", err)

        return (monthly_live + monthly_logged) >= budget_cap
    except Exception as exc:
        if getattr(settings, "SURREALDB_OFFLINE", False):
            logger.warning("[Budget Check] Offline budget evaluation failed; allowing local-only request: %s", exc)
            return False
        logger.exception("[Budget Check] Budget evaluation failed; denying production request")
        return True


def _enforce_distributed_rate_limit(
    surreal_key: str,
    cache_key: str,
    max_requests: int,
    window_seconds: int = 60,
) -> bool:
    """Enforce rate limit via SurrealDB in production, or local cache in debug/offline mode."""
    if not getattr(settings, "DEBUG", False) and not getattr(settings, "SURREALDB_OFFLINE", False):
        try:
            from extractor import surreal_db

            return bool(
                surreal_db.check_rate_limit_atomic(
                    surreal_key,
                    max_requests=max_requests,
                    window_seconds=window_seconds,
                )
            )
        except Exception as surreal_err:
            logger.warning("[RateLimit] SurrealDB distributed rate limit error for %s: %s", surreal_key, surreal_err)
            return False

    from django.core.cache import cache

    try:
        if cache.add(cache_key, 1, window_seconds):
            rl_count = 1
        else:
            try:
                rl_count = cache.incr(cache_key)
            except ValueError:
                cache.set(cache_key, 1, window_seconds)
                rl_count = 1
        return rl_count <= max_requests
    except Exception as exc:
        logger.debug("[RateLimit] Cache backend error, falling back to SurrealDB: %s", exc)
        try:
            from extractor import surreal_db

            return bool(
                surreal_db.check_rate_limit_atomic(
                    surreal_key,
                    max_requests=max_requests,
                    window_seconds=window_seconds,
                )
            )
        except Exception as surreal_err:
            logger.warning("[RateLimit] SurrealDB fallback error for %s: %s", surreal_key, surreal_err)
            return False


def _safe_metadata_source_link(value: object) -> str:
    """Return only absolute HTTPS metadata links safe for a document anchor.

    Cleartext http:// and private/internal hosts are rejected: the value is
    rendered as a clickable source link and may originate from LLM output.
    """
    source_link = str(value or "").strip()
    parsed_url = urlparse(source_link)
    if parsed_url.scheme != "https" or not parsed_url.netloc:
        return ""
    hostname = (parsed_url.hostname or "").lower()
    if hostname in {"localhost", "metadata.google.internal"} or hostname.endswith(".internal"):
        return ""
    # Literal-IP hosts bypass the name checks: block private/loopback/link-local
    # targets so LLM-influenced metadata cannot render internal-service links.
    # inet_aton normalization catches shorthand forms browsers still resolve —
    # "127.1", "2130706433", "0x7f.1" all mean 127.0.0.1 (AUD-429).
    import socket

    try:
        addr = ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        try:
            addr = ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(hostname)))
        except OSError, ValueError:
            return source_link
    if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
        return ""
    return source_link


def get_request_actor_id(request) -> str:
    """Return the durable Supabase subject in production, not a local Django PK."""
    if not request.user.is_authenticated:
        return ""
    if getattr(settings, "SURREALDB_OFFLINE", False):
        return str(request.user.id)
    supabase_id = request.session.get("supabase_user_id")
    if not supabase_id:
        # Falling back to the Django PK can never match stored Supabase
        # uploaded_by_id values — owners would be locked out of their own
        # documents. Log so the session anomaly is diagnosable (AUD-377).
        logger.warning("[Auth] supabase_user_id missing from session for user pk=%s", request.user.pk)
    return str(supabase_id or request.user.id)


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


def _is_doc_owner_or_staff(doc, request) -> bool:
    """Canonical document-ownership predicate shared by all view paths.

    Accepts a raw SurrealDB dict or a wrapped document. Staff/superuser
    always pass; owners match on either the durable actor id
    (``get_request_actor_id``) or the local Django pk fallback, plus the
    resolved ``uploaded_by`` User object for wrapped docs.
    """
    if request.user.is_staff or request.user.is_superuser:
        return True
    if isinstance(doc, dict):
        uploaded_by_id = doc.get("uploaded_by_id")
        uploaded_by = None
    else:
        uploaded_by_id = getattr(doc, "uploaded_by_id", None)
        uploaded_by = getattr(doc, "uploaded_by", None)
    actor_id = get_request_actor_id(request)
    django_pk = str(getattr(request.user, "id", "") or "")
    if uploaded_by_id and str(uploaded_by_id) in (actor_id, django_pk):
        return True
    return uploaded_by is not None and uploaded_by == request.user


def _get_authorized_wrapped_doc(request, doc_uuid, allow_unowned: bool = False):
    """
    Fetch a raw SurrealDB document by UUID, wrap it with Django user mappings,
    and verify user ownership / staff authorization.
    Returns (raw_doc, doc_wrapped, is_authorized, users_map).
    """
    raw_doc = surreal_db.get_document(doc_uuid)
    if not raw_doc:
        return None, None, False, {}

    uid = raw_doc.get("uploaded_by_id")
    users_map = _build_users_map([uid], fallback_user=request.user)
    doc = _wrap_surreal_doc(raw_doc, users_map)

    # "Unowned" must key off the recorded owner id, not the resolved User:
    # uploaded_by is None whenever the owner key cannot be mapped to a Django
    # user (e.g. another tenant's Supabase subject), which would otherwise
    # make allow_unowned=True grant access to every other user's document.
    is_unowned = not raw_doc.get("uploaded_by_id")
    is_authorized = _is_doc_owner_or_staff(doc, request) or (allow_unowned and is_unowned)
    return raw_doc, doc, is_authorized, users_map
