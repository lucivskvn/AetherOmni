"""Shared document delivery field names without application or SDK imports."""

from __future__ import annotations

CLOUD_TASK_NAME = "cloud_task_name"
CANCEL_REQUESTED = "cancel_requested"
PENDING_OPERATION = "pending_operation"

# Document statuses that indicate pipeline work is still in flight; used by
# failure paths and stale-task reaping to fence status-guarded updates.
IN_FLIGHT_STATUSES = ["PENDING", "EXTRACTING", "REFINING", "EMBEDDING"]
