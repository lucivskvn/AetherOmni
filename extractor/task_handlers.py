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
import json
import logging
from datetime import UTC, timedelta

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from extractor.document_record import DocumentRecord
from extractor.task_state import (
    CANCEL_REQUESTED,
    CLEANUP_EXPIRED_DOCUMENTS_TASK,
    CLOUD_TASK_NAME,
    DIGITALIZE_GCS_OBJECT_TASK,
    DOCUMENT_TASK_NAMES,
    ENV_CLOUD_TASKS_SA,
    PROCESS_DOCUMENT_TASK,
    REAP_STALE_TASKS_TASK,
    REEMBED_DOCUMENT_TASK,
    STORE_USER_MEMORY_TASK,
)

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

import threading
from collections.abc import Callable

_TASK_REGISTRY: dict[str, Callable] = {}
TASK_REGISTRY = _TASK_REGISTRY
_REGISTRY_LOCK = threading.Lock()


def _register():
    """Populate the task registry after apps are fully loaded."""
    if not _TASK_REGISTRY:
        with _REGISTRY_LOCK:
            if not _TASK_REGISTRY:
                # Lazy import: eventarc_gcs lazily imports this module for
                # verify_oidc_token, so a top-level edge here would cycle.
                from extractor import tasks, tasks_maintenance
                from extractor.eventarc_gcs import digitalize_gcs_object_task

                _TASK_REGISTRY.update(
                    {
                        PROCESS_DOCUMENT_TASK: tasks.process_document_task,
                        REEMBED_DOCUMENT_TASK: tasks.reembed_edited_document_task,
                        CLEANUP_EXPIRED_DOCUMENTS_TASK: tasks_maintenance.cleanup_expired_documents_task,
                        REAP_STALE_TASKS_TASK: tasks_maintenance.reap_stale_tasks,
                        STORE_USER_MEMORY_TASK: tasks_maintenance.store_user_memory_task,
                        DIGITALIZE_GCS_OBJECT_TASK: digitalize_gcs_object_task,
                    }
                )


def get_task_registry() -> dict[str, Callable]:
    """Return the populated task registry, lazily registering handlers on first call.

    Despite the ``get`` prefix this mutates module state (populates
    ``_TASK_REGISTRY`` once, guarded by ``_REGISTRY_LOCK``). ``TASK_REGISTRY``
    is a public alias of the same dict kept for ``mock.patch.dict`` targets;
    prefer this accessor so registration is guaranteed.
    """
    _register()
    return _TASK_REGISTRY


def _document_task_identity(task_name: str, payload: dict) -> str:
    """Return a write-fence identity only for a task that owns one document."""
    if task_name in DOCUMENT_TASK_NAMES:
        return payload.get(CLOUD_TASK_NAME, "")
    return ""


def _claim_timestamp(doc: DocumentRecord):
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


def _confirm_document_outcome(task_name: str, payload: dict, delivery_started=None) -> None:
    """Do not acknowledge an unfinished delivery after a worker/storage failure."""
    if task_name not in DOCUMENT_TASK_NAMES:
        return
    from extractor import surreal_db
    from extractor.models import DocumentStatus

    doc_uuid = payload.get("document_uuid") or payload.get("document_id")
    doc = surreal_db.get_document(doc_uuid) if doc_uuid else None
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


# ── OIDC Bearer token verification ───────────────────────────────────────────


def _validate_oidc_claims(id_info: dict, expected_service_accounts: tuple[str, ...] | None = None) -> bool:
    """Helper to validate issuer and email claims on verified OIDC token."""
    if id_info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        logger.warning("[CloudTasksHandler] OIDC issuer unexpected: %s", id_info.get("iss"))
        return False

    allowed = tuple(sa.strip() for sa in (expected_service_accounts or ()) if sa and sa.strip())
    if not allowed:
        default_sa = getattr(settings, ENV_CLOUD_TASKS_SA, "").strip()
        allowed = (default_sa,) if default_sa else ()

    if allowed:
        if id_info.get("email") not in allowed or not id_info.get("email_verified"):
            logger.warning("[CloudTasksHandler] OIDC caller is not an authorized service account.")
            return False
    elif not settings.DEBUG:
        logger.warning("[CloudTasksHandler] CLOUD_TASKS_SERVICE_ACCOUNT must be configured in production.")
        return False

    return True


def _expand_audiences(audience: str | list[str]) -> list[str]:
    raw_audiences = [audience] if isinstance(audience, str) else list(audience)
    audiences: list[str] = []
    for aud in raw_audiences:
        if not aud:
            continue
        stripped = aud.rstrip("/")
        if stripped not in audiences:
            audiences.append(stripped)
        with_slash = f"{stripped}/"
        if with_slash not in audiences:
            audiences.append(with_slash)
    return audiences


