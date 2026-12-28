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
KORDA Cloud Tasks Dispatcher

In production (Cloud Run, DEBUG=False):
  - Dispatches OIDC-token-authenticated HTTP POST payloads to Google Cloud Tasks.
  - Cloud Tasks then POSTs to /internal/tasks/<task_name>/ on the same service.

In local development (DEBUG=True):
  - Skips metadata server lookups immediately.
  - Falls back to executing task functions inside a background daemon thread
    so the developer experience is identical to production without requiring
    Cloud Tasks infrastructure.
"""

from __future__ import annotations

import datetime
import json
import logging
import threading
import uuid
from typing import TYPE_CHECKING, cast

from django.conf import settings
from google.cloud import tasks_v2

from extractor import surreal_db
from extractor.document_record import DocumentRecord
from extractor.documents.document_projection import doc_field
from extractor.gcp.deployment import get_gcp_project_details
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import (
    CANCEL_REQUESTED,
    CLOUD_TASK_NAME,
    DOCUMENT_TASK_NAMES,
    IN_FLIGHT_STATUSES,
    TaskPayload,
    document_task_name,
    payload_document_ref,
)

if TYPE_CHECKING:
    from extractor.documents.document_projection import DocumentLike

logger = logging.getLogger(__name__)
_LOG_FORMAT = "[CloudTasks] %s"

# ── Production: Google Cloud Tasks client (lazy singleton) ────────────────────
_tasks_client: tasks_v2.CloudTasksClient | None = None
_tasks_client_lock = threading.Lock()


def get_tasks_client() -> tasks_v2.CloudTasksClient:
    """Return a shared Cloud Tasks client, initialised once."""
    global _tasks_client
    if _tasks_client is None:
        with _tasks_client_lock:
            if _tasks_client is None:
                _tasks_client = tasks_v2.CloudTasksClient()
    return cast(tasks_v2.CloudTasksClient, _tasks_client)


# ── Core dispatcher ───────────────────────────────────────────────────────────


def enqueue(
    task_name: str, payload: TaskPayload, *, countdown: int = 0, preassigned_task_name: str | None = None
) -> None:
    """
    Dispatch a task by name.

    - In production: creates a Cloud Tasks HTTP target task.
    - In development: runs the task in a background daemon thread.

    Args:
        task_name: Name registered in task_handlers.TASK_REGISTRY
                   (e.g. "process_document", "cleanup_expired_documents").
        payload:   JSON-serialisable dict forwarded to the handler; document
                   tasks additionally receive a ``cloud_task_name`` fencing
                   token before dispatch (see DOCUMENT_TASK_NAMES).
        countdown: Seconds to delay before delivery (production only).
    """
    # BUG-14: Validate document tasks have a usable identifier before dispatch.
    # Enqueueing with a null/empty UUID wastes Cloud Tasks quota and causes
    # workers to log "missing document_uuid" and silently return.

    if task_name in DOCUMENT_TASK_NAMES:
        doc_key = payload_document_ref(payload)
        if not doc_key:
            raise ValueError(
                f"enqueue('{task_name}') called with missing document_uuid/document_id. "
                "Payload must include a non-null document identifier."
            )

    safe_countdown = max(0, min(int(countdown or 0), 86400 * 30))
    if settings.DEBUG:
        _enqueue_local(task_name, payload, preassigned_task_name=preassigned_task_name)
    else:
        _enqueue_cloud(task_name, payload, safe_countdown, preassigned_task_name=preassigned_task_name)


def _resolve_queue_path() -> str:
    """Fully-qualified Cloud Tasks queue path shared by dispatch and producer-
    side identity minting. Extracted so a requeue producer can mint the exact
    resource name the dispatcher would have generated — the atomic requeue
    CAS writes it before dispatch, closing the rotation window (P2-3)."""
    details = get_gcp_project_details()
    project = (details or {}).get("project_id")
    region = (
        getattr(settings, "GCP_QUEUE_LOCATION", None)
        or (details or {}).get("region")
        or getattr(settings, "GCP_REGION", "asia-southeast1")
    )
    queue_name = getattr(settings, "CLOUD_TASKS_QUEUE", "extractor-tasks-v2")
    return f"projects/{project}/locations/{region}/queues/{queue_name}"


def mint_document_task_identity() -> str:
    """Pre-generate the backend-correct task resource identity for the atomic
    requeue path: the producer writes it into the requeue CAS and threads it
    into dispatch, so rotation is one mutation rather than two writes with a
    claimable window between them (P2-3). The branch predicate mirrors
    ``enqueue`` exactly — a mismatch would mint an identity the dispatcher
    never uses, silently re-opening the rotation window."""
    if settings.DEBUG:
        return f"local-{uuid.uuid4().hex}"
    return f"{_resolve_queue_path()}/tasks/{uuid.uuid4().hex}"


def enqueue_document_task(
    task_name: str,
    *,
    offline_doc: DocumentLike,
    surreal_uuid: str,
    countdown: int = 0,
    preassigned_task_name: str | None = None,
) -> None:
    """Enqueue a document pipeline task with the backend-appropriate payload key.

    Exactly one argument is authoritative per backend: offline mode keys
    deliveries by the Django row id (``offline_doc["id"]`` on a
    ``DocumentRecord`` or ``offline_doc.id`` on a ``SourceDocument``/
    ``DocumentView``); SurrealDB mode keys them by ``surreal_uuid``. Callers
    pass both because the active backend is a runtime setting; the unused
    argument is ignored. Centralizing the branch keeps the offline flag out
    of view/task call sites.
    """
    if is_offline():
        doc_id = doc_field(offline_doc, "id")
        payload: TaskPayload = {"document_id": doc_id} if doc_id is not None else {}
    else:
        payload = {"document_uuid": str(surreal_uuid)}
    enqueue(task_name, payload, countdown=countdown, preassigned_task_name=preassigned_task_name)


def _enqueue_local(task_name: str, payload: TaskPayload, preassigned_task_name: str | None = None) -> None:
    """Execute task in a daemon thread (local development fallback)."""
    logger.info("[CloudTasks/local] Spawning thread for task '%s'", task_name)

    if task_name in DOCUMENT_TASK_NAMES:
        payload = cast(TaskPayload, {**payload})
        # A preassigned identity means the producer already wrote it into the
        # requeue CAS atomically; the persist below is then an idempotent
        # same-value verification rather than the rotation itself.
        payload.setdefault(CLOUD_TASK_NAME, preassigned_task_name or f"local-{uuid.uuid4().hex}")
        _persist_document_task(task_name, payload)

    from extractor.tasks.task_handlers import ensure_task_registry

    task_registry = ensure_task_registry()

    def _run() -> None:

        task_identity = ""
        if task_name in DOCUMENT_TASK_NAMES:
            task_identity = payload.get(CLOUD_TASK_NAME, "")
        token = document_task_name.set(task_identity)
        try:
            handler = task_registry.get(task_name)
            if handler is None:
                logger.error("[CloudTasks/local] Unknown task: '%s'", task_name)
                return
            handler(payload)
        except Exception as task_err:
            logger.exception("[CloudTasks/local] Task '%s' raised an exception: %s", task_name, task_err)
        finally:
            document_task_name.reset(token)

    thread = threading.Thread(target=_run, daemon=True, name=f"ct-{task_name}")
    thread.start()


def _enqueue_cloud(
    task_name: str, payload: TaskPayload, countdown: int, preassigned_task_name: str | None = None
) -> None:
    """Create a Cloud Tasks HTTP target task for production delivery."""
    details = get_gcp_project_details()
    if not details or not details.get("project_id"):
        message = "Cloud Tasks project details are unavailable; refusing to run a production task on the web service."
        logger.error(_LOG_FORMAT, message)
        raise RuntimeError(message)

    project = details.get("project_id")
    service_url = getattr(settings, "WORKER_URL", "")

    if not project or not service_url:
        message = f"Cloud Tasks worker URL is not configured; task '{task_name}' was not dispatched."
        logger.error(_LOG_FORMAT, message)
        raise RuntimeError(message)

    service_account = (getattr(settings, "CLOUD_TASKS_SERVICE_ACCOUNT", "") or "").strip()
    if not service_account:
        message = "Cloud Tasks OIDC service account is not configured; dispatch was not attempted."
        logger.error(_LOG_FORMAT, message)
        raise RuntimeError(message)

    handler_url = f"{service_url.rstrip('/')}/internal/tasks/{task_name}/"
    # Single home for the construction — producer-side identity minting must
    # compose the identical resource path or the preassigned identity and the
    # dispatched task diverge.
    queue_path = _resolve_queue_path()
    from django.core.serializers.json import DjangoJSONEncoder

    class _CloudTasksEncoder(DjangoJSONEncoder):
        def default(self, obj):
            try:
                return super().default(obj)
            except TypeError:
                # Non-JSON-native values serialize as their repr — a silent
                # re-typing that handlers receive as a plain string. Log the
                # type so an unexpected payload shape is visible at dispatch
                # rather than surfacing as a worker-side mis-parse.
                logger.warning(
                    "Cloud Tasks payload value of type %s serialized via str() fallback",
                    type(obj).__name__,
                )
                return str(obj)

    task_resource_name = preassigned_task_name or f"{queue_path}/tasks/{uuid.uuid4().hex}"
    if task_name in DOCUMENT_TASK_NAMES:
        payload = {**payload, CLOUD_TASK_NAME: task_resource_name}
    body = json.dumps(payload, cls=_CloudTasksEncoder).encode()

    task = tasks_v2.Task(name=task_resource_name)
    task.http_request.http_method = cast(tasks_v2.HttpMethod, tasks_v2.HttpMethod.POST)
    task.http_request.url = handler_url
    task.http_request.headers["Content-Type"] = "application/json"
    task.http_request.body = body
    task.http_request.oidc_token.service_account_email = service_account
    task.http_request.oidc_token.audience = service_url.rstrip("/")

    # Document pipelines can legitimately run ~25 minutes (the worker heartbeat
    # budget is 1500s). Without an explicit dispatch deadline Cloud Tasks gives
    # up at its ~10-minute default and retries while the first delivery is
    # still running. 1740s covers the heartbeat budget with margin and stays
    # under the 30-minute HTTP-task ceiling; the worker request timeout
    # (service-worker.yaml / Pulumi) is aligned to 1800s.
    from google.protobuf import duration_pb2

    task.dispatch_deadline = duration_pb2.Duration(seconds=1740)

    if countdown > 0:
        from google.protobuf import timestamp_pb2

        schedule_time = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=countdown)
        ts = timestamp_pb2.Timestamp()
        ts.FromDatetime(schedule_time)
        task.schedule_time = ts

    try:
        _persist_document_task(task_name, payload)
        client = get_tasks_client()
        response = client.create_task(parent=queue_path, task=task)
        logger.info("[CloudTasks] Task '%s' enqueued: %s", task_name, response.name)
    except Exception as exc:
        from google.api_core.exceptions import AlreadyExists

        # Deterministic non-document task names double as the dedupe key: a
        # retry of an ambiguous create_task (response lost after the commit)
        # finds the original task already queued — exactly the outcome the
        # caller wanted, so the redispatch is success, not failure. Document
        # tasks keep strict semantics: their identities are fencing tokens,
        # and a collision there is an anomaly worth surfacing.
        if isinstance(exc, AlreadyExists) and task_name not in DOCUMENT_TASK_NAMES and preassigned_task_name:
            logger.info(
                "[CloudTasks] Task '%s' already queued as %s; treating duplicate dispatch as success.",
                task_name,
                task_resource_name,
            )
            return
        logger.exception("[CloudTasks] Failed to enqueue task '%s'", task_name)
        raise RuntimeError(f"Cloud Tasks could not enqueue '{task_name}'.") from exc


def list_queued_task_names() -> frozenset[str] | None:
    """Snapshot the queue's live task names in a handful of paged list calls.

    Round-21 OPS-F2: the stale-task reaper probed Cloud Tasks with one serial
    getTask per candidate row — a few hundred healthy-backlog rows burned the
    whole Scheduler deadline in probes before any recovery work, and because
    still-queued rows are never consumed from the scan the same head re-appeared
    every pass, starving the tail indefinitely. One paged listing replaces
    hundreds of serial gets. Returns None when the listing itself fails so the
    caller can fall back to per-row probes; an empty frozenset is a truthful
    empty queue, never a failure signal.
    """
    if _use_local_dispatch_listing_guard():
        return frozenset()
    try:
        client = get_tasks_client()
        names: set[str] = set()
        for task in client.list_tasks(parent=_resolve_queue_path()):
            if task.name:
                names.add(task.name)
        return frozenset(names)
    except Exception as exc:
        logger.warning("[CloudTasks] Queue snapshot listing failed; callers must probe per-row: %s", exc)
        return None


def _use_local_dispatch_listing_guard() -> bool:
    """Local/offline guard mirroring document_task_still_queued's predicate."""
    return bool(settings.DEBUG) or is_offline()


