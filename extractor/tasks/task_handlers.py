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

"""
KORDA Cloud Tasks Webhook Receivers

Handles authenticated HTTP POST callbacks from Google Cloud Tasks.
Each task type is registered in TASK_REGISTRY and dispatched to the
corresponding task function.

Security:
  - Production: verifies Google OIDC Bearer token on every request.
  - Production: validates request source against Google Cloud Tasks IP CIDRs.
  - CSRF exempt: Cloud Tasks uses Bearer auth, not session cookies.
  - Local dev: skips auth verification when DEBUG=True.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import cast

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from extractor import json_security, surreal_db
from extractor.document_record import DocumentRecord
from extractor.gcp.oidc import verify_oidc_token
from extractor.request_utils import is_ip_in_networks, parse_forwarded_for
from extractor.task_state import (
    BACKFILL_ANCHOR_EMBEDDINGS_TASK,
    BACKFILL_CHUNK_EMBEDDINGS_TASK,
    BACKFILL_MEMORY_EMBEDDINGS_TASK,
    CANCEL_REQUESTED,
    CLEANUP_EXPIRED_DOCUMENTS_TASK,
    CLOUD_TASK_NAME,
    DIGITALIZE_GCS_OBJECT_TASK,
    DOCUMENT_TASK_NAMES,
    PROCESS_DOCUMENT_TASK,
    REAP_STALE_TASKS_TASK,
    RECONCILE_SOURCE_ASSETS_TASK,
    REEMBED_DOCUMENT_TASK,
    STORE_USER_MEMORY_TASK,
    TaskPayload,
    document_task_name,
    payload_document_ref,
)
from extractor.utils import parse_datetime

logger = logging.getLogger(__name__)

# Google Cloud Tasks outbound IP CIDR ranges (as published by Google)
# https://cloud.google.com/vpc/docs/verify-google-ip-ranges
# NOTE: Google Cloud Tasks uses dynamic IPs from the broader Google IP pool.
# The OIDC token check is the primary security control; this IP check is
# defense-in-depth and should NOT block tasks that pass OIDC verification.
# To minimise false positives, we accept all published Google IP ranges.
GOOGLE_TASKS_IP_CIDRS = [
    "35.199.0.0/16",  # NOSONAR python:S1313 -- Google Cloud Tasks documented egress CIDR range
    "34.64.0.0/10",  # NOSONAR python:S1313 -- Google Cloud asia-southeast1 region IP pool
    "34.128.0.0/10",  # NOSONAR python:S1313 -- Google Cloud additional compute IP pool
    "107.178.0.0/16",  # NOSONAR python:S1313 -- Google Cloud Tasks egress observed in asia-southeast1 production
    "34.2.0.0/16",  # NOSONAR python:S1313 -- Google Cloud additional egress IP pool
    "130.211.0.0/22",  # NOSONAR python:S1313 -- Google Cloud Load Balancers and internal egress
    "35.191.0.0/16",  # NOSONAR python:S1313 -- Google Cloud health check probes and internal CIDR
]

_GOOGLE_TASKS_NETWORKS = tuple(ipaddress.ip_network(cidr, strict=False) for cidr in GOOGLE_TASKS_IP_CIDRS)

_TASK_REGISTRY: dict[str, Callable[[TaskPayload], object]] = {}
TASK_REGISTRY = _TASK_REGISTRY
_REGISTRY_LOCK = threading.Lock()


def _register() -> None:
    """Populate the task registry after apps are fully loaded."""
    if not _TASK_REGISTRY:
        with _REGISTRY_LOCK:
            if not _TASK_REGISTRY:
                # Lazy import: registry is populated after apps are ready and
                # keeps task modules out of this module's import graph.
                import extractor.tasks.tasks_maintenance as tasks_maintenance
                from extractor import tasks
                from extractor.gcp.eventarc_gcs import digitalize_gcs_object_task

                _TASK_REGISTRY.update(
                    {
                        PROCESS_DOCUMENT_TASK: tasks.process_document_task,
                        REEMBED_DOCUMENT_TASK: tasks.reembed_edited_document_task,
                        CLEANUP_EXPIRED_DOCUMENTS_TASK: tasks_maintenance.cleanup_expired_documents_task,
                        REAP_STALE_TASKS_TASK: tasks_maintenance.reap_stale_tasks,
                        STORE_USER_MEMORY_TASK: tasks_maintenance.store_user_memory_task,
                        BACKFILL_ANCHOR_EMBEDDINGS_TASK: tasks_maintenance.backfill_pending_anchor_embeddings,
                        BACKFILL_CHUNK_EMBEDDINGS_TASK: tasks_maintenance.backfill_null_chunk_embeddings,
                        BACKFILL_MEMORY_EMBEDDINGS_TASK: tasks_maintenance.backfill_pending_memory_embeddings,
                        RECONCILE_SOURCE_ASSETS_TASK: tasks_maintenance.reconcile_source_assets_task,
                        DIGITALIZE_GCS_OBJECT_TASK: digitalize_gcs_object_task,
                    }
                )


def ensure_task_registry() -> dict[str, Callable[[TaskPayload], object]]:
    """Return the populated task registry, lazily registering handlers on first call.

    Despite the noun-first name this mutates module state (populates
    ``_TASK_REGISTRY`` once, guarded by ``_REGISTRY_LOCK``) — callers must
    invoke it before dispatch rather than reading ``TASK_REGISTRY`` directly.
    ``TASK_REGISTRY`` is a public alias of the same dict kept strictly as a
    ``mock.patch.dict`` target; prefer this accessor so registration is
    guaranteed.
    """
    _register()
    return _TASK_REGISTRY


def _document_task_identity(task_name: str, payload: TaskPayload) -> str:
    """Return a write-fence identity only for a task that owns one document."""
    if task_name in DOCUMENT_TASK_NAMES:
        return cast(str, payload.get(CLOUD_TASK_NAME, ""))
    return ""


def _claim_timestamp(doc: DocumentRecord) -> datetime | None:
    """Return the document's claim timestamp as an aware datetime, or None."""
    updated_at = doc.get("updated_at")
    if isinstance(updated_at, str):
        updated_at = parse_datetime(updated_at)
    if updated_at is None:
        return None
    if timezone.is_naive(updated_at):
        updated_at = timezone.make_aware(updated_at, UTC)
    return updated_at


