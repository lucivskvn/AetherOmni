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

"""Document export views: ZIP download and SFT dataset preview."""

from __future__ import annotations

import logging
import secrets
import threading

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.views import View

import extractor.views.view_common as view_common
from extractor.documents.export_generators import (
    generate_curated_csv_bundle,
    generate_curated_sqlite_bundle,
    generate_curated_zip_bundle,
    generate_sft_dataset_pairs,
    generate_sft_jsonl_bundle,
)
from extractor.models import AuditAction
from extractor.request_utils import get_client_ip
from extractor.surreal.surreal_offline_store import is_offline
from extractor.utils import HEADER_CACHE_PRIVATE_NO_TRANSFORM, HEADER_X_CONTENT_TYPE_OPTIONS

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

EXPORT_RATE_LIMIT_MSG = "Export rate limit exceeded. Please wait 60 seconds before trying again."
EXPORT_FAILURE_MSG = "Export generation failed. Please try again later."
EXPORT_BUSY_MSG = "Another export is already in progress for your account. Please wait for it to finish."


# Export lock states: ACQUIRED means this request owns the kv_cache row and
# must release it; BUSY means another export holds it; UNTRACKED means the
# lock backend failed and the export proceeds fail-open WITHOUT owning a row —
# releasing unconditionally would delete the legitimate owner's lock.
_EXPORT_LOCK_ACQUIRED = "acquired"
_EXPORT_LOCK_BUSY = "busy"
_EXPORT_LOCK_UNTRACKED = "untracked"

# Serializes the offline cache.add acquire and the get+delete release so a
# stale owner's compare cannot interleave with a replacement owner's acquire
# (LocMemCache ops are individually atomic but the compound release is not).
_OFFLINE_EXPORT_LOCK_MUTEX = threading.Lock()


def _acquire_export_lock(request) -> tuple[str, str | None]:
    """Single-flight guard: exports fully buffer output in memory, so
    concurrent exports multiply peak RSS several-fold (AUD-345).

    Returns ``(state, token)``: the token is the lock row's ownership value —
    an expired lock can be reclaimed by a newer export, so release must
    compare it rather than deleting whatever row is present.
    """
    key = f"export_inflight_{view_common.get_request_actor_id(request)}"
    token = secrets.token_urlsafe(24)
    # TTL must exceed worst-case generation time for the 1000-doc/64MiB
    # budget, or the lock expires mid-export and a second export can start
    # (AUD-363).

    if not is_offline():
        # LocMemCache is per-process: with multiple Gunicorn workers each has
        # its own lock table, so cache.add cannot exclude concurrent exports.
        # The SurrealDB kv_cache unique index gives a shared atomic check-and-set.
        from extractor import surreal_db

        try:
            if surreal_db.kv_cache_add(key, token, ttl_seconds=900):
                return _EXPORT_LOCK_ACQUIRED, token
            return _EXPORT_LOCK_BUSY, None
        except Exception as exc:
            logger.warning("[ExportLock] Surreal lock backend error; allowing export: %s", exc)
            return _EXPORT_LOCK_UNTRACKED, None
    from django.core.cache import cache

    try:
        with _OFFLINE_EXPORT_LOCK_MUTEX:
            if cache.add(key, token, 900):
                return _EXPORT_LOCK_ACQUIRED, token
        return _EXPORT_LOCK_BUSY, None
    except Exception as exc:
        logger.warning("[ExportLock] Cache backend error; allowing export: %s", exc)
        return _EXPORT_LOCK_UNTRACKED, None


def _release_export_lock(request, token: str | None) -> None:

    if not token:
        return
    key = f"export_inflight_{view_common.get_request_actor_id(request)}"
    try:
        if not is_offline():
            from extractor import surreal_db

            surreal_db.kv_cache_delete_if_value(key, token)
            return
        from django.core.cache import cache

        # Single-process backend: compare before delete so a replacement lock
        # acquired after TTL expiry is not removed by the stale owner. The
        # shared mutex keeps a new owner's cache.add from slipping between the
        # comparison and the delete.
        with _OFFLINE_EXPORT_LOCK_MUTEX:
            if cache.get(key) == token:
                cache.delete(key)
    except Exception as exc:
        logger.debug("[ExportLock] Failed to release export lock: %s", exc)


