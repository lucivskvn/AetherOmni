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

"""Owned helpers for cross-cutting concerns plus audit logging.

Owns ``format_datetime``, route/header/knative constants,
``AuditEvent``/``log_audit_event``/``broadcast_status_change``, and URL
validation. Domain symbols live in their canonical satellite modules
(``currency``, ``documents.file_ingest``, ``documents.file_markup``,
``documents.export_generators``, ``request_utils``, ``llm.llm_gateway``,
``rag``, ``documents.document_chunking``, ``task_state``) — import them from
there, not through this module.

Error contract: helpers degrade-and-log by default (audit broadcasts, status
notifications never break the caller's flow); URL/validation helpers raise
``ValueError`` on contract violations.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from extractor.request_utils import APPLICATION_JSON
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import AuditActionValue

if TYPE_CHECKING:
    from extractor.documents.document_projection import DocumentLike

logger = logging.getLogger(__name__)

ISO_8601_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def format_datetime(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC)
    return dt.strftime(ISO_8601_FORMAT)


def parse_datetime(val: Any) -> datetime | None:
    """Parse a stored timestamp; returns None on missing/malformed input.

    Callers must choose their own fallback — silently substituting "now" for a
    corrupt timestamp misattributes spend months and expiry windows.
    """
    if not val:
        return None
    if isinstance(val, datetime):
        # Naive objects must not pass through unnormalized — every string path
        # below forces UTC, and mixed naive/aware comparisons downstream (the
        # dashboard sort, projection epoch sentinels) raise TypeError.
        return val if val.tzinfo is not None else val.replace(tzinfo=UTC)
    try:
        return datetime.strptime(val, ISO_8601_FORMAT).replace(tzinfo=UTC)
    except ValueError, TypeError:
        try:
            from django.utils.dateparse import parse_datetime as django_parse

            parsed = django_parse(val)
            if parsed:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                return cast(datetime | None, parsed)
        except ValueError, TypeError, AttributeError:
            pass
    logger.debug("[Time] Unparseable timestamp value: %r", val)
    return None


# ── URL and Route Constants ───────────────────────────────────────────────────
ROUTE_PW_CHANGE_DONE = "password_change_done"

# ── HTTP Header Constants ───────────────────────────────────────────────────
HEADER_X_CONTENT_TYPE_OPTIONS = "X-Content-Type-Options"
HEADER_CACHE_PRIVATE_NO_TRANSFORM = "private, no-transform"
HEADER_X_REQUESTED_WITH = "x-requested-with"
VALUE_XML_HTTP_REQUEST = "XMLHttpRequest"

# ── Setting & Configuration Constants ─────────────────────────────────────────
# KEY_CSRF_TRUSTED_ORIGINS is owned by extractor.request_utils; import it there.

# ── Knative scaling annotation constants ──────────────────────────────────────
KNATIVE_MIN_SCALE = "autoscaling.knative.dev/minScale"
KNATIVE_MAX_SCALE = "autoscaling.knative.dev/maxScale"

# ── Dual-Write Audit Log Helper ──────────────────────────────────────────────


@dataclass
class AuditEvent:
    """Encapsulates data for an audit log entry."""

    action: AuditActionValue
    user: Any = None
    document: DocumentLike = None
    details: str = ""
    ip_address: str | None = None
    metadata: dict[str, Any] | None = None
    actor_id: str | None = None


def _resolve_audit_user_id(event: AuditEvent) -> str:
    if event.actor_id:
        return str(event.actor_id)
    if event.user and hasattr(event.user, "id"):
        uid = getattr(event.user, "id", None)
        # AnonymousUser/unsaved users expose .id = None; str(None) would
        # persist the literal "None" as a tenant key (AUD-266).
        if uid is not None:
            return str(uid)
    if event.user:
        return str(event.user)
    return "system"


def _resolve_audit_doc_uuid(document: DocumentLike) -> str | None:
    if not document:
        return None
    from extractor.documents.document_projection import extract_clean_doc_uuid

    return extract_clean_doc_uuid(document) or None


def _write_sqlite_audit(event: AuditEvent, audit_log_model) -> None:
    """Persist one audit event to the Django ORM leg, never raising."""
    try:
        # Keep parity with the SurrealDB leg: fall back to metadata.details
        # when the event carries no plain details, and record the actor id
        # when no Django user object is linked so offline audit rows stay
        # attributable.
        details = event.details
        meta = event.metadata or {}
        if not details and meta.get("details"):
            details = str(meta["details"])
        has_user = bool(event.user and hasattr(event.user, "pk"))
        if not has_user and event.actor_id:
            details = f"{details} [actor_id={event.actor_id}]".strip()
        audit_log_model.objects.create(
            user=event.user if has_user else None,
            action=event.action,
            document=event.document if hasattr(event.document, "pk") else None,
            details=details,
            ip_address=event.ip_address,
        )
    except Exception as exc:
        logger.warning("[AuditLog] Failed to write SQLite audit entry: %s", exc)


def log_audit_event(event: AuditEvent) -> None:
    """
    Write an audit event to SurrealDB, plus SQLite (Django ORM) only when
    offline or DEBUG — the SQLite leg is offline/debug-only and SurrealDB is
    the sole production audit authority. Failures in either leg are logged
    but do not raise to avoid disrupting the main flow.
    """
    from django.conf import settings

    from extractor.models import AuditLog

    # Leg 1: Django ORM → SQLite. This table is only read in offline mode —
    # production audit reads go to SurrealDB — so skip the wasted INSERT and
    # its unbounded growth in production (AUD-265).

    if is_offline() or getattr(settings, "DEBUG", False):
        _write_sqlite_audit(event, AuditLog)

    # Leg 2: SurrealDB audit_logs table
    try:
        from extractor import surreal_db

        user_id = _resolve_audit_user_id(event)
        doc_uuid = _resolve_audit_doc_uuid(event.document)

        surreal_db.insert_audit_log_row(
            action=event.action,
            user_id=user_id,
            doc_uuid=doc_uuid,
            metadata=event.metadata or {"details": event.details},
            ip_address=event.ip_address or "",
        )
    except Exception as exc:
        logger.warning("[AuditLog] Failed to write SurrealDB audit entry: %s", exc)


# ── Supabase Realtime Broadcast Helper ────────────────────────────────────────


def validate_url_scheme(url: str) -> None:
    """
    Validates that a URL scheme is secure (strictly https in production, and http/https in debug/test).
    Raises ValueError if validation fails.
    """
    from django.conf import settings

    if not url.startswith(("http://", "https://")):  # NOSONAR python:S5332 -- Protocol scheme validator
        raise ValueError("Invalid URL scheme. Only http and https schemes are permitted.")
    # Fail closed: an unset DEBUG flag must not silently permit http:// in
    # what may be a production context.
    if not getattr(settings, "DEBUG", False) and url.startswith(
        "http://"
    ):  # NOSONAR python:S5332 -- Enforcement of https in production
        raise ValueError("Insecure URL scheme. Production environments require https.")


def realtime_owner_topic(owner_id: str | None) -> str:
    """Derive the opaque realtime topic token for an owner identity.

    The Realtime channel is public — any holder of the anon key can subscribe
    to any topic name — so embedding the raw owner subject-UUID in the topic
    would let anyone who learns a victim's UUID observe their private-corpus
    activity timing (round-11 F1). The token is a keyed HMAC: an unsalted
    digest would be trivially recomputable from the UUID, while keying on the
    server-side secret keeps topics unguessable. Stable across restarts so
    clients resubscribe to the same topic; empty input maps to the shared
    public-corpus token.
    """
    import hashlib
    import hmac

    from django.conf import settings

    token = str(owner_id).strip() if owner_id else ""
    if not token:
        return "shared"
    digest = hmac.new(
        str(settings.SECRET_KEY).encode("utf-8"),
        f"realtime-topic:{token}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"o-{digest[:32]}"


def broadcast_status_change(doc_uuid: str, status: str, owner_id: str | None = None) -> None:
    """
    Broadcast a document status change event over Supabase Realtime.
    Gracefully handles missing/invalid Supabase credentials without crashing.
    This is a fire-and-forget helper — failures are logged only.
    """
    from django.conf import settings

    supabase_url = getattr(settings, "SUPABASE_URL", "")
    supabase_key = getattr(settings, "SUPABASE_PUBLIC_KEY", "")

    if not supabase_url or not supabase_key:
        # Supabase not configured — silent no-op (local dev or minimal stack)
        return

    try:
        from extractor import http_utils

        # Use Supabase Realtime HTTP broadcast REST endpoint. The channel is
        # public (anon key), so scope the topic per owner — a shared topic would
        # leak every tenant's document UUIDs, statuses, and owner IDs to any
        # subscriber. Unowned (public-corpus) documents use the shared topic.
        owner_topic = realtime_owner_topic(owner_id)
        broadcast_url = f"{supabase_url.rstrip('/')}/realtime/v1/api/broadcast"
        validate_url_scheme(broadcast_url)

        app_ver = getattr(settings, "APP_VERSION", "unknown")
        response = http_utils.request(
            "POST",
            broadcast_url,
            headers={
                "apikey": supabase_key,
                "Authorization": f"Bearer {supabase_key}",
                "Content-Type": APPLICATION_JSON,
                "User-Agent": f"KORDA-RealtimeClient/{app_ver}",
            },
            json_body={
                "messages": [
                    {
                        "topic": f"document-updates:{owner_topic}",
                        "event": "status-changed",
                        # The Realtime channel is public: any holder of the anon
                        # key can subscribe to any topic name, so topic-scoping is
                        # not authorization. Keep the payload a content-free hint —
                        # clients only need a wake-up signal and fetch real state
                        # through the authenticated polling endpoint. Do not add
                        # doc_uuid/owner_id identifiers here without first
                        # enabling Supabase Realtime private-channel authorization.
                        "payload": {"status": status},
                    }
                ]
            },
            timeout=3,
        )
        logger.debug("[Broadcast] Status '%s' sent for doc %s: %s", status, doc_uuid, response.status_code)
    except Exception as exc:
        # Never crash a task because Supabase is unavailable
        logger.warning("[Broadcast] Failed to broadcast status '%s' for doc %s: %s", status, doc_uuid, exc)


__all__ = [
    "HEADER_CACHE_PRIVATE_NO_TRANSFORM",
    "HEADER_X_CONTENT_TYPE_OPTIONS",
    "HEADER_X_REQUESTED_WITH",
    "ISO_8601_FORMAT",
    "KNATIVE_MAX_SCALE",
    "KNATIVE_MIN_SCALE",
    "ROUTE_PW_CHANGE_DONE",
    "AuditEvent",
    "broadcast_status_change",
    "format_datetime",
    "log_audit_event",
    "parse_datetime",
    "validate_url_scheme",
]