def _has_active_document_claim(doc: DocumentRecord, claimed_before=None) -> bool:
    """Return whether a non-terminal document claim has been refreshed recently.

    When ``claimed_before`` is given, a claim refreshed *after* that instant
    belongs to the current delivery's own writes and does not count as an
    independent active worker (AUD-282).
    """
    updated_at = _claim_timestamp(doc)
    if updated_at is None:
        # A non-terminal document with no freshness signal is not an active
        # claim — treat it as stale so the delivery stays retryable and the
        # reaper can recover it.
        return False
    stale_cutoff = timezone.now() - timedelta(minutes=5)
    return not (updated_at <= stale_cutoff or (claimed_before is not None and updated_at > claimed_before))


def _confirm_document_outcome(task_name: str, payload: TaskPayload, delivery_started=None) -> None:
    """Do not acknowledge an unfinished delivery after a worker/storage failure."""
    if task_name not in DOCUMENT_TASK_NAMES:
        return
    from extractor.models import DocumentStatus

    doc_uuid = payload_document_ref(payload)
    doc = surreal_db.get_document(str(doc_uuid)) if doc_uuid else None
    if not doc or doc.get("status") in {DocumentStatus.COMPLETED, DocumentStatus.FAILED} or doc.get(CANCEL_REQUESTED):
        return
    # Deliveries enqueued before task-identity enforcement lack the payload
    # key; fall back to the document's stored claim so they are not retried
    # until dead-letter (AUD-283).
    expected = payload.get(CLOUD_TASK_NAME) or doc.get(CLOUD_TASK_NAME)
    if expected and doc.get(CLOUD_TASK_NAME) != expected:
        return  # Superseded delivery; a different task owns the document now.
    if expected and _has_active_document_claim(doc, claimed_before=delivery_started):
        return  # A duplicate delivery found the currently active worker's claim.
    raise RuntimeError("Document has no durable terminal outcome; delivery remains retryable.")


def _is_ip_in_google_cidrs(ip_str: str) -> bool:
    return is_ip_in_networks(ip_str, _GOOGLE_TASKS_NETWORKS)


def _forwarded_client_ip(x_forwarded_for: str) -> str:
    """Return the rightmost non-private valid forwarded IP, mirroring proxy client resolution.

    Unlike ``request_utils.get_client_ip`` this trusts XFF from any private
    peer rather than only configured TRUSTED_PROXY_CIDRS: the check verifies
    Google Cloud Tasks infrastructure provenance, where the platform ingress
    always presents a private address and appends the true client hop.
    """
    valid = parse_forwarded_for(x_forwarded_for)
    for addr in reversed(valid):
        if not addr.is_private:
            return str(addr)
    return str(valid[-1]) if valid else ""


def _extract_candidate_ips(request: HttpRequest) -> list[str]:
    raw_remote = request.META.get("REMOTE_ADDR", "").strip()
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    candidate_ips: list[str] = []
    if raw_remote:
        candidate_ips.append(raw_remote)

    if not x_forwarded_for:
        return candidate_ips

    is_private = True
    if raw_remote:
        try:
            is_private = ipaddress.ip_address(raw_remote).is_private
        except ValueError:
            is_private = True

    if is_private:
        client_ip = _forwarded_client_ip(x_forwarded_for)
        if client_ip:
            candidate_ips.append(client_ip)
    return candidate_ips


