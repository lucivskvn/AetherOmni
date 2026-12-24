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

"""Audit-log read pipeline: offline ORM + SurrealDB query/parse/filter views."""

from __future__ import annotations

import datetime
import json
import logging
from typing import Any, NamedTuple

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

import extractor.views.view_common as view_common
from extractor import surreal_db
from extractor.document_record import AuditLogRecord, DocumentRecord
from extractor.models import AuditAction, AuditLog
from extractor.request_utils import is_staff_or_admin
from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)


class ParsedAuditLogEntry(NamedTuple):
    """Normalized SurrealDB audit row for template rendering."""

    id: object
    user: object
    action: str
    document: object
    details: str
    ip_address: str
    created_at: datetime.datetime | None
    timestamp: datetime.datetime | None


class DeletedAuditDocument(NamedTuple):
    """Display stand-in for a document purged after its audit rows were written."""

    uuid: str
    original_filename: str


AUDIT_ACTION_CHOICES = (
    (AuditAction.LOGIN, "Login"),
    (AuditAction.LOGIN_FAILED, "Login failed"),
    (AuditAction.LOGOUT, "Logout"),
    (AuditAction.UPLOAD, "Upload fresh"),
    (AuditAction.UPLOAD_CACHED, "Upload cached"),
    (AuditAction.EXTRACTION_START, "Pipeline started"),
    (AuditAction.EXTRACTION_COMPLETED, "Pipeline completed"),
    (AuditAction.EXTRACTION_FAILED, "Pipeline failed"),
    (AuditAction.DELETE, "Delete document"),
    (AuditAction.PURGE_ALL, "Purge all records"),
    (AuditAction.DOCUMENT_EDITED, "Document edited"),
    (AuditAction.DOCUMENT_REQUEUED, "Document requeued"),
    (AuditAction.DOCUMENT_CANCELLED, "Document cancelled"),
    (AuditAction.SYSTEM_CONTROL, "System control"),
    (AuditAction.EXPORT, "Export dataset"),
)
AUDIT_ACTION_ALIASES = {
    "UPLOAD_FRESH": AuditAction.UPLOAD,
    "PIPELINE_STARTED": AuditAction.EXTRACTION_START,
    "PIPELINE_COMPLETED": AuditAction.EXTRACTION_COMPLETED,
    "PIPELINE_FAILED": AuditAction.EXTRACTION_FAILED,
    "DELETE_DOCUMENT": AuditAction.DELETE,
    "PURGE_ALL_RECORDS": AuditAction.PURGE_ALL,
}

# Filtered SurrealDB scans paginate backwards to completeness (AUD-313 root
# cause), so matches anywhere in the table are reachable — cap only the
# display list so a broad staff search cannot emit a multi-thousand-row page.
AUDIT_LOG_DISPLAY_LIMIT = 500


def normalize_audit_action(action: str | None) -> str:
    """Return the canonical audit action for current and legacy ledger entries."""
    normalized = str(action or "").strip().upper().replace("-", "_").replace(" ", "_")
    return AUDIT_ACTION_ALIASES.get(normalized, normalized)


def _get_offline_audit_logs(request, is_staff_or_superuser, action_filter, user_query, search_query):
    if is_staff_or_superuser:
        logs_qs = AuditLog.objects.all().select_related("user", "document")
    else:
        logs_qs = AuditLog.objects.filter(user=request.user).select_related("user", "document")

    if action_filter:
        # Audit records are immutable and older deployments wrote legacy
        # aliases (DELETE_DOCUMENT for DELETE, PIPELINE_STARTED for
        # EXTRACTION_START, …). Match every variant normalizing to the
        # requested canonical action — parity with the Surreal path's
        # row-side normalize_audit_action (T12-C1).
        action_q = Q()
        for variant, canonical in AUDIT_ACTION_ALIASES.items():
            if canonical == action_filter:
                action_q |= Q(action__iexact=variant)
        logs_qs = logs_qs.filter(Q(action__iexact=action_filter) | action_q)
    if is_staff_or_superuser and user_query:
        logs_qs = logs_qs.filter(user__username__icontains=user_query)
    if search_query:
        logs_qs = logs_qs.filter(
            Q(details__icontains=search_query)
            | Q(ip_address__icontains=search_query)
            | Q(document__original_filename__icontains=search_query)
            | Q(document__title__icontains=search_query)
            | Q(document__publisher__icontains=search_query)
            | Q(document__publication_year__icontains=search_query)
            | Q(document__doi__icontains=search_query)
        )

    # Parity with the Surreal path: over-fetch one past the display limit so
    # the shared truncation slice can detect and disclose — a divergent
    # smaller cap here truncated silently at 200 with no signal at all.
    logs = list(logs_qs.distinct().order_by("-created_at")[: AUDIT_LOG_DISPLAY_LIMIT + 1])
    return {
        "logs": logs,
        "action_choices": AUDIT_ACTION_CHOICES,
        "selected_action": action_filter,
        "selected_user": user_query if is_staff_or_superuser else "",
        "search_query": search_query,
    }