SFT_PREVIEW_RATE_LIMIT_MSG = "Preview rate limit reached. Please wait a moment before trying again."


def _reserve_export_rate_limit(request) -> bool:
    """Atomically reserves a 60-second export rate limit for both actor and IP keys.
    Returns True if reservation succeeded, or False if rate limit is active."""
    user_key = f"export_ratelimit_{view_common.get_request_actor_id(request)}"
    ip_key = f"export_ratelimit_{get_client_ip(request)}"

    if not getattr(settings, "DEBUG", False) and not is_offline():
        try:
            from extractor import surreal_db

            # Single transaction reserves both keys or neither, so an
            # exhausted IP/actor key cannot burn the other key's quota.
            return bool(
                surreal_db.check_rate_limit_pair_atomic(
                    key1=f"export:{user_key}",
                    max_requests1=1,
                    key2=f"export:{ip_key}",
                    max_requests2=1,
                    window_seconds=60,
                )
            )
        except Exception as exc:
            logger.warning("[ExportRateLimit] SurrealDB multi-key rate limit error: %s", exc)
            return False

    from django.core.cache import cache

    try:
        # cache.add sets key only if it does not exist (atomic in Redis/Memcached/LocMem)
        user_acquired = cache.add(user_key, True, 60)
        ip_acquired = cache.add(ip_key, True, 60)

        if not user_acquired or not ip_acquired:
            # If one key was newly acquired but the other was already locked,
            # clean up the newly set key so reservation fails cleanly without TTL reset
            if user_acquired:
                cache.delete(user_key)
            if ip_acquired:
                cache.delete(ip_key)
            return False
        return True
    except Exception as exc:
        logger.debug("[ExportRateLimit] Cache backend error, falling back to SurrealDB: %s", exc)
        try:
            from extractor import surreal_db

            # Enforce both actor and IP keys like the cache-backed path above;
            # checking only the actor key would leave per-IP export flooding
            # unthrottled during a cache outage. One transaction keeps the
            # reservation all-or-nothing instead of burning the actor slot
            # when the IP key is already exhausted.
            return surreal_db.check_rate_limit_pair_atomic(
                key1=f"export:{user_key}",
                max_requests1=1,
                key2=f"export:{ip_key}",
                max_requests2=1,
                window_seconds=60,
            )
        except Exception as surreal_err:
            logger.warning("[ExportRateLimit] SurrealDB rate limit fallback error: %s", surreal_err)
            return False


class ExportZipView(LoginRequiredMixin, View):
    """
    Curates and builds dynamic ZIP bundle directories sorted by Language and Author,
    bundling metadata manifests and a single 'master_archival_source.md' document.
    """

    def post(self, request: HttpRequest) -> HttpResponse:

        document_ids = [d.strip() for d in request.POST.getlist("selected_documents") if d.strip()][:1000]
        if not document_ids:
            messages.error(request, "No documents selected for export.")
            return redirect("dashboard")

        # Acquire the single-flight lock before consuming a rate-limit slot:
        # a busy rejection must not burn the user's 1/min export quota (AUD-364).
        lock_state, lock_token = _acquire_export_lock(request)
        if lock_state == _EXPORT_LOCK_BUSY:
            messages.error(request, EXPORT_BUSY_MSG)
            return redirect("dashboard")

        try:
            if not _reserve_export_rate_limit(request):
                messages.error(request, EXPORT_RATE_LIMIT_MSG)
                return redirect("dashboard")
            zip_data = generate_curated_zip_bundle(
                document_ids, user=request.user, actor_id=view_common.get_request_actor_id(request)
            )
            view_common.record_view_audit(
                request,
                AuditAction.EXPORT,
                f"Exported {len(document_ids)} documents as ZIP bundle.",
            )
            response = HttpResponse(zip_data, content_type="application/zip")
            response["Content-Disposition"] = (
                f'attachment; filename="curated_literature_archive_{timezone.now().strftime("%Y%m%d%H%M")}.zip"'
            )
            response[HEADER_X_CONTENT_TYPE_OPTIONS] = "nosniff"
            response["Cache-Control"] = HEADER_CACHE_PRIVATE_NO_TRANSFORM
            return response
        except Exception:
            logger.exception("[Export] ZIP bundle generation failed")
            messages.error(request, EXPORT_FAILURE_MSG)
            return redirect("dashboard")
        finally:
            if lock_state == _EXPORT_LOCK_ACQUIRED:
                _release_export_lock(request, lock_token)


