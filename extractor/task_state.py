"""Shared document delivery field names without application or SDK imports."""

from __future__ import annotations

CLOUD_TASK_NAME = "cloud_task_name"
CANCEL_REQUESTED = "cancel_requested"
PENDING_OPERATION = "pending_operation"

# Document statuses that indicate pipeline work is still in flight; used by
# failure paths and stale-task reaping to fence status-guarded updates.
IN_FLIGHT_STATUSES = ["PENDING", "EXTRACTING", "REFINING", "EMBEDDING"]

# Cloud Tasks queue names for the document pipeline. Producers and consumers
# must share these constants instead of raw literals so the wire vocabulary
# has a single source of truth.
PROCESS_DOCUMENT_TASK = "process_document"
REEMBED_DOCUMENT_TASK = "reembed_document"

# Service-account email allowed to invoke OIDC-verified internal endpoints
# (Cloud Tasks workers and Eventarc receivers). Read from settings/env by the
# OIDC verification helpers in task_handlers/eventarc_gcs.
ENV_CLOUD_TASKS_SA = "CLOUD_TASKS_SERVICE_ACCOUNT"