def _parse_surreal_audit_details(raw_log: AuditLogRecord) -> str:
    """Return human-readable details from current and historical audit rows."""
    details = raw_log.get("details", "")
    metadata = raw_log.get("metadata")
    if details or not metadata:
        return str(details)
    if isinstance(metadata, dict):
        return str(metadata.get("details", ""))
    if not isinstance(metadata, str):
        return ""
    try:
        decoded_metadata = json.loads(metadata)
    except json.JSONDecodeError:
        return metadata
    return str(decoded_metadata.get("details", "") if isinstance(decoded_metadata, dict) else metadata)


def _get_surreal_audit_document(raw_log: AuditLogRecord, users_map, docs_map=None):
    document_id = raw_log.get("doc_uuid")
    if not document_id:
        return None
    if docs_map is not None:
        raw_document = docs_map.get(document_id)
    else:
        raw_document = surreal_db.get_document(document_id)
    if raw_document:
        return view_common.wrap_surreal_doc(raw_document, users_map)
    # If the document was deleted or purged, provide a fallback object so Target File displays gracefully
    return DeletedAuditDocument(uuid=str(document_id), original_filename=f"Deleted Document ({str(document_id)[:8]})")


def _parse_surreal_audit_log(raw_log: AuditLogRecord | None, users_map, docs_map=None) -> ParsedAuditLogEntry | None:
    if not raw_log:
        return None
    ts = raw_log.get("timestamp")
    ts_parsed: datetime.datetime | None
    if ts and isinstance(ts, str):
        try:
            ts_parsed = datetime.datetime.strptime(ts, view_common.ISO_8601_FORMAT).replace(tzinfo=datetime.UTC)
        except ValueError:
            ts_parsed = view_common.parse_datetime(ts)
    else:
        ts_parsed = view_common.parse_datetime(ts)

    uid = raw_log.get("user_id")
    u = users_map.get(uid) if uid else None

    return ParsedAuditLogEntry(
        id=raw_log.get("id", ""),
        user=u,
        action=normalize_audit_action(raw_log.get("action")),
        document=_get_surreal_audit_document(raw_log, users_map, docs_map=docs_map),
        details=_parse_surreal_audit_details(raw_log),
        ip_address=str(raw_log.get("ip_address", "")),
        created_at=ts_parsed,
        timestamp=ts_parsed,
    )


def _audit_search_text(value: Any) -> str:
    # SurrealDB fields are schema-less: a non-string value would make
    # ``sq in <int>`` raise TypeError and degrade the whole page to the
    # offline mirror — the same hazard _filter_dashboard_docs guards.
    return str(value).lower() if value is not None else ""


def _filter_audit_logs(logs, is_staff_or_superuser, action_filter, user_query, search_query):
    if action_filter:
        logs = [log_item for log_item in logs if normalize_audit_action(log_item.action) == action_filter]

    if is_staff_or_superuser and user_query:
        logs = [
            log_item
            for log_item in logs
            if log_item.user and user_query.lower() in _audit_search_text(getattr(log_item.user, "username", ""))
        ]

    if search_query:
        sq = search_query.lower()
        logs = [
            log_item
            for log_item in logs
            if sq in _audit_search_text(log_item.details)
            or sq in _audit_search_text(log_item.ip_address)
            or (log_item.document and sq in _audit_search_text(getattr(log_item.document, "original_filename", "")))
            or (log_item.document and sq in _audit_search_text(getattr(log_item.document, "title", "")))
            or (log_item.document and sq in _audit_search_text(getattr(log_item.document, "publisher", "")))
            or (log_item.document and sq in _audit_search_text(getattr(log_item.document, "publication_year", "")))
            or (log_item.document and sq in _audit_search_text(getattr(log_item.document, "doi", "")))
        ]
    return logs