def document_task_still_queued(task_name: str | None) -> bool:
    """Best-effort check that a persisted Cloud Tasks name still exists.

    Used by the stale-task reaper to distinguish a PENDING document that is
    genuinely waiting in the queue from one whose delivery was lost. Returns
    False when the task is gone or the name is missing; returns True when the
    task exists or the lookup itself fails — an unverifiable task is
    conservatively treated as queued so a transient API error cannot trigger
    a duplicate replacement enqueue.
    """
    if not task_name or settings.DEBUG or is_offline():
        return False
    try:
        from google.api_core.exceptions import NotFound

        get_tasks_client().get_task(name=task_name)
        return True
    except NotFound:
        return False
    except Exception as exc:
        # An unverifiable task is treated as still queued: reaping on a
        # transient lookup error would replace a live delivery and burn retry
        # budget. The next reaper sweep re-checks once the API recovers.
        logger.warning("[CloudTasks] Could not verify queued task %s: %s", task_name, exc)
        return True


def _persist_document_task(task_name: str, payload: TaskPayload) -> None:
    """Persist the name before dispatch, so a fast worker or cancellation sees it.

    The write is fenced (P2-3): it applies only while the row's identity is
    blank or already this dispatch's identity — never overwriting a different
    non-empty identity. A superseded dispatch raises identically to a write
    failure, aborting before a task is created for a document another
    producer's rotation now owns; delivering it would no-op at the claim fence
    anyway, so skipping creation is pure savings."""

    if task_name not in DOCUMENT_TASK_NAMES:
        return

    doc_uuid = payload_document_ref(payload)
    if not surreal_db.persist_document_task_identity(str(doc_uuid), payload[CLOUD_TASK_NAME]):
        raise RuntimeError("Could not persist the task identity; dispatch was not attempted.")