def verify_source_ip(request: HttpRequest) -> bool:
    """
    Verify the request source IP is within known Google Cloud Tasks CIDRs.
    Always returns True in DEBUG mode.
    """
    if settings.DEBUG:
        return True

    for ip_str in _extract_candidate_ips(request):
        if _is_ip_in_google_cidrs(ip_str):
            return True

    raw_remote = request.META.get("REMOTE_ADDR", "").strip()
    clean_remote = str(raw_remote).replace("\r", "").replace("\n", "")[:64]
    logger.warning("[CloudTasksHandler] Request from unrecognized IP (remote: %s)", clean_remote)
    return False


# ── Main handler view ─────────────────────────────────────────────────────────


@method_decorator(csrf_exempt, name="dispatch")
class CloudTaskHandlerView(View):
    """
    Receives authenticated Cloud Tasks webhook callbacks and dispatches them
    to the appropriate task function.

    URL: /internal/tasks/<task_name>/
    """

    http_method_names = ["post"]

    def post(self, request: HttpRequest, task_name: str) -> HttpResponse:
        # Registry is lazily populated by ensure_task_registry() below.

        # ── Security checks (production only) ─────────────────────────────
        worker_url = getattr(settings, "WORKER_URL", "").rstrip("/")
        if not worker_url and not settings.DEBUG:
            logger.error("[CloudTasksHandler] WORKER_URL must be configured in production.")
            return HttpResponse("Worker routing is not configured", status=503)

        if not verify_oidc_token(request, [worker_url]):
            return HttpResponse("Unauthorized", status=401)

        if not verify_source_ip(request):
            # WARNING: Do NOT return 4xx/5xx here — Cloud Tasks retries on non-2xx,
            # causing a retry storm. The OIDC token check above is the real security
            # gate. Log the unrecognized IP for monitoring and proceed.
            raw_ip = (
                str(request.META.get("HTTP_X_FORWARDED_FOR", request.META.get("REMOTE_ADDR", ""))).split(",")[0].strip()
            )
            try:
                valid_ip = str(ipaddress.ip_address(raw_ip))
            except ValueError:
                valid_ip = "[INVALID_IP_FORMAT]"
            logger.warning(
                "[CloudTasksHandler] Proceeding despite unrecognized IP: %s — OIDC token already verified.",
                valid_ip,
            )

        # ── Dispatch ──────────────────────────────────────────────────────
        handler = ensure_task_registry().get(task_name)
        if handler is None:
            # SEC-LOG: Sanitize task_name before logging to prevent log injection
            # via crafted newline or control characters in the URL path segment.
            safe_task_name = re.sub(r"\W", "_", task_name)[:64]
            logger.error("[CloudTasksHandler] Unknown task name: '%s'", safe_task_name)
            return JsonResponse({"error": "Unknown task."}, status=404)

        payload, reject = json_security.read_json_dict_body(request)
        # Terminal payload rejections ack-drop with 2xx: the task body is
        # immutable, so a retry can never converge — a 4xx is a NACK to Cloud
        # Tasks and loops the poison delivery for the full queue retry window
        # (the same contract the Eventarc boundary applies, and the reason the
        # IP check above deliberately avoids non-2xx). Error-level logging
        # keeps the anomaly visible; the delivery itself is dead on arrival.
        # Unknown-task above stays 404 deliberately: during rolling-deploy skew
        # a retry can land on a revision that still registers the task.
        if reject == "too_large":
            logger.error(
                "[CloudTasksHandler] Dropping terminally-oversized payload for task '%s' (ack-drop).", task_name
            )
            return JsonResponse({"status": "dropped", "reason": "payload_too_large"})
        if reject == "invalid":
            logger.error("[CloudTasksHandler] Dropping unparseable payload for task '%s' (ack-drop).", task_name)
            return JsonResponse({"status": "dropped", "reason": "payload_invalid"})
        if reject == "not_object" or payload is None:
            logger.error("[CloudTasksHandler] Dropping non-object payload for task '%s' (ack-drop).", task_name)
            return JsonResponse({"status": "dropped", "reason": "payload_not_object"})

        task_payload = cast(TaskPayload, payload)

        logger.info(
            "[CloudTasksHandler] Dispatching task '%s' with payload keys: %s", task_name, list(task_payload.keys())
        )

        token = document_task_name.set(_document_task_identity(task_name, task_payload))
        try:
            delivery_started = timezone.now()
            handler(task_payload)
            _confirm_document_outcome(task_name, task_payload, delivery_started=delivery_started)
        except Exception:
            logger.exception("[CloudTasksHandler] Task '%s' raised an unhandled exception", task_name)
            # A normal pipeline failure is persisted by the handler and returns normally.
            # An escaping exception means durable completion was not confirmed.
            return JsonResponse(
                {"status": "error", "task": task_name, "detail": "Task execution failed; see Cloud Run logs."},
                status=503,
            )
        finally:
            document_task_name.reset(token)

        return JsonResponse({"status": "ok", "task": task_name})
