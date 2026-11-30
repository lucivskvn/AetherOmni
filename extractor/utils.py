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

"""Compatibility facade for cross-cutting helpers plus audit logging.

Owned here: ``format_datetime``, route/header/knative constants,
``AuditEvent``/``log_audit_event``/``broadcast_status_change``, and URL
validation. Domain symbols are re-exported from their canonical satellite
modules (``currency``, ``file_ingest``, ``file_markup``, ``export_generators``,
``request_utils``, ``llm_gateway``, ``rag``) so ``extractor.utils.X`` and
``mock.patch("extractor.utils.X")`` keep working for legacy call sites.
New code should import from the satellite module directly — this module is
not a second public API.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC
from typing import Any

logger = logging.getLogger(__name__)

ISO_8601_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def format_datetime(dt) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC)
    return dt.strftime(ISO_8601_FORMAT)


# ── URL and Route Constants ───────────────────────────────────────────────────
ROUTE_PW_CHANGE_DONE = "password_change_done"

# ── HTTP Header Constants ───────────────────────────────────────────────────
HEADER_X_CONTENT_TYPE_OPTIONS = "X-Content-Type-Options"
HEADER_CACHE_PRIVATE_NO_TRANSFORM = "private, no-transform"
HEADER_X_REQUESTED_WITH = "x-requested-with"
VALUE_XML_HTTP_REQUEST = "XMLHttpRequest"

# ── Setting & Configuration Constants ─────────────────────────────────────────
KEY_CSRF_TRUSTED_ORIGINS = "csrf_trusted_origins"

# ── Knative scaling annotation constants ──────────────────────────────────────
KNATIVE_MIN_SCALE = "autoscaling.knative.dev/minScale"
KNATIVE_MAX_SCALE = "autoscaling.knative.dev/maxScale"

# ── Re-exports from file satellites (canonical modules, not the file_utils
# facade, to avoid a facade-of-facades hop) ────────────────────────────────────
from extractor.currency import format_localized_cost, get_locale_currency_details
from extractor.export_generators import (
    generate_curated_csv_bundle,
    generate_curated_sqlite_bundle,
    generate_curated_zip_bundle,
    generate_sft_dataset_pairs,
    generate_sft_jsonl_bundle,
)
from extractor.file_ingest import (
    calculate_file_sha256,
    convert_csv_local_to_markdown,
    convert_excel_local_to_markdown,
    convert_json_local_to_markdown,
    convert_pdf_local_to_markdown,
    convert_txt_local_to_markdown,
)
from extractor.file_markup import clean_html_content, render_markdown_to_html

# ── Re-exports from llm_gateway.py ────────────────────────────────────────────
from extractor.llm_gateway import (
    APPLICATION_JSON,
    GEMINI_API_KEY_ERROR,
    MODEL_GEMINI_FLASH_LITE,
    PREFIX_GOOGLE,
    PROCESS_DOCUMENT_TASK,
    REEMBED_DOCUMENT_TASK,
    VIDEO_FILE_EXTENSIONS,
    VIDEO_MIME_TYPES,
    BudgetExceededException,
    GeminiProcessingError,
    UnifiedResponse,
    calculate_gemini_cost,
    calculate_openrouter_cost,
    check_budget_and_api_limit,
    execute_with_backoff,
    generate_llm_content_unified,
    run_stage1_multimodal_ocr,
    run_stage2_editorial_refinement,
)

# ── Re-exports from rag.py ────────────────────────────────────────────────────
from extractor.rag import (
    chunk_document_semantically,
    generate_surreal_embeddings,
    query_semantic_knowledge_rag,
)
from extractor.request_utils import get_client_ip

# ── Dual-Write Audit Log Helper ──────────────────────────────────────────────


@dataclass
class AuditEvent:
    """Encapsulates data for an audit log entry."""

    action: str
    user: Any = None
    document: Any = None
    details: str = ""
    ip_address: str | None = None
    metadata: dict | None = None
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


def _resolve_audit_doc_uuid(document: Any) -> str | None:
    if not document:
        return None
    if hasattr(document, "uuid"):
        return str(document.uuid)
    if isinstance(document, dict):
        return document.get("doc_uuid")
    return None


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
    Dual-write audit log to both SQLite (Django ORM) and SurrealDB.
    Failures in either leg are logged but do not raise to avoid disrupting the main flow.
    """
    from django.conf import settings

    from extractor.models import AuditLog

    # Leg 1: Django ORM → SQLite. This table is only read in offline mode —
    # production audit reads go to SurrealDB — so skip the wasted INSERT and
    # its unbounded growth in production (AUD-265).

    if getattr(settings, "SURREALDB_OFFLINE", False) or getattr(settings, "DEBUG", False):
        _write_sqlite_audit(event, AuditLog)

    # Leg 2: SurrealDB audit_logs table
    try:
        from extractor import surreal_db

        user_id = _resolve_audit_user_id(event)
        doc_uuid = _resolve_audit_doc_uuid(event.document)

        surreal_db.log_audit(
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
        import json
        import urllib.request

        # Use Supabase Realtime HTTP broadcast REST endpoint. The channel is
        # public (anon key), so scope the topic per owner — a shared topic would
        # leak every tenant's document UUIDs, statuses, and owner IDs to any
        # subscriber. Unowned (public-corpus) documents use the shared topic.
        owner_topic = (str(owner_id).strip() if owner_id else "") or "shared"
        broadcast_url = f"{supabase_url.rstrip('/')}/realtime/v1/api/broadcast"
        validate_url_scheme(broadcast_url)
        payload = json.dumps(
            {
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
            }
        ).encode("utf-8")

        app_ver = getattr(settings, "APP_VERSION", "unknown")
        req = urllib.request.Request(
            broadcast_url,
            data=payload,
            headers={
                "apikey": supabase_key,
                "Authorization": f"Bearer {supabase_key}",
                "Content-Type": APPLICATION_JSON,
                "User-Agent": f"AetherOmni-RealtimeClient/{app_ver}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as response:  # nosec B310 nosemgrep
            logger.debug("[Broadcast] Status '%s' sent for doc %s: %s", status, doc_uuid, response.status)
    except Exception as exc:
        # Never crash a task because Supabase is unavailable
        logger.warning("[Broadcast] Failed to broadcast status '%s' for doc %s: %s", status, doc_uuid, exc)


__all__ = [
    "APPLICATION_JSON",
    "GEMINI_API_KEY_ERROR",
    "KNATIVE_MAX_SCALE",
    "KNATIVE_MIN_SCALE",
    "MODEL_GEMINI_FLASH_LITE",
    "PREFIX_GOOGLE",
    "PROCESS_DOCUMENT_TASK",
    "REEMBED_DOCUMENT_TASK",
    "VIDEO_FILE_EXTENSIONS",
    "VIDEO_MIME_TYPES",
    "AuditEvent",
    "BudgetExceededException",
    "GeminiProcessingError",
    "UnifiedResponse",
    "broadcast_status_change",
    "calculate_file_sha256",
    "calculate_gemini_cost",
    "calculate_openrouter_cost",
    "check_budget_and_api_limit",
    "chunk_document_semantically",
    "clean_html_content",
    "convert_csv_local_to_markdown",
    "convert_excel_local_to_markdown",
    "convert_json_local_to_markdown",
    "convert_pdf_local_to_markdown",
    "convert_txt_local_to_markdown",
    "execute_with_backoff",
    "format_localized_cost",
    "generate_curated_csv_bundle",
    "generate_curated_sqlite_bundle",
    "generate_curated_zip_bundle",
    "generate_llm_content_unified",
    "generate_sft_dataset_pairs",
    "generate_sft_jsonl_bundle",
    "generate_surreal_embeddings",
    "get_client_ip",
    "get_locale_currency_details",
    "log_audit_event",
    "query_semantic_knowledge_rag",
    "render_markdown_to_html",
    "run_stage1_multimodal_ocr",
    "run_stage2_editorial_refinement",
    "validate_url_scheme",
]
