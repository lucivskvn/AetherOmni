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

"""Shared document delivery field names without application or SDK imports."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Literal, TypedDict

# Task-identity fence for the document pipeline: the Cloud Task name of the
# delivery currently executing on this worker context. SurrealDB write fences
# compare against it so a superseded worker cannot keep a dead document alive.
document_task_name: ContextVar[str] = ContextVar("document_task_name", default="")


class TaskPayload(TypedDict, total=False):
    """Cloud Tasks delivery payload (JSON wire shape).

    ``total=False`` because handlers receive heterogeneous payloads; only
    the keys below are part of the shared vocabulary.

    Document identity: ``doc_uuid`` is the canonical internal identifier.
    On the wire it travels as ``document_uuid`` (SurrealDB mode) or
    ``document_id`` (offline mode, where it carries the Django integer
    primary key). ``document_id`` is also accepted as a read-side alias for
    in-flight deliveries; new producers must emit ``document_uuid`` in
    SurrealDB mode and ``document_id`` only in offline mode.
    """

    document_uuid: str
    document_id: str | int
    cloud_task_name: str
    user_id: str
    text: str
    bucket: str
    name: str
    event: dict[str, object]


CLOUD_TASK_NAME: Literal["cloud_task_name"] = "cloud_task_name"
CANCEL_REQUESTED: Literal["cancel_requested"] = "cancel_requested"
PENDING_OPERATION: Literal["pending_operation"] = "pending_operation"

# Stage-2 completeness flag: False marks a budget/liveness-halted refinement
# whose raw-filled tail the reuse gate must never accept. Single source for
# the write payload, the ORM projection, and the write allowlist.
REFINEMENT_COMPLETE: Literal["refinement_complete"] = "refinement_complete"

# pending_operation marker values: "reembed" is the durable re-embed-owed
# marker; "" clears it. Single source for Python guards and embedded SurrealQL.
PENDING_OP_REEMBED: Literal["reembed"] = "reembed"
PendingOperationValue = Literal["", "reembed"]

# Document statuses that indicate pipeline work is still in flight; used by
# failure paths and stale-task reaping to fence status-guarded updates.
# Canonical document lifecycle status values. models.DocumentStatus reuses
# these constants so the leaf-level IN_FLIGHT_STATUSES set and the Django
# TextChoices share one source of truth without this module importing models.
DocumentStatusValue = Literal["PENDING", "EXTRACTING", "REFINING", "EMBEDDING", "COMPLETED", "FAILED"]
STATUS_PENDING: DocumentStatusValue = "PENDING"
STATUS_EXTRACTING: DocumentStatusValue = "EXTRACTING"
STATUS_REFINING: DocumentStatusValue = "REFINING"
STATUS_EMBEDDING: DocumentStatusValue = "EMBEDDING"
STATUS_COMPLETED: DocumentStatusValue = "COMPLETED"
STATUS_FAILED: DocumentStatusValue = "FAILED"

IN_FLIGHT_STATUSES: list[DocumentStatusValue] = [
    STATUS_PENDING,
    STATUS_EXTRACTING,
    STATUS_REFINING,
    STATUS_EMBEDDING,
]

# Audit-action vocabulary bound to models.AuditAction constants; audit fields
# accept only these values rather than arbitrary strings.
AuditActionValue = Literal[
    "LOGIN",
    "LOGIN_FAILED",
    "LOGOUT",
    "UPLOAD",
    "UPLOAD_CACHED",
    "EXTRACTION_START",
    "EXTRACTION_COMPLETED",
    "EXTRACTION_FAILED",
    "DELETE",
    "PURGE_ALL",
    "DOCUMENT_EDITED",
    "DOCUMENT_REQUEUED",
    "DOCUMENT_CANCELLED",
    "SYSTEM_CONTROL",
    "EXPORT",
    "REEMBED_DEFERRED",
]

# Cloud Tasks queue names for the document pipeline. Producers and consumers
# must share these constants instead of raw literals so the wire vocabulary
# has a single source of truth.
PROCESS_DOCUMENT_TASK = "process_document"
REEMBED_DOCUMENT_TASK = "reembed_document"

# Task names that route through the document pipeline (process + re-embed).
# Fencing and dispatch logic must use this set instead of ad-hoc literals.
DOCUMENT_TASK_NAMES = frozenset({PROCESS_DOCUMENT_TASK, REEMBED_DOCUMENT_TASK})

# Maintenance/auxiliary task names dispatched via /internal/tasks/<name>/.
# Pulumi scheduler jobs (infra/pulumi/__main__.py) carry the same literals in
# the job URI — that file cannot import Django, so keep the two in sync.
CLEANUP_EXPIRED_DOCUMENTS_TASK = "cleanup_expired_documents"
REAP_STALE_TASKS_TASK = "reap_stale_tasks"
STORE_USER_MEMORY_TASK = "store_user_memory"
DIGITALIZE_GCS_OBJECT_TASK = "digitalize_gcs_object"
BACKFILL_ANCHOR_EMBEDDINGS_TASK = "backfill_anchor_embeddings"
BACKFILL_CHUNK_EMBEDDINGS_TASK = "backfill_chunk_embeddings"
BACKFILL_MEMORY_EMBEDDINGS_TASK = "backfill_memory_embeddings"
RECONCILE_SOURCE_ASSETS_TASK = "reconcile_source_assets"

# Service-account email allowed to invoke OIDC-verified internal endpoints
# (Cloud Tasks workers and Eventarc receivers). Read from settings/env by the
# OIDC verification helpers in task_handlers/eventarc_gcs.
ENV_CLOUD_TASKS_SA = "CLOUD_TASKS_SERVICE_ACCOUNT"


def payload_document_ref(payload: TaskPayload) -> str | int | None:
    """Return the document identifier carried by a task payload.

    ``document_uuid`` is the canonical key; ``document_id`` is the offline
    Django-pk key (and read-side alias for in-flight deliveries). Returns
    ``None`` when neither key is present.
    """
    return payload.get("document_uuid") or payload.get("document_id")
