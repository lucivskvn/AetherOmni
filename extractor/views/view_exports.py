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
import time
from collections.abc import Callable
from dataclasses import dataclass

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

import extractor.views.view_common as view_common
from extractor.documents.export_generators import (
    EXPORT_MAX_LIMIT_MSG,
    EXPORT_SHARED_ONLY_MSG,
    EXPORT_TOO_LARGE_MSG,
    EXPORT_TORN_MSG,
    NO_COMPLETED_DOCS_MSG,
    NO_TRAINING_PAIRS_MSG,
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
EXPORT_GLOBAL_BUSY_MSG = "Exports are at capacity right now. Please retry in a minute."

# Cross-account bound on concurrent exports. The per-actor single-flight lock
# serializes one user's exports but places no bound across accounts: every
# export fully buffers output in memory (~100-160MB transient for a worst-case
# 64MiB corpus after zip compression and the master-document accumulation), so
# unbounded concurrency multiplies peak RSS toward the 1Gi instance ceiling and
# a kill takes down every in-flight request on the instance, not just exports
# (AUD-round11 B1). Two slots bound the worst case to what one instance can
# survive even when both land on it; the kv backend makes the bound
# deployment-wide rather than per-process.
_EXPORT_GLOBAL_SLOT_COUNT = 2


def export_skip_report_msg(exported: int, requested: int) -> str:
    """Honest partial-export disclosure (audit round 9 R9-12).

    The download response cannot render page feedback itself, so this message
    surfaces on the next render — silence was the alternative, and silence
    let users archive incomplete selections believing them whole."""
    skipped = requested - exported
    return (
        f"Export contains {exported} of {requested} selected documents: "
        f"{skipped} row{'s were' if skipped != 1 else ' was'} skipped — incomplete processing, "
        "duplicate selections, or rows owned by others are never exported."
    )


_CURATED_EXPORT_ERROR_MESSAGES = frozenset(
    {
        NO_COMPLETED_DOCS_MSG,
        NO_TRAINING_PAIRS_MSG,
        EXPORT_MAX_LIMIT_MSG,
        EXPORT_TOO_LARGE_MSG,
        EXPORT_SHARED_ONLY_MSG,
        EXPORT_TORN_MSG,
    }
)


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


def _kv_lock_add(key: str, token: str) -> tuple[str, str | None]:
    """Backend-aware atomic check-and-set for an export-lock key.

    Returns ``(state, token)``: the token is the lock row's ownership value —
    an expired lock can be reclaimed by a newer export, so release must
    compare it rather than deleting whatever row is present.
    """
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


def _kv_lock_release(key: str | None, token: str | None) -> None:
    """Compare-and-delete release for an export-lock key (stale-owner safe)."""
    if not key or not token:
        return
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


def _acquire_export_lock(request) -> tuple[str, str | None]:
    """Single-flight guard: exports fully buffer output in memory, so
    concurrent exports multiply peak RSS several-fold (AUD-345).

    Returns ``(state, token)`` from the keyed acquire primitive.
    """
    # TTL must exceed worst-case generation time for the 1000-doc/64MiB
    # budget, or the lock expires mid-export and a second export can start
    # (AUD-363).
    key = f"export_inflight_{view_common.get_request_actor_id(request)}"
    return _kv_lock_add(key, secrets.token_urlsafe(24))


def _acquire_global_export_slot() -> tuple[str, str | None, str | None]:
    """Cross-account concurrency bound: try the global slot keys in order.

    Returns ``(state, slot_key, token)`` — the slot key identifies which slot
    was acquired so release deletes exactly that row. Fails open untracked
    when every backend read errors, mirroring the per-actor lock's
    memory-vs-availability contract; a genuinely busy slot set returns BUSY.
    """
    saw_error = False
    for slot in range(_EXPORT_GLOBAL_SLOT_COUNT):
        key = f"export_global_slot_{slot + 1}"
        state, token = _kv_lock_add(key, secrets.token_urlsafe(24))
        if state == _EXPORT_LOCK_ACQUIRED:
            return state, key, token
        if state == _EXPORT_LOCK_UNTRACKED:
            saw_error = True
    if saw_error:
        # Backend trouble is indistinguishable from busy slots here; the
        # memory-guard contract is fail-open under outage rather than
        # hard-blocking all exports on a lock-backend incident.
        return _EXPORT_LOCK_UNTRACKED, None, None
    return _EXPORT_LOCK_BUSY, None, None


def _release_export_lock(request, token: str | None) -> None:
    key = f"export_inflight_{view_common.get_request_actor_id(request)}"
    _kv_lock_release(key, token)


SFT_PREVIEW_RATE_LIMIT_MSG = "Preview rate limit reached. Please wait a moment before trying again."


@dataclass(frozen=True)
class _ExportReservation:
    """Record of a successful rate-limit acquisition: which backend accepted
    it and when. The refund must target the same backend — a DEBUG+online
    cache outage reserves in SurrealDB while the naive refund deleted cache
    keys — and must not fire after the window expires, when deletion kills a
    replacement request's fresh window (the export inflight-lock ownership
    class applied to quota)."""

    backend: str  # "surreal" | "cache"
    user_key: str
    ip_key: str
    consumed_at: float


_EXPORT_WINDOW_SECONDS = 60


def _acquire_export_reservation_surreal(user_key: str, ip_key: str) -> _ExportReservation | None:
    """Reserve both windows in one SurrealDB transaction.

    Single transaction reserves both keys or neither, so an exhausted
    IP/actor key cannot burn the other key's quota. Backend errors deny —
    the fail-closed posture the reliability gate contract requires.
    """
    try:
        from extractor import surreal_db

        if surreal_db.consume_rate_limit_slot_pair_atomic(
            key1=f"export:{user_key}",
            max_requests1=1,
            key2=f"export:{ip_key}",
            max_requests2=1,
            window_seconds=_EXPORT_WINDOW_SECONDS,
        ):
            return _ExportReservation("surreal", user_key, ip_key, time.monotonic())
        return None
    except Exception as exc:
        logger.warning("[ExportRateLimit] SurrealDB rate limit error: %s", exc)
        return None


def _consume_export_rate_limit(request) -> _ExportReservation | None:
    """Atomically consumes a 60-second export rate-limit slot for both actor and IP keys.
    Returns the reservation token when acquired, or None when rate limited."""
    user_key = f"export_ratelimit_{view_common.get_request_actor_id(request)}"
    ip_key = f"export_ratelimit_{get_client_ip(request)}"

    if not getattr(settings, "DEBUG", False) and not is_offline():
        return _acquire_export_reservation_surreal(user_key, ip_key)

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
            return None
        return _ExportReservation("cache", user_key, ip_key, time.monotonic())
    except Exception as exc:
        logger.debug("[ExportRateLimit] Cache backend error, falling back to SurrealDB: %s", exc)
        # Enforce both actor and IP keys like the cache-backed path above;
        # checking only the actor key would leave per-IP export flooding
        # unthrottled during a cache outage. The fallback backend is exactly
        # what the refund must target — deleting cache keys here would leave
        # both SurrealDB windows burning until expiry.
        return _acquire_export_reservation_surreal(user_key, ip_key)


@dataclass(frozen=True)
class _ExportSpec:
    """Per-format knobs for the shared document-export post() pipeline."""

    empty_message: str
    generate: Callable[..., bytes]
    audit_summary: str
    content_type: str
    filename_stem: str
    extension: str
    log_tag: str


def _refund_export_rate_limit(request, reservation: _ExportReservation | None = None) -> None:
    """Release the export rate-limit windows after a generation-stage failure.

    EXPORT-F4 (round-18): the 60s quota exists to bound generation spend, but
    it was consumed before generation — so an export that failed in the
    generator (store outage, torn corpus, oversize rejection) burned the
    user's 1/min quota on work that never produced an artifact. Every
    generation-stage failure path refunds both windows; successful downloads
    correctly keep the consumption. Best-effort like every window release —
    the 60s expiry is the backstop.

    CodeRabbit threads on #635: the refund targets the backend the
    reservation actually landed in (a cache-outage fallback reserves in
    SurrealDB, where deleting cache keys refunds nothing), and it lapses
    once the window has elapsed — past expiry the keys may hold a
    replacement request's fresh window, and deleting them would refund the
    wrong export (quota-bypass race). Beyond the window the consumption has
    already self-refunded by expiry, so skipping is exactly correct.
    """
    if reservation is None or time.monotonic() - reservation.consumed_at >= _EXPORT_WINDOW_SECONDS:
        return
    user_key = reservation.user_key
    ip_key = reservation.ip_key
    if reservation.backend == "surreal":
        try:
            from extractor.surreal.surreal_rate_limit import release_rate_limit_window

            release_rate_limit_window(f"export:{user_key}")
            release_rate_limit_window(f"export:{ip_key}")
        except Exception as exc:
            logger.debug("[ExportRateLimit] Surreal refund failed (expiry backstop governs): %s", exc)
        return
    try:
        from django.core.cache import cache

        cache.delete(user_key)
        cache.delete(ip_key)
    except Exception as exc:
        logger.debug("[ExportRateLimit] Refund delete failed (expiry backstop governs): %s", exc)


def _acquire_export_locks_or_reject(
    request: HttpRequest,
) -> tuple[str | None, str | None, str | None, HttpResponse | None]:
    """Acquire the global slot then the per-actor lock in consistent order.

    Returns ``(global_slot_key, global_token, lock_token, None)`` when both
    are held; otherwise ``(None, None, None, rejection_response)`` with every
    partial acquisition already released — a busy rejection must neither
    leak capacity nor burn the user's 1/min export quota (AUD-364), and a
    fault inside per-actor acquisition must not orphan the global slot until
    its 900s TTL, which would halve export capacity per incident (round-12 A3).
    """
    global_state, global_slot_key, global_token = _acquire_global_export_slot()
    if global_state == _EXPORT_LOCK_BUSY:
        messages.error(request, EXPORT_GLOBAL_BUSY_MSG)
        return None, None, None, redirect("dashboard")

    def release_global() -> None:
        if global_state == _EXPORT_LOCK_ACQUIRED:
            _kv_lock_release(global_slot_key, global_token)

    try:
        lock_state, lock_token = _acquire_export_lock(request)
    except Exception:
        release_global()
        raise
    if lock_state == _EXPORT_LOCK_BUSY:
        release_global()
        messages.error(request, EXPORT_BUSY_MSG)
        return None, None, None, redirect("dashboard")
    return global_slot_key, global_token, lock_token, None


def _run_document_export_post(request: HttpRequest, spec: _ExportSpec) -> HttpResponse:
    """Shared export pipeline: select → single-flight lock → rate limit → generate → audit → download."""
    raw_ids = [d.strip() for d in request.POST.getlist("selected_documents") if d.strip()]
    if len(raw_ids) > 1000:
        # Reject rather than truncate: silently dropping selections beyond
        # 1000 would ship a partial export reported as successful, and the
        # generator-side EXPORT_MAX_LIMIT_MSG guard could never fire.
        messages.error(request, EXPORT_MAX_LIMIT_MSG)
        return redirect("dashboard")
    document_ids = raw_ids
    if not document_ids:
        messages.error(request, spec.empty_message)
        return redirect("dashboard")

    global_slot_key, global_token, lock_token, rejection = _acquire_export_locks_or_reject(request)
    if rejection is not None:
        return rejection

    try:
        reservation = _consume_export_rate_limit(request)
        if reservation is None:
            messages.error(request, EXPORT_RATE_LIMIT_MSG)
            return redirect("dashboard")
        actor_id = view_common.get_request_actor_id(request)
        # Audit the emitted count, not the requested one: generation silently
        # drops non-completed/unauthorized ids, so logging len(document_ids)
        # let a 1000-id selection of foreign docs record a 1000-doc export.
        # The authorized set is fetched exactly once and threaded into the
        # generator — a second fetch here would double the backend volume,
        # diverge from the exported content under concurrent mutation, and
        # could even convert a completed export into a failure redirect.
        from extractor.documents.export_generators import _get_export_docs, _verify_export_coherence

        export_docs = _get_export_docs(document_ids, request.user, actor_id=actor_id)
        export_data = spec.generate(document_ids, user=request.user, actor_id=actor_id, prefetched_docs=export_docs)
        # Round-15 EXPORT-F1: the artifact is fully materialized at this
        # point, so this bulk re-read closes the row-fetch↔chunk-fetch tear
        # window with no residue — any mutation or deletion anywhere in the
        # generation interval is caught here and fails the export loudly
        # rather than shipping mixed-revision content as a clean archive.
        _verify_export_coherence(export_docs)
        exported_count = len(export_docs)
        if exported_count < len(document_ids):
            # The artifact is already final at this point — the user must
            # still learn it is partial, or "select all → export" archives
            # an incomplete library behind a successful-looking download.
            messages.warning(request, export_skip_report_msg(exported_count, len(document_ids)))
        view_common.record_view_audit(
            request,
            AuditAction.EXPORT,
            f"Exported {exported_count} documents {spec.audit_summary}",
        )
        response = HttpResponse(export_data, content_type=spec.content_type)
        response["Content-Disposition"] = (
            f'attachment; filename="{spec.filename_stem}_{timezone.now().strftime("%Y%m%d%H%M")}.{spec.extension}"'
        )
        response[HEADER_X_CONTENT_TYPE_OPTIONS] = "nosniff"
        response["Cache-Control"] = HEADER_CACHE_PRIVATE_NO_TRANSFORM
        return response
    except ValueError as exc:
        # Every generation-stage failure refunds the rate-limit windows: the
        # quota bounds produced artifacts, and no failure here produces one —
        # curated validation rejections included, since the user cannot know
        # in advance which selections will fail validation.
        _refund_export_rate_limit(request, reservation)
        # Only curated, user-facing constants may be rendered. A ValueError
        # raised deeper in the generation path carries internal detail
        # (schema fields, sizes, row identifiers) that must not reach the
        # page — same treatment as an unexpected failure.
        curated = next((m for m in _CURATED_EXPORT_ERROR_MESSAGES if m == str(exc)), None)
        if curated is not None:
            # Render the canonical constant, never the exception object —
            # same treatment as the sibling dataset-preview site: the page
            # copy is provably a module-level literal.
            messages.error(request, curated)
        else:
            logger.warning("[Export] %s failed with internal ValueError: %s", spec.log_tag, exc)
            messages.error(request, EXPORT_FAILURE_MSG)
        return redirect("dashboard")
    except Exception:
        logger.exception("[Export] %s generation failed", spec.log_tag)
        messages.error(request, EXPORT_FAILURE_MSG)
        _refund_export_rate_limit(request, reservation)
        return redirect("dashboard")
    finally:
        # Reaching this block means both acquisitions succeeded — the helper
        # returns success only with both locks held and releases partial
        # acquisitions itself, so the releases here are unconditional.
        _release_export_lock(request, lock_token)
        _kv_lock_release(global_slot_key, global_token)


# Each spec's ``generate`` is a late-binding lambda so ``mock.patch`` on the
# module-level generator names still intercepts the call at request time.
_ZIP_EXPORT_SPEC = _ExportSpec(
    empty_message="No documents selected for export.",
    generate=lambda *a, **k: generate_curated_zip_bundle(*a, **k),
    audit_summary="as ZIP bundle.",
    content_type="application/zip",
    filename_stem="curated_literature_archive",
    extension="zip",
    log_tag="ZIP bundle",
)

_SFT_JSONL_EXPORT_SPEC = _ExportSpec(
    empty_message="No documents selected for SFT JSONL export.",
    generate=lambda *a, **k: generate_sft_jsonl_bundle(*a, **k),
    audit_summary="as SFT JSONL dataset.",
    content_type="application/x-jsonlines",
    filename_stem="sft_dataset",
    extension="jsonl",
    log_tag="SFT JSONL",
)

_SQLITE_EXPORT_SPEC = _ExportSpec(
    empty_message="No documents selected for SQLite database export.",
    generate=lambda *a, **k: generate_curated_sqlite_bundle(*a, **k),
    audit_summary="as SQLite FTS5 database.",
    content_type="application/x-sqlite3",
    filename_stem="curated_knowledge",
    extension="db",
    log_tag="SQLite",
)

_CSV_EXPORT_SPEC = _ExportSpec(
    empty_message="No documents selected for CSV export.",
    generate=lambda *a, **k: generate_curated_csv_bundle(*a, **k),
    audit_summary="as CSV summary.",
    content_type="text/csv; charset=utf-8",
    filename_stem="curated_metadata",
    extension="csv",
    log_tag="CSV",
)


class ExportZipView(LoginRequiredMixin, View):
    """
    Curates and builds dynamic ZIP bundle directories sorted by Language and Author,
    bundling metadata manifests and a single 'master_archival_source.md' document.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_document_export_post(request, _ZIP_EXPORT_SPEC)


def _consume_sft_preview_rate_limit_slot(actor_id: str) -> JsonResponse | None:
    """Check SurrealDB (prod) or cache atomic fixed window for SFT preview endpoint."""
    rl_key = f"sft_preview_ratelimit_{actor_id}"
    if not view_common.consume_distributed_rate_limit_slot(
        surreal_key=f"sft:{rl_key}", cache_key=rl_key, max_requests=10, window_seconds=60
    ):
        logger.warning("[SFTPreviewRateLimit] SurrealDB rate limit fallback error or limit exceeded for %s", rl_key)
        return JsonResponse({"status": "error", "message": SFT_PREVIEW_RATE_LIMIT_MSG}, status=429)
    return None


@method_decorator(never_cache, name="dispatch")
class SFTDatasetPreviewView(LoginRequiredMixin, View):
    """Returns a JSON payload with SFT prompt-completion dataset preview pairs for a document."""

    def get(self, request: HttpRequest, doc_uuid: str) -> HttpResponse:
        actor_id = view_common.get_request_actor_id(request)
        rl_res = _consume_sft_preview_rate_limit_slot(actor_id)
        if rl_res:
            return rl_res

        authorized = view_common.get_authorized_wrapped_doc(request, doc_uuid)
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
                # EXPORT-F5 (round-18): the preview is a sample by contract —
                # cap the chunk read so its cost does not scale with document
                # size. 4x headroom covers chunks that build no pair.
                chunk_read_cap=100,
            )
            return JsonResponse(
                {
                    "status": "success",
                    "count": len(pairs),
                    "pairs": pairs,
                }
            )
        except ValueError as exc:
            # A contract ValueError is a deterministic client-side condition
            # (e.g. the document is not COMPLETED) — not a retryable outage —
            # and must carry the same shape as every sibling response in this
            # view. Only curated constants may be rendered; internal detail
            # still maps to the generic copy.
            curated = next((m for m in _CURATED_EXPORT_ERROR_MESSAGES if m == str(exc)), None)
            if curated is not None:
                # Render the canonical constant, never the exception object:
                # the response payload is provably a module-level literal, so
                # exception detail cannot reach the client even if a future
                # error message accidentally shares a curated prefix.
                return JsonResponse({"status": "error", "message": curated}, status=400)
            logger.warning("[SFTPreview] Internal validation detail suppressed: %s", type(exc).__name__)
            return JsonResponse({"status": "error", "message": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)
        except Exception as exc:
            logger.warning("[SFTPreview] Failed to generate dataset preview: %s", exc)
            return JsonResponse({"status": "error", "message": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)


class ExportSftJsonlView(LoginRequiredMixin, View):
    """Exports structured instruction fine-tuning dataset in Hugging Face / OpenAI JSONL format."""

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_document_export_post(request, _SFT_JSONL_EXPORT_SPEC)


class ExportSqliteView(LoginRequiredMixin, View):
    """Exports standalone SQLite database with FTS5 search index for offline mobile/desktop integration."""

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_document_export_post(request, _SQLITE_EXPORT_SPEC)


class ExportCsvView(LoginRequiredMixin, View):
    """Exports structured tabular CSV summary of document metadata, copyright, and content excerpts."""

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_document_export_post(request, _CSV_EXPORT_SPEC)