def _check_sft_preview_rate_limit(actor_id: str) -> JsonResponse | None:
    """Check SurrealDB (prod) or cache atomic sliding window for SFT preview endpoint."""
    rl_key = f"sft_preview_ratelimit_{actor_id}"
    if not view_common.check_distributed_rate_limit(f"sft:{rl_key}", rl_key, max_requests=10, window_seconds=60):
        logger.warning("[SFTPreviewRateLimit] SurrealDB rate limit fallback error or limit exceeded for %s", rl_key)
        return JsonResponse({"status": "error", "message": SFT_PREVIEW_RATE_LIMIT_MSG}, status=429)
    return None


class SFTDatasetPreviewView(LoginRequiredMixin, View):
    """Returns a JSON payload with SFT prompt-completion dataset preview pairs for a document."""

    def get(self, request: HttpRequest, doc_uuid: str) -> HttpResponse:
        doc_uuid_str = str(doc_uuid) if doc_uuid else ""
        if not doc_uuid_str or len(doc_uuid_str) > 64:
            return JsonResponse({"status": "error", "message": "Invalid document identifier."}, status=400)

        actor_id = view_common.get_request_actor_id(request)
        rl_res = _check_sft_preview_rate_limit(actor_id)
        if rl_res:
            return rl_res

        authorized = view_common.get_authorized_wrapped_doc(request, doc_uuid_str)
        if not authorized.raw_doc:
            return JsonResponse({"status": "error", "message": view_common.DOCUMENT_NOT_FOUND_MSG}, status=404)
        if not authorized.is_authorized:
            return JsonResponse({"status": "error", "message": "Permission denied."}, status=403)

        try:
            pairs = generate_sft_dataset_pairs(
                [doc_uuid],
                user=request.user,
                actor_id=actor_id,
                limit=25,
            )
            return JsonResponse(
                {
                    "status": "success",
                    "count": len(pairs),
                    "pairs": pairs,
                }
            )
        except Exception as exc:
            logger.warning("[SFTPreview] Failed to generate dataset preview: %s", exc)
            return JsonResponse({"error": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)


class ExportSftJsonlView(LoginRequiredMixin, View):
    """Exports structured instruction fine-tuning dataset in Hugging Face / OpenAI JSONL format."""

    def post(self, request: HttpRequest) -> HttpResponse:

        document_ids = [d.strip() for d in request.POST.getlist("selected_documents") if d.strip()][:1000]
        if not document_ids:
            messages.error(request, "No documents selected for SFT JSONL export.")
            return redirect("dashboard")

        # Acquire the single-flight lock before consuming a rate-limit slot:
        # a busy rejection must not burn the user's 1/min export quota (AUD-364).
        lock_state, lock_token = _acquire_export_lock(request)
        if lock_state == _EXPORT_LOCK_BUSY:
            messages.error(request, EXPORT_BUSY_MSG)
            return redirect("dashboard")

        try:
            if not _reserve_export_rate_limit(request):
                messages.error(request, EXPORT_RATE_LIMIT_MSG)
                return redirect("dashboard")
            jsonl_data = generate_sft_jsonl_bundle(
                document_ids,
                user=request.user,
                actor_id=view_common.get_request_actor_id(request),
            )
            view_common.record_view_audit(
                request,
                AuditAction.EXPORT,
                f"Exported {len(document_ids)} documents as SFT JSONL dataset.",
            )
            response = HttpResponse(jsonl_data, content_type="application/x-jsonlines")
            filename = f"sft_dataset_{timezone.now().strftime('%Y%m%d%H%M')}.jsonl"
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
            response[HEADER_X_CONTENT_TYPE_OPTIONS] = "nosniff"
            response["Cache-Control"] = HEADER_CACHE_PRIVATE_NO_TRANSFORM
            return response
        except Exception:
            logger.exception("[Export] SFT JSONL generation failed")
            messages.error(request, EXPORT_FAILURE_MSG)
            return redirect("dashboard")
        finally:
            if lock_state == _EXPORT_LOCK_ACQUIRED:
                _release_export_lock(request, lock_token)


class ExportSqliteView(LoginRequiredMixin, View):
    """Exports standalone SQLite database with FTS5 search index for offline mobile/desktop integration."""

    def post(self, request: HttpRequest) -> HttpResponse:

        document_ids = [d.strip() for d in request.POST.getlist("selected_documents") if d.strip()][:1000]
        if not document_ids:
            messages.error(request, "No documents selected for SQLite database export.")
            return redirect("dashboard")

        # Acquire the single-flight lock before consuming a rate-limit slot:
        # a busy rejection must not burn the user's 1/min export quota (AUD-364).
        lock_state, lock_token = _acquire_export_lock(request)
        if lock_state == _EXPORT_LOCK_BUSY:
            messages.error(request, EXPORT_BUSY_MSG)
            return redirect("dashboard")

        try:
            if not _reserve_export_rate_limit(request):
                messages.error(request, EXPORT_RATE_LIMIT_MSG)
                return redirect("dashboard")
            sqlite_data = generate_curated_sqlite_bundle(
                document_ids,
                user=request.user,
                actor_id=view_common.get_request_actor_id(request),
            )
            view_common.record_view_audit(
                request,
                AuditAction.EXPORT,
                f"Exported {len(document_ids)} documents as SQLite FTS5 database.",
            )
            response = HttpResponse(sqlite_data, content_type="application/x-sqlite3")
            filename = f"curated_knowledge_{timezone.now().strftime('%Y%m%d%H%M')}.db"
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
            response[HEADER_X_CONTENT_TYPE_OPTIONS] = "nosniff"
            response["Cache-Control"] = HEADER_CACHE_PRIVATE_NO_TRANSFORM
            return response
        except Exception:
            logger.exception("[Export] SQLite generation failed")
            messages.error(request, EXPORT_FAILURE_MSG)
            return redirect("dashboard")
        finally:
            if lock_state == _EXPORT_LOCK_ACQUIRED:
                _release_export_lock(request, lock_token)


class ExportCsvView(LoginRequiredMixin, View):
    """Exports structured tabular CSV summary of document metadata, copyright, and content excerpts."""

    def post(self, request: HttpRequest) -> HttpResponse:

        document_ids = [d.strip() for d in request.POST.getlist("selected_documents") if d.strip()][:1000]
        if not document_ids:
            messages.error(request, "No documents selected for CSV export.")
            return redirect("dashboard")

        # Acquire the single-flight lock before consuming a rate-limit slot:
        # a busy rejection must not burn the user's 1/min export quota (AUD-364).
        lock_state, lock_token = _acquire_export_lock(request)
        if lock_state == _EXPORT_LOCK_BUSY:
            messages.error(request, EXPORT_BUSY_MSG)
            return redirect("dashboard")

        try:
            if not _reserve_export_rate_limit(request):
                messages.error(request, EXPORT_RATE_LIMIT_MSG)
                return redirect("dashboard")
            csv_data = generate_curated_csv_bundle(
                document_ids,
                user=request.user,
                actor_id=view_common.get_request_actor_id(request),
            )
            view_common.record_view_audit(
                request,
                AuditAction.EXPORT,
                f"Exported {len(document_ids)} documents as CSV summary.",
            )
            response = HttpResponse(csv_data, content_type="text/csv; charset=utf-8")
            filename = f"curated_metadata_{timezone.now().strftime('%Y%m%d%H%M')}.csv"
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
            response[HEADER_X_CONTENT_TYPE_OPTIONS] = "nosniff"
            response["Cache-Control"] = HEADER_CACHE_PRIVATE_NO_TRANSFORM
            return response
        except Exception:
            logger.exception("[Export] CSV generation failed")
            messages.error(request, EXPORT_FAILURE_MSG)
            return redirect("dashboard")
        finally:
            if lock_state == _EXPORT_LOCK_ACQUIRED:
                _release_export_lock(request, lock_token)