def cancel_document_task(doc_uuid: str, document: DocumentRecord | None = None) -> DocumentRecord:
    """Persist cancellation before deleting queued work; retain identity on failure.

    Returns the effective post-cancel document. The status write is guarded,
    so a document that already reached a terminal state keeps it — callers
    must broadcast/message that real status instead of assuming FAILED.
    """
    from google.api_core.exceptions import NotFound

    from extractor.models import DocumentStatus

    document = document or {}

    # Status-guarded write: if a worker reached a terminal state between the
    # caller's snapshot and this write, do not flap a COMPLETED document back
    # to FAILED. The queued-task cleanup below still runs so a stranded
    # Cloud Tasks entry cannot resurrect the document.
    updated = surreal_db.update_document_lifecycle_if_status(
        doc_uuid,
        {"status": DocumentStatus.FAILED, CANCEL_REQUESTED: True, "error_message": "Processing stopped by user."},
        allowed_statuses=IN_FLIGHT_STATUSES,
    )
    if updated is None:
        fetched = surreal_db.get_document(doc_uuid)
        if fetched is None and not document:
            raise RuntimeError("Cancellation could not be saved. Please retry.")
        updated = fetched if fetched is not None else cast(DocumentRecord, dict(document))
    task_name = updated.get(CLOUD_TASK_NAME) or document.get(CLOUD_TASK_NAME)
    if not task_name or settings.DEBUG:
        return cast(DocumentRecord, updated)
    try:
        get_tasks_client().delete_task(name=task_name)
    except NotFound:
        # Already dispatched or deleted; cooperative worker checks remain necessary.
        return cast(DocumentRecord, updated)
    except Exception as exc:
        raise RuntimeError(
            "Processing is marked stopped, but queue cleanup failed. Please retry cancellation."
        ) from exc
    return cast(DocumentRecord, updated)


def abort_inflight_document(
    doc_uuid: str,
    document: DocumentRecord | None = None,
    *,
    owner_id: str | None = None,
) -> None:
    """Cancel queued work for an in-flight document and broadcast FAILED."""
    from extractor.models import DocumentStatus
    from extractor.utils import broadcast_status_change

    raw_document = surreal_db.get_document(doc_uuid) or cast(DocumentRecord, dict(document or {}))
    cancelled = cancel_document_task(doc_uuid, raw_document)
    cancelled_status = cancelled.get("status")
    broadcast_status_change(str(doc_uuid), cancelled_status or DocumentStatus.FAILED, owner_id=owner_id)