def _build_audit_docs_map(raw_logs: list[AuditLogRecord]) -> dict[str, DocumentRecord]:
    """Retrieve and map documents for the given audit logs in a single batch query."""
    doc_uuids = list({doc_uuid for raw_log in raw_logs if (doc_uuid := raw_log.get("doc_uuid"))})
    if not doc_uuids:
        return {}

    raw_docs = surreal_db.get_documents(doc_uuids)
    docs_map = {}
    for d in raw_docs:
        if not d:
            continue
        doc_uuid = d.get("doc_uuid")
        if doc_uuid:
            docs_map[doc_uuid] = d
            docs_map[str(doc_uuid)] = d
        doc_id = d.get("id")
        if doc_id:
            docs_map[doc_id] = d
            docs_map[str(doc_id)] = d
    return docs_map


# Cursor-pagination page size for the deepening filtered scan. Smaller pages
# round-trip more often; larger pages over-fetch rows past the match horizon.
_AUDIT_SCAN_PAGE = 500

# Absolute scan-volume safety valve for filtered deepening. The scan is
# match-terminated in practice — this bound exists so a pathological table
# can never turn one staff search into an unbounded round-trip loop, and the
# boundedness disclosure stays honest when it trips. At 500 rows/page this
# is 100 pages of scanning, orders of magnitude beyond any plausible audit
# volume for this product's lifecycle.
_AUDIT_SCAN_HARD_LIMIT = 50_000


def _parse_audit_scan_page(fresh, request, actor_id):
    """Parse one deepening-scan page into display entries, batching the user
    and document lookups for just this page's rows."""
    user_ids = {row.get("user_id") for row in fresh if row.get("user_id")}
    users_map = view_common.build_users_map(user_ids, fallback_user=request.user)
    if actor_id:
        users_map[actor_id] = request.user
    docs_map = _build_audit_docs_map(fresh)
    parsed = []
    for raw_log in fresh:
        a = _parse_surreal_audit_log(raw_log, users_map, docs_map=docs_map)
        if a:
            parsed.append(a)
    return parsed


def _scan_audit_logs_filtered(request, audit_user_id, is_staff_or_superuser, action_filter, user_query, search_query):
    """Deepening newest-first scan applying the display predicates during the
    scan, so matches anywhere in the table are reachable (AUD-313 root cause).

    The scan paginates backwards with a strict compound (timestamp, id)
    keyset cursor until it collects one past the display slice (truncation
    stays detectable), the table exhausts, or the hard scan-volume valve
    trips. Strict keyset pagination is lossless and overlap-free however
    large a same-timestamp collision group grows, so no scan-layer dedupe
    exists to get wrong. Filter semantics are byte-identical to the in-Python
    predicates — no SQL filter pushdown — so the scan cannot drift from what
    the template would have rendered.
    """
    matched: list = []
    scanned = 0
    cursor_nano = None
    cursor_id = None
    exhausted = False
    actor_id = view_common.get_request_actor_id(request)

    while len(matched) <= AUDIT_LOG_DISPLAY_LIMIT and scanned < _AUDIT_SCAN_HARD_LIMIT:
        page = surreal_db.list_audit_logs(
            user_id=audit_user_id, limit=_AUDIT_SCAN_PAGE, cursor_nano=cursor_nano, cursor_id=cursor_id
        )
        if not page:
            exhausted = True
            break
        scanned += len(page)
        parsed_page = _parse_audit_scan_page(page, request, actor_id)
        matched.extend(_filter_audit_logs(parsed_page, is_staff_or_superuser, action_filter, user_query, search_query))

        # Both cursor halves pass through type-exact: the engine-computed
        # nanosecond integer (client datetime decode truncates to micros —
        # round-tripping it would drop unseen same-timestamp rows, T12-CR1)
        # and the typed record id.
        cursor_nano = page[-1].get("ts_nano")
        cursor_id = page[-1].get("id")
        exhausted = len(page) < _AUDIT_SCAN_PAGE
        if exhausted or not isinstance(cursor_nano, int) or cursor_id is None:
            break
    return matched, scanned, exhausted