def _verify_token_candidates(
    token: str, audiences: list[str], expected_service_accounts: tuple[str, ...] | None = None
) -> bool:
    try:
        import google.auth.transport.requests
        import google.oauth2.id_token

        request_obj = google.auth.transport.requests.Request()
        for aud in audiences:
            try:
                id_info = google.oauth2.id_token.verify_oauth2_token(token, request_obj, aud)
                if _validate_oidc_claims(id_info, expected_service_accounts=expected_service_accounts):
                    return True
            except Exception as aud_err:
                logger.debug("[CloudTasksHandler] Candidate audience '%s' rejected: %s", aud, aud_err)

        logger.warning("[CloudTasksHandler] OIDC verification failed for all candidate audiences.")
        return False
    except Exception as exc:
        logger.warning("[CloudTasksHandler] OIDC verification failed: %s", exc)
        return False


def verify_oidc_token(
    request: HttpRequest,
    audience: str | list[str],
    *,
    expected_service_accounts: tuple[str, ...] | None = None,
) -> bool:
    """
    Verify the Google OIDC Bearer token in the Authorization header.
    Returns True if valid against any accepted audience URL, False otherwise.
    Always returns True in DEBUG mode.
    """
    if settings.DEBUG:
        return True

    auth_header = request.META.get("HTTP_AUTHORIZATION", "")
    if not auth_header.startswith("Bearer "):
        logger.warning("[CloudTasksHandler] Missing or malformed auth header.")
        return False

    token = auth_header.split(" ", 1)[1]
    audiences = _expand_audiences(audience)
    return _verify_token_candidates(token, audiences, expected_service_accounts=expected_service_accounts)


def _is_ip_in_google_cidrs(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
        for cidr in GOOGLE_TASKS_IP_CIDRS:
            if ip in ipaddress.ip_network(cidr, strict=False):
                return True
    except ValueError:
        pass
    return False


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
        candidate_ips.extend([ip.strip() for ip in x_forwarded_for.split(",") if ip.strip()])
    return candidate_ips


def _verify_source_ip(request: HttpRequest) -> bool:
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
    logger.warning("[CloudTasksHandler] Request from unrecognised IP (remote: %s)", clean_remote)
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
        # Registry is lazily populated by get_task_registry() below.

        # ── Security checks (production only) ─────────────────────────────
        worker_url = getattr(settings, "WORKER_URL", "").rstrip("/")
        if not worker_url and not settings.DEBUG:
            logger.error("[CloudTasksHandler] WORKER_URL must be configured in production.")
            return HttpResponse("Worker routing is not configured", status=503)

        if not verify_oidc_token(request, [worker_url]):
            return HttpResponse("Unauthorized", status=401)

        if not _verify_source_ip(request):
            # WARNING: Do NOT return 4xx/5xx here — Cloud Tasks retries on non-2xx,
            # causing a retry storm. The OIDC token check above is the real security
            # gate. Log the unrecognised IP for monitoring and proceed.
            raw_ip = (
                str(request.META.get("HTTP_X_FORWARDED_FOR", request.META.get("REMOTE_ADDR", ""))).split(",")[0].strip()
            )
            try:
                valid_ip = str(ipaddress.ip_address(raw_ip))
            except ValueError:
                valid_ip = "[INVALID_IP_FORMAT]"
            logger.warning(
                "[CloudTasksHandler] Proceeding despite unrecognised IP: %s — OIDC token already verified.",
                valid_ip,
            )

        # ── Dispatch ──────────────────────────────────────────────────────
        handler = get_task_registry().get(task_name)
        if handler is None:
            # SEC-LOG: Sanitize task_name before logging to prevent log injection
            # via crafted newline or control characters in the URL path segment.
            import re as _re

            safe_task_name = _re.sub(r"\W", "_", task_name)[:64]
            logger.error("[CloudTasksHandler] Unknown task name: '%s'", safe_task_name)
            return JsonResponse({"error": "Unknown task."}, status=404)

        body = request.body
        if body and len(body) > 1_048_576:
            return JsonResponse({"error": "Payload exceeds 1MB limit"}, status=400)

        try:
            payload = json.loads(body) if body else {}
        except json.JSONDecodeError:
            return JsonResponse({"error": "Invalid JSON payload"}, status=400)

        if not isinstance(payload, dict):
            return JsonResponse({"error": "Task payload must be a JSON object"}, status=400)

        logger.info("[CloudTasksHandler] Dispatching task '%s' with payload keys: %s", task_name, list(payload.keys()))

        from extractor import surreal_db

        token = surreal_db.document_task_name.set(_document_task_identity(task_name, payload))
        try:
            delivery_started = timezone.now()
            handler(payload)
            _confirm_document_outcome(task_name, payload, delivery_started=delivery_started)
        except Exception:
            logger.exception("[CloudTasksHandler] Task '%s' raised an unhandled exception", task_name)
            # A normal pipeline failure is persisted by the handler and returns normally.
            # An escaping exception means durable completion was not confirmed.
            return JsonResponse(
                {"status": "error", "task": task_name, "detail": "Task execution failed; see Cloud Run logs."},
                status=503,
            )
        finally:
            surreal_db.document_task_name.reset(token)

        return JsonResponse({"status": "ok", "task": task_name})