def _get_surreal_audit_logs(request, is_staff_or_superuser, action_filter, user_query, search_query):
    audit_user_id = None if is_staff_or_superuser else view_common.get_request_actor_id(request)
    # Filter actions after normalizing legacy ledger values. This keeps old,
    # immutable entries discoverable while all new writes remain canonical.
    # Filtered scans deepen backwards through time until the display slice is
    # saturated or the table exhausts — matches beyond a fixed fetch window
    # are no longer invisible (AUD-313 root-cause lane).
    # Over-fetch by one past the display slice: an exact-limit SQL cap would
    # make truncation structurally undetectable (len can never exceed it).
    filters_active = bool(action_filter or user_query or search_query)

    if not filters_active:
        row_limit = AUDIT_LOG_DISPLAY_LIMIT + 1
        raw_logs = surreal_db.list_audit_logs(user_id=audit_user_id, limit=row_limit)

        user_ids = {raw_log.get("user_id") for raw_log in raw_logs if raw_log.get("user_id")}
        users_map = view_common.build_users_map(user_ids, fallback_user=request.user)
        actor_id = view_common.get_request_actor_id(request)
        if actor_id:
            users_map[actor_id] = request.user

        docs_map = _build_audit_docs_map(raw_logs)

        logs = []
        for raw_log in raw_logs:
            a = _parse_surreal_audit_log(raw_log, users_map, docs_map=docs_map)
            if a:
                logs.append(a)
        scan_window_bounded = False
        scan_window_size = row_limit
    else:
        logs, scanned, exhausted = _scan_audit_logs_filtered(
            request, audit_user_id, is_staff_or_superuser, action_filter, user_query, search_query
        )
        # The scan is complete unless the hard volume valve tripped — the
        # disclosure distinguishes an exhaustive scan from a bounded one, so a
        # sparse filtered result never reads as false-negative assurance.
        scan_window_bounded = not exhausted
        scan_window_size = scanned

    return {
        "logs": logs,
        "action_choices": AUDIT_ACTION_CHOICES,
        "selected_action": action_filter,
        "selected_user": user_query if is_staff_or_superuser else "",
        "search_query": search_query,
        "scan_window_bounded": scan_window_bounded,
        "scan_window_size": scan_window_size,
    }


@method_decorator(never_cache, name="dispatch")
class AuditLogListView(LoginRequiredMixin, View):
    """
    Renders the secure, premium glassmorphic system audit trail.
    Standard users see only their own logs, while superusers and staff members see all logs.
    Enables quick action filtering, search index, and complete traceability.
    """

    def get(self, request: HttpRequest) -> HttpResponse:
        is_staff_or_superuser = is_staff_or_admin(request.user)
        action_filter = normalize_audit_action(request.GET.get("action", ""))
        if action_filter and action_filter not in dict(AUDIT_ACTION_CHOICES):
            action_filter = ""
        user_query = request.GET.get("user", "").strip()
        search_query = request.GET.get("q", "").strip()
        try:
            if is_offline():
                context = _get_offline_audit_logs(
                    request, is_staff_or_superuser, action_filter, user_query, search_query
                )
            else:
                context = _get_surreal_audit_logs(
                    request, is_staff_or_superuser, action_filter, user_query, search_query
                )
        except Exception as exc:
            logger.warning("[Audit Logs] Failed to retrieve SurrealDB logs, falling back to local store: %s", exc)
            # Surface the degraded store: in production the Django AuditLog
            # mirror can be empty/stale, and "no logs" would look like a clean
            # trail rather than a backend failure (AUD-314).
            messages.warning(
                request,
                "The primary audit store is unavailable; showing the local mirror, which may be incomplete.",
                # Persistent: the degraded-store condition outlives a 5s
                # auto-dismissal — the incomplete mirror stays visible and the
                # user must retain the reason (CodeRabbit on #598).
                extra_tags="persistent",
            )
            context = _get_offline_audit_logs(request, is_staff_or_superuser, action_filter, user_query, search_query)

        logs = context.get("logs")
        if isinstance(logs, list) and len(logs) > AUDIT_LOG_DISPLAY_LIMIT:
            context["logs"] = logs[:AUDIT_LOG_DISPLAY_LIMIT]
            context["logs_truncated"] = True
            context["logs_display_limit"] = AUDIT_LOG_DISPLAY_LIMIT
        return render(request, "extractor/audit_logs.html", context)
