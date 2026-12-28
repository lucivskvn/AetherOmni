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
KORDA SurrealDB Document Store Adapter

Document metadata CRUD, status-guarded and CAS updates, and document
deletion with chunk/cache cascade, split out of ``surreal_db.py``.
Chunk persistence/search lives in ``surreal_chunks`` and system settings
in ``surreal_settings``. Connection/RPC infrastructure, shared offline
stores, and the ``document_task_name`` context are resolved through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.

Error contract: raises ``RuntimeError``/backend errors on transaction and
contract failures; returns ``None``/``{}`` only for absent rows or
CAS/guard-rejected writes the caller must treat as a lost race.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, TypeVar, cast

from extractor.document_record import (
    DocumentAggregatesRecord,
    DocumentRecord,
    DocumentStatusRecord,
    DocumentWritePayload,
)
from extractor.documents.document_projection import DocumentLike, split_document_ids
from extractor.surreal import surreal_offline_store
from extractor.surreal.surreal_offline_store import is_offline
from extractor.surreal.surreal_tenant_scope import (
    anonymous_document_visibility_q,
    document_visibility_q,
    surreal_document_visibility_clause,
    surreal_public_clause,
)
from extractor.task_state import (
    CANCEL_REQUESTED,
    CLOUD_TASK_NAME,
    PENDING_OP_REEMBED,
    PENDING_OPERATION,
    REFINEMENT_COMPLETE,
    STATUS_COMPLETED,
    STATUS_EMBEDDING,
    STATUS_EXTRACTING,
    STATUS_FAILED,
    STATUS_PENDING,
    DocumentStatusValue,
    PendingOperationValue,
)

logger = logging.getLogger(__name__)

_UPDATED_AT_NOW_SQL = "updated_at = time::now()"


# Sentinel for update_document: pass CLEAR_FIELD as a value to set the field
# to NULL/NONE. Plain None still means "leave unchanged" (AUD-324).
CLEAR_FIELD = object()

# Canonical allowlist of writable documents fields; must match schema.surql.
# create_document and _update_document_surreal both filter payloads through it.
VALID_DOCUMENT_FIELDS = {
    "doc_uuid",
    "file",
    "original_filename",
    "file_hash",
    "status",
    "error_message",
    CLOUD_TASK_NAME,
    CANCEL_REQUESTED,
    "uploaded_by_id",
    "is_public",
    "language",
    "author",
    "title",
    "document_type",
    "page_count",
    "raw_markdown",
    "refined_markdown",
    "yaml_metadata",
    "qa_dataset",
    REFINEMENT_COMPLETE,
    "cost_usd",
    "semantic_signature",
    "retry_count",
    "created_at",
    "updated_at",
    "expires_at",
    "input_tokens",
    "output_tokens",
    "publisher",
    "publication_year",
    "license_type",
    "doi",
    PENDING_OPERATION,
}

_DATETIME_FIELDS = frozenset({"created_at", "updated_at", "expires_at"})

# Writable fieldset shared by the status-guarded conditional update on both
# backends (offline ORM leg and Surreal UPDATE leg must accept exactly the
# same keys).
_CONDITIONAL_UPDATE_FIELDS = frozenset({"status", "retry_count", "error_message", CANCEL_REQUESTED})

_DOC_UUID_CONDITION = "doc_uuid = $doc_uuid"
_CANCEL_GUARD_SQL = "cancel_requested != true"


_IDENTIFIER_REGEX = re.compile(r"^[a-zA-Z_]\w*$")


def _validate_field_name(field_name: str) -> None:
    """Ensure field names only contain alphanumeric characters and underscores."""
    if not _IDENTIFIER_REGEX.match(field_name):
        raise ValueError(f"Invalid field name: {field_name}")


def create_document(data: DocumentWritePayload) -> DocumentRecord:
    """Create a new document metadata record in SurrealDB."""

    from extractor import surreal_db

    if is_offline():
        from django.contrib.auth import get_user_model

        from extractor.models import SourceDocument

        # Route creation through the shared update mapper so the writable
        # vocabulary, owner resolution, and expires_at parsing cannot drift
        # from the update paths (the silent-drop class fixed for updates).
        values = _offline_update_values(data, get_user_model())
        # doc_uuid is the Surreal field name; the ORM column is uuid.
        values["uuid"] = data.get("doc_uuid")
        doc = SourceDocument.objects.create(**values)
        return surreal_db.model_to_dict(doc)

    payload = {k: v for k, v in data.items() if v is not None and k in VALID_DOCUMENT_FIELDS}
    # Cast datetime-typed fields from ISO-8601 strings to Python datetime objects so that
    # the SurrealDB driver serialises them as the SurrealDB `datetime` type rather than
    # as opaque strings, which would fail the schema's type-coercion check on INSERT.
    for dt_field in _DATETIME_FIELDS:
        if dt_field in payload:
            payload[dt_field] = surreal_db.coerce_datetime_field(payload[dt_field])
    for k in payload:
        _validate_field_name(k)
    # Deterministic record id derived from doc_uuid: a transport-retried
    # ambiguous commit then replays as an idempotent same-content UPSERT
    # instead of raising the dedupe-index violation that the upload view
    # would misclassify as a concurrent race loss (audit round 8 — the
    # misclassification deleted the committed row's own backing blob).
    # Genuine concurrent same-hash uploads mint distinct doc_uuids, so the
    # unique dedupe index still arbitrates them unchanged.
    # MERGE rather than CONTENT: a replay must converge onto the committed
    # row, and CONTENT's full-replace would strip schema-defaulted fields
    # (author/title TYPE string DEFAULT …) the payload legitimately omits —
    # re-adding them as NONE violates the type coercion (live-contract pin).
    sql = "UPSERT type::record('documents', $record_uuid) MERGE $payload;"
    rows = surreal_db.first_result(surreal_db.run(sql, {"record_uuid": payload.get("doc_uuid"), "payload": payload}))
    return cast(DocumentRecord, rows[0]) if rows else {}


def _apply_user_update(doc, v, user_model):
    if v:
        try:
            doc.uploaded_by = user_model.objects.get(id=v)
        except user_model.DoesNotExist, TypeError, ValueError:
            pass
    else:
        doc.uploaded_by = None


def _apply_expires_update(doc, v):
    if v:
        from extractor.utils import parse_datetime

        doc.expires_at = parse_datetime(v)
    else:
        doc.expires_at = None


def _offline_clear_value(field_name: str) -> Any:
    """Map ``CLEAR_FIELD`` to the field's empty value on the Django mirror.

    SurrealDB ``NONE`` clears any column, but non-nullable Django columns
    need a type-appropriate empty instead: ``""`` for text/file fields,
    ``0`` for numerics, ``False`` for booleans, and the field default for
    JSON. Nullable fields and unresolvable attnames take ``None``.
    """
    from django.db import models

    from extractor.models import SourceDocument

    try:
        field = SourceDocument._meta.get_field(field_name)
    except Exception:
        return None
    if field.null:
        return None
    if isinstance(field, models.BooleanField):
        return False
    if isinstance(field, (models.IntegerField, models.FloatField, models.DecimalField)):
        return field.get_default() if field.has_default() else 0
    if isinstance(field, models.JSONField):
        return field.get_default() if field.has_default() else []
    if isinstance(field, (models.CharField, models.TextField, models.FileField)):
        return ""
    return None


def _apply_offline_doc_update(doc, data: DocumentWritePayload, user_model):
    for k, v in data.items():
        # Match the Surreal leg's writable vocabulary: keys outside
        # VALID_DOCUMENT_FIELDS are dropped online, so offline must reject
        # them too or the backends accept different write sets.
        if k not in VALID_DOCUMENT_FIELDS:
            continue
        # Match the Surreal leg: plain None values are ignored and CLEAR_FIELD
        # is the explicit null marker.
        if v is CLEAR_FIELD:
            if hasattr(doc, k):
                setattr(doc, k, _offline_clear_value(k))
        elif v is None:
            continue
        elif k == "uploaded_by_id":
            _apply_user_update(doc, v, user_model)
        elif k == "expires_at":
            _apply_expires_update(doc, v)
        elif hasattr(doc, k):
            setattr(doc, k, v)


def offline_document_lookup_kwargs(doc_uuid: str | int | None) -> dict[str, Any]:
    """Return ORM filter kwargs for an offline document lookup.

    UUID-shaped ids filter on ``uuid``; anything else is coerced to the
    integer primary key ``id``. Raises ``ValueError`` on ``None`` and on
    non-integer non-UUID input (``int()`` coercion failure propagates).
    """
    if doc_uuid is None:
        raise ValueError("Document lookup requires a uuid or integer id.")
    try:
        uuid.UUID(str(doc_uuid))
        return {"uuid": doc_uuid}
    except ValueError:
        return {"id": int(doc_uuid)}


_T = TypeVar("_T")


def retry_sqlite_lock(operation: Callable[[], _T]) -> _T:  # noqa: UP047  # semgrep 1.187 cannot parse PEP 695 generics alongside PEP 758 dotted excepts  # NOSONAR python:S6796 -- PEP 695 generics would break the semgrep gate's parser alongside PEP 758 excepts; TypeVar is deliberate
    """Retry only transient SQLite lock errors with a small bounded backoff."""

    from django.db import OperationalError, connection

    for attempt in range(3):
        try:
            return operation()
        except OperationalError as exc:
            if connection.vendor != "sqlite" or "locked" not in str(exc).lower() or attempt == 2:
                raise
            retry_number = attempt + 1
            time.sleep(0.05 * retry_number)
    raise RuntimeError("unreachable")


_KEEP_STORED_OWNER = object()


def _resolve_offline_owner_id(value, user_model):
    """Resolve an ``uploaded_by_id`` write for the ORM update paths.

    Returns the user PK when ``value`` names an existing user, ``None`` to
    clear the owner (falsy input — ``CLEAR_FIELD`` is handled separately),
    or ``_KEEP_STORED_OWNER`` when a truthy value cannot be resolved so the
    caller omits the key and the stored owner survives — matching
    ``_apply_user_update``'s keep-on-miss semantics.
    """
    if not value:
        return None
    try:
        return value if user_model.objects.filter(id=value).exists() else _KEEP_STORED_OWNER
    except TypeError, ValueError:
        return _KEEP_STORED_OWNER


def _offline_update_values(data: DocumentWritePayload, user_model):
    from extractor.models import SourceDocument

    # field.attname exposes FK column names (uploaded_by_id) so the SurrealDB
    # field vocabulary resolves to real Django update() kwargs; field.name
    # alone yields 'uploaded_by' and would silently drop the owner update.
    # Restrict to the shared SurrealDB writable vocabulary (mapped onto Django
    # field/attnames) so both backends accept exactly the same key set.
    valid_fields = (
        {field.name for field in SourceDocument._meta.fields} | {field.attname for field in SourceDocument._meta.fields}
    ) & VALID_DOCUMENT_FIELDS
    values = {}
    for key, value in data.items():
        # Match the Surreal leg's `v is not None` filter: plain None values are
        # ignored on both backends; CLEAR_FIELD is the explicit null marker.
        if key not in valid_fields or value is None:
            continue
        if value is CLEAR_FIELD:
            values[key] = _offline_clear_value(key)
        elif key == "uploaded_by_id":
            values[key] = _resolve_offline_owner_id(value, user_model)
        elif key == "expires_at":
            from extractor.utils import parse_datetime

            parsed_expiry = parse_datetime(value)
            if parsed_expiry is None:
                # The Surreal leg's <datetime> cast rejects malformed input and
                # the whole update fails; the offline leg must mirror that
                # rejection — writing None here would silently strip the GDPR
                # expiry while the caller believes it was applied.
                raise ValueError(f"expires_at is not a parseable datetime: {value!r}")
            values[key] = parsed_expiry
        else:
            values[key] = value
    return {key: val for key, val in values.items() if val is not _KEEP_STORED_OWNER}


def _update_document_worker_offline(
    source_document, lookup, data: DocumentWritePayload, user_model, expected_task
) -> DocumentRecord | None:
    from extractor import surreal_db

    values = _offline_update_values(data, user_model)

    def conditional_update() -> DocumentRecord | None:
        from django.utils import timezone

        # Mirror the Surreal leg's _surreal_task_fence: identity + cancel guards
        # apply only under a worker task context; unfenced writes match online.
        query = source_document.objects.filter(**lookup)
        if expected_task:
            query = query.filter(cloud_task_name=expected_task, cancel_requested=False)
        if not values:
            doc = query.first()
            return surreal_db.model_to_dict(doc) if doc else None
        # Round-20 DIVERGE-F2: caller-supplied updated_at (restore/replay
        # stamping) must survive like the Surreal leg — passing it both in
        # values and as a kwarg is a TypeError offline-only.
        values.setdefault("updated_at", timezone.now())
        if query.update(**values) != 1:
            return None
        # Mirror _cas_update_document_offline / claim_document_for_processing:
        # a concurrent delete landing between the atomic update and this read
        # must yield the None no-write sentinel, not crash the worker.
        try:
            return surreal_db.model_to_dict(source_document.objects.get(**lookup))
        except source_document.DoesNotExist:
            return None

    return cast(DocumentRecord | None, retry_sqlite_lock(conditional_update))


def _update_document_offline(doc_uuid, data: DocumentWritePayload) -> DocumentRecord | None:
    from django.contrib.auth import get_user_model
    from django.db import transaction

    from extractor import surreal_db
    from extractor.models import SourceDocument

    user_model = get_user_model()
    try:
        lookup = offline_document_lookup_kwargs(doc_uuid)
    except ValueError:
        return None

    expected_task = surreal_db.document_task_name.get()
    if CANCEL_REQUESTED not in data:
        return _update_document_worker_offline(SourceDocument, lookup, data, user_model, expected_task)

    with transaction.atomic():
        # Mirror the Surreal leg's _surreal_task_fence exactly as the worker
        # leg above applies it: under a worker task context the identity +
        # cancel guards constrain the row regardless of payload shape — a
        # superseded or cancelled worker must not write through this leg
        # either. A fence-missed row surfaces as DoesNotExist and returns the
        # same None no-write sentinel the online zero-row UPDATE yields.
        fenced_lookup = dict(lookup)
        if expected_task:
            fenced_lookup["cloud_task_name"] = expected_task
            fenced_lookup["cancel_requested"] = False
        try:
            doc = SourceDocument.objects.select_for_update().get(**fenced_lookup)
        except SourceDocument.DoesNotExist:
            return None

        _apply_offline_doc_update(doc, data, user_model)
        doc.save()
        return surreal_db.model_to_dict(doc)


def _document_update_payload(data: DocumentWritePayload) -> dict[str, Any]:
    """Writable payload shared by the unconditional and CAS update variants."""
    return {k: v for k, v in data.items() if v is not None and k in VALID_DOCUMENT_FIELDS and k != "doc_uuid"}


def _surreal_set_parts(payload: dict[str, Any], params: dict[str, Any]) -> list[str]:
    """SET fragments plus bound params for a ``documents`` UPDATE payload.

    Shared by the unconditional, status-guarded, and CAS variants so
    ``CLEAR_FIELD``/datetime/param binding cannot drift between them.
    """
    set_parts = []
    for k, v in payload.items():
        _validate_field_name(k)
        if v is CLEAR_FIELD:
            set_parts.append(f"{k} = NONE")
        elif k in ("created_at", "updated_at", "expires_at"):
            set_parts.append(f"{k} = <datetime> ${k}")
            params[k] = v
        else:
            set_parts.append(f"{k} = ${k}")
            params[k] = v
    return set_parts


def _surreal_task_fence(params: dict[str, Any], *, include_cancel: bool = True) -> str:
    """Worker task-identity fence fragment; ``""`` when no task context is set."""
    from extractor import surreal_db

    if task_name := surreal_db.document_task_name.get():
        params["expected_task"] = task_name
        return "cloud_task_name = $expected_task" + (" AND cancel_requested != true" if include_cancel else "")
    return ""


def _surreal_pending_ops_condition(
    allowed_pending_operations: Sequence[PendingOperationValue] | None, params: dict[str, Any]
) -> str | None:
    """``pending_operation`` guard fragment shared by the conditional and CAS variants."""
    if allowed_pending_operations is None:
        return None
    # Rows predating the field hold NONE (DEFAULT applies on create only);
    # treat NONE as the empty marker so legacy docs remain retryable.
    params["allowed_pending_operations"] = list(allowed_pending_operations)
    return (
        "(pending_operation IN $allowed_pending_operations "
        "OR (pending_operation = NONE AND '' IN $allowed_pending_operations))"
    )


def _surreal_task_names_condition(allowed_cloud_task_names: Sequence[str] | None, params: dict[str, Any]) -> str | None:
    """``cloud_task_name`` guard fragment for producer-side identity rotation:
    the requeue CAS must fail when a concurrent producer already rotated the
    identity, or both producers dispatch and the document double-spends the
    pipeline. Mirrors the pending-ops legacy-NONE carve-out so rows predating
    task-identity enforcement remain requeueable when the caller observed
    them as blank."""
    if allowed_cloud_task_names is None:
        return None
    params["allowed_cloud_task_names"] = list(allowed_cloud_task_names)
    return (
        "(cloud_task_name IN $allowed_cloud_task_names OR (cloud_task_name = NONE AND '' IN $allowed_cloud_task_names))"
    )


def _update_document_surreal(doc_uuid, data: DocumentWritePayload) -> DocumentRecord | None:
    from extractor import surreal_db

    # doc_uuid is the record identity used by the WHERE clause and $doc_uuid
    # param; letting payload rewrite it would silently re-key or no-op the
    # update. Identity changes are not a supported operation.
    payload = _document_update_payload(data)
    if not payload:
        return surreal_db.get_document(doc_uuid)

    params: dict[str, Any] = {"doc_uuid": doc_uuid}
    set_parts = _surreal_set_parts(payload, params)
    if "updated_at" not in payload:
        set_parts.append(_UPDATED_AT_NOW_SQL)

    condition = _surreal_task_fence(params)
    where = f"{_DOC_UUID_CONDITION}{' AND ' + condition if condition else ''}"
    sql = f"UPDATE documents SET {', '.join(set_parts)} WHERE {where} RETURN AFTER;"  # nosec B608 # noqa: S608
    rows = surreal_db.first_result(surreal_db.run(sql, params))
    return cast(DocumentRecord, rows[0]) if rows else None


def update_document(doc_uuid: str, data: DocumentWritePayload) -> DocumentRecord | None:
    """Update fields on a document record in SurrealDB.

    Returns ``None`` when the document is missing or the task-identity fence
    rejects the write — the same ``None`` sentinel the guarded variants
    ``update_document_lifecycle_if_status`` / ``update_document_cas`` use; callers must
    treat ``None`` as "no update". ``touch_document`` keeps its ``bool``
    heartbeat contract.
    """
    doc_uuid = str(doc_uuid)

    if is_offline():
        return _update_document_offline(doc_uuid, data)
    return _update_document_surreal(doc_uuid, data)


def touch_document(doc_uuid: str, *, expected_task: str = "") -> bool:
    """Refresh updated_at as a worker-liveness heartbeat for the stale-task reaper.

    When expected_task is given, the write is fenced to the owning Cloud Task
    identity so a superseded worker cannot keep a dead document looking alive.
    """
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)
    from django.utils import timezone

    if is_offline():
        from extractor.models import SourceDocument

        try:
            lookup = offline_document_lookup_kwargs(doc_uuid)
        except TypeError, ValueError:
            return False
        qs = SourceDocument.objects.filter(**lookup)
        if expected_task:
            qs = qs.filter(cloud_task_name=expected_task, cancel_requested=False)
        return cast(bool, qs.update(updated_at=timezone.now()) == 1)

    params: dict[str, Any] = {"doc_uuid": doc_uuid}
    condition = ""
    if expected_task:
        condition = " AND cloud_task_name = $expected_task AND cancel_requested != true"
        params["expected_task"] = expected_task
    sql = f"UPDATE documents SET updated_at = time::now() WHERE doc_uuid = $doc_uuid{condition} RETURN AFTER;"  # nosec B608 # noqa: S608
    return bool(surreal_db.first_result(surreal_db.run(sql, params)))


def _conditional_update_document_offline(
    doc_uuid,
    data: DocumentWritePayload,
    allowed_statuses: Sequence[DocumentStatusValue],
    allowed_pending_operations: Sequence[PendingOperationValue] | None = None,
) -> DocumentRecord | None:
    """Atomic compare-and-swap update guarded by the document's current status."""
    from django.utils import timezone

    from extractor import surreal_db
    from extractor.models import SourceDocument

    try:
        lookup = offline_document_lookup_kwargs(doc_uuid)
    except TypeError, ValueError:
        return None

    payload = {
        k: (_offline_clear_value(k) if v is CLEAR_FIELD else v)
        for k, v in data.items()
        if k in _CONDITIONAL_UPDATE_FIELDS and v is not None
    }
    if not payload:
        return None
    payload["updated_at"] = timezone.now()

    qs = SourceDocument.objects.filter(**lookup, status__in=list(allowed_statuses), cancel_requested=False)
    if allowed_pending_operations is not None:
        qs = qs.filter(pending_operation__in=list(allowed_pending_operations))
    if task_name := surreal_db.document_task_name.get():
        qs = qs.filter(cloud_task_name=task_name)
    updated = qs.update(**payload)
    if updated != 1:
        return None
    try:
        return surreal_db.model_to_dict(SourceDocument.objects.get(**lookup))
    except SourceDocument.DoesNotExist:
        return None


def _conditional_update_document_surreal(
    doc_uuid,
    data: DocumentWritePayload,
    allowed_statuses: Sequence[DocumentStatusValue],
    allowed_pending_operations: Sequence[PendingOperationValue] | None = None,
) -> DocumentRecord | None:
    """SurrealDB counterpart: UPDATE ... WHERE status still in the allowed set."""
    from extractor import surreal_db

    payload = {k: v for k, v in data.items() if k in _CONDITIONAL_UPDATE_FIELDS and v is not None}
    if not payload:
        return None

    params: dict[str, Any] = {"doc_uuid": doc_uuid, "allowed_statuses": list(allowed_statuses)}
    set_parts = _surreal_set_parts(payload, params)
    set_parts.append(_UPDATED_AT_NOW_SQL)

    conditions = [_DOC_UUID_CONDITION, "status IN $allowed_statuses", _CANCEL_GUARD_SQL]
    if pending := _surreal_pending_ops_condition(allowed_pending_operations, params):
        conditions.append(pending)
    if fence := _surreal_task_fence(params, include_cancel=False):
        # Worker task-name fencing: a superseded worker must not mark FAILED a
        # document now claimed by the replacement task.
        conditions.append(fence)
    sql = f"UPDATE documents SET {', '.join(set_parts)} WHERE {' AND '.join(conditions)} RETURN AFTER;"  # nosec B608 # noqa: S608
    rows = surreal_db.first_result(surreal_db.run(sql, params))
    return cast(DocumentRecord, rows[0]) if rows else None


def update_document_lifecycle_if_status(
    doc_uuid: str,
    data: DocumentWritePayload,
    *,
    allowed_statuses: Sequence[DocumentStatusValue],
    allowed_pending_operations: Sequence[PendingOperationValue] | None = None,
) -> DocumentRecord | None:
    """Conditionally update lifecycle fields only while status remains in allowed_statuses.

    Compare-and-swap guard for the reaper, cancel, and failure-write paths:
    a worker that completes or fails the document between the caller's
    snapshot and this write makes the UPDATE match zero rows, so a stale
    snapshot cannot overwrite a fresher terminal state.
    ``allowed_pending_operations`` additionally pins the pending-operation
    marker observed in the scan snapshot so a cleared ``reembed`` marker cannot
    be overwritten by a stale-snapshot write. Restricted to the lifecycle
    field set; callers needing a full-payload CAS must use
    ``surreal_db.update_document_cas`` instead.
    Returns the updated row, or None for any no-write outcome: the CAS guard
    rejected the write, the payload contained no lifecycle fields after
    ``_CONDITIONAL_UPDATE_FIELDS`` filtering, or the document no longer
    exists — the shared ``None`` rejection sentinel used across the update
    family. Callers that must distinguish "guard rejected" from "nothing to
    write" should pre-filter the payload against the lifecycle field set.
    """
    doc_uuid = str(doc_uuid)

    if is_offline():
        return _conditional_update_document_offline(doc_uuid, data, allowed_statuses, allowed_pending_operations)
    return _conditional_update_document_surreal(doc_uuid, data, allowed_statuses, allowed_pending_operations)


def _cas_update_document_offline(
    doc_uuid,
    data: DocumentWritePayload,
    allowed_statuses: Sequence[DocumentStatusValue],
    allowed_pending_operations: Sequence[PendingOperationValue] | None = None,
    allowed_cloud_task_names: Sequence[str] | None = None,
    require_not_cancelled: bool = False,
) -> DocumentRecord | None:
    """Offline counterpart of ``_cas_update_document_surreal``: single-statement
    UPDATE guarded by status so the check-and-write cannot interleave."""
    from django.contrib.auth import get_user_model
    from django.utils import timezone

    from extractor import surreal_db
    from extractor.models import SourceDocument

    try:
        lookup = offline_document_lookup_kwargs(doc_uuid)
    except TypeError, ValueError:
        return None

    values = _offline_update_values(data, get_user_model())
    if not values:
        # Empty effective payload: mirror the Surreal leg, which returns the
        # current document (or None when missing) without applying a guard.
        try:
            doc = SourceDocument.objects.get(**lookup)
        except SourceDocument.DoesNotExist:
            return None
        return surreal_db.model_to_dict(doc)
    # Round-20 DIVERGE-F2: preserve a caller-supplied updated_at — production's
    # _surreal_set_parts honors it, so clobbering here diverges replay/restore
    # semantics offline.
    values.setdefault("updated_at", timezone.now())

    qs = SourceDocument.objects.filter(**lookup, status__in=list(allowed_statuses))
    if require_not_cancelled:
        qs = qs.filter(cancel_requested=False)
    if allowed_pending_operations is not None:
        qs = qs.filter(pending_operation__in=list(allowed_pending_operations))
    if allowed_cloud_task_names is not None:
        qs = qs.filter(cloud_task_name__in=list(allowed_cloud_task_names))
    if task_name := surreal_db.document_task_name.get():
        # Mirror the Surreal leg's task fence: a superseded worker must not write
        # a document now claimed by the replacement task, and a cancelled
        # document rejects worker writes. Non-task callers stay unfenced, as online.
        qs = qs.filter(cloud_task_name=task_name, cancel_requested=False)
    updated = qs.update(**values)
    if updated != 1:
        return None
    try:
        return surreal_db.model_to_dict(SourceDocument.objects.get(**lookup))
    except SourceDocument.DoesNotExist:
        return None


def _cas_update_document_surreal(
    doc_uuid,
    data: DocumentWritePayload,
    allowed_statuses: Sequence[DocumentStatusValue],
    allowed_pending_operations: Sequence[PendingOperationValue] | None = None,
    allowed_cloud_task_names: Sequence[str] | None = None,
    require_not_cancelled: bool = False,
) -> DocumentRecord | None:
    """Full-payload CAS: same field handling as ``_update_document_surreal`` but
    the WHERE clause additionally requires status IN allowed_statuses. Worker
    task-name fencing is preserved when the ContextVar is set."""
    from extractor import surreal_db

    payload = _document_update_payload(data)
    if not payload:
        return surreal_db.get_document(doc_uuid)

    params: dict[str, Any] = {"doc_uuid": doc_uuid, "allowed_statuses": list(allowed_statuses)}
    set_parts = _surreal_set_parts(payload, params)
    if "updated_at" not in payload:
        set_parts.append(_UPDATED_AT_NOW_SQL)

    conditions = [_DOC_UUID_CONDITION, "status IN $allowed_statuses"]
    if require_not_cancelled:
        conditions.append(_CANCEL_GUARD_SQL)
    if pending := _surreal_pending_ops_condition(allowed_pending_operations, params):
        conditions.append(pending)
    if task_names := _surreal_task_names_condition(allowed_cloud_task_names, params):
        conditions.append(task_names)
    if fence := _surreal_task_fence(params):
        conditions.append(fence)
    sql = f"UPDATE documents SET {', '.join(set_parts)} WHERE {' AND '.join(conditions)} RETURN AFTER;"  # nosec B608 # noqa: S608
    rows = surreal_db.first_result(surreal_db.run(sql, params))
    return cast(DocumentRecord, rows[0]) if rows else None


def persist_document_task_identity(doc_uuid: str, task_identity: str) -> bool:
    """Conditionally stamp a dispatch identity onto the document — the write
    applies only while the row's identity is blank/legacy-NONE or already the
    same value. Returns True when the row carries the identity afterwards,
    False when a different non-empty identity owns it (a concurrent rotation
    superseded this dispatch, so persisting would clobber the owner and
    re-open the orphaned-claim window of P2-3).

    Producer-side counterpart of the rotation fence: every dispatch path —
    rotating or not — is safe by construction because the persist can never
    rotate an identity backwards.
    """
    doc_uuid = str(doc_uuid)

    if is_offline():
        from django.db.models import Q

        from extractor.models import SourceDocument

        try:
            lookup = offline_document_lookup_kwargs(doc_uuid)
        except TypeError, ValueError:
            return False
        matched: int = (
            SourceDocument.objects.filter(**lookup)
            .filter(Q(cloud_task_name="") | Q(cloud_task_name=task_identity))
            .update(cloud_task_name=task_identity)
        )
        return matched == 1

    from extractor import surreal_db

    params: dict[str, Any] = {"doc_uuid": doc_uuid, "task_identity": task_identity}
    sql = f"UPDATE documents SET cloud_task_name = $task_identity, updated_at = time::now() WHERE {_DOC_UUID_CONDITION} AND (cloud_task_name IN ['', $task_identity] OR cloud_task_name = NONE) RETURN AFTER;"  # nosec B608 # noqa: S608
    rows = surreal_db.first_result(surreal_db.run(sql, params))
    return bool(rows)


def update_document_cas(
    doc_uuid: str,
    data: DocumentWritePayload,
    *,
    allowed_statuses: Sequence[DocumentStatusValue],
    allowed_pending_operations: Sequence[PendingOperationValue] | None = None,
    allowed_cloud_task_names: Sequence[str] | None = None,
    require_not_cancelled: bool = False,
) -> DocumentRecord | None:
    """Update a document only while its status remains in ``allowed_statuses``.

    General-purpose compare-and-swap for view-layer read-check-write flows:
    unlike ``surreal_db.update_document_lifecycle_if_status`` (reaper field whitelist) this accepts
    the full writable field set. Returns the updated row, or None when the
    status guard rejected the write (the document changed state concurrently)
    — the shared ``None`` rejection sentinel across the update family.
    """
    doc_uuid = str(doc_uuid)

    if is_offline():
        return _cas_update_document_offline(
            doc_uuid,
            data,
            allowed_statuses,
            allowed_pending_operations,
            allowed_cloud_task_names,
            require_not_cancelled,
        )
    return _cas_update_document_surreal(
        doc_uuid, data, allowed_statuses, allowed_pending_operations, allowed_cloud_task_names, require_not_cancelled
    )


def claim_document_for_processing(doc_uuid: str) -> DocumentRecord | None:
    """Atomically claim a pending document for a single processing attempt."""
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)

    if is_offline():
        from extractor.models import DocumentStatus, SourceDocument

        try:
            lookup = offline_document_lookup_kwargs(doc_uuid)
        except TypeError, ValueError:
            return None
        document_id = (
            SourceDocument.objects.filter(**lookup, status=DocumentStatus.PENDING).values_list("id", flat=True).first()
        )
        if document_id is None:
            return None
        claim = SourceDocument.objects.filter(id=document_id, status=DocumentStatus.PENDING, cancel_requested=False)
        if task_name := surreal_db.document_task_name.get():
            claim = claim.filter(cloud_task_name=task_name)
        # Mirror the Surreal leg's claim: claiming for full extraction
        # atomically clears any durable reembed marker so downstream readers
        # never observe a stale pending_operation the online backend would
        # have removed.
        if claim.update(status=DocumentStatus.EXTRACTING, pending_operation="") != 1:
            return None
        # BUG-11: Wrap in try/except — a concurrent delete between the atomic
        # .update() and this .get() would otherwise crash the worker thread.
        try:
            return surreal_db.model_to_dict(SourceDocument.objects.get(id=document_id))
        except SourceDocument.DoesNotExist:
            return None

    params: dict[str, Any] = {"doc_uuid": doc_uuid}
    conditions = [_DOC_UUID_CONDITION, f"status = '{STATUS_PENDING}'", _CANCEL_GUARD_SQL]
    if fence := _surreal_task_fence(params, include_cancel=False):
        conditions.append(fence)
    sql = f"UPDATE documents SET status = '{STATUS_EXTRACTING}', updated_at = time::now(), pending_operation = '' WHERE {' AND '.join(conditions)} RETURN AFTER;"  # nosec B608 # noqa: S608
    rows = surreal_db.first_result(surreal_db.run(sql, params))
    return cast(DocumentRecord, rows[0]) if rows else None


def claim_document_for_reembedding(doc_uuid: str) -> DocumentRecord | None:
    """Claim edited content before changing status or deleting its existing chunks."""

    from extractor import surreal_db
    from extractor.models import DocumentStatus

    doc_uuid = str(doc_uuid)
    task_name = surreal_db.document_task_name.get()
    statuses = [DocumentStatus.PENDING, DocumentStatus.COMPLETED, DocumentStatus.FAILED]
    if is_offline():
        from extractor.models import SourceDocument

        document = surreal_db.get_document(doc_uuid)
        if not document:
            return None
        claim = SourceDocument.objects.filter(
            uuid=document["doc_uuid"],
            status__in=statuses,
            cancel_requested=False,
            pending_operation=PENDING_OP_REEMBED,
        )
        if task_name:
            claim = claim.filter(cloud_task_name=task_name)
        if claim.update(status=DocumentStatus.EMBEDDING) != 1:
            return None
        return surreal_db.get_document(doc_uuid)
    # pending_operation="reembed" is the durable "re-embed owed" marker: it is
    # set before enqueue and cleared on success, so a duplicate at-least-once
    # delivery arriving after completion finds no marker and cannot re-claim.
    params: dict[str, Any] = {"doc_uuid": doc_uuid, "statuses": statuses}
    conditions = [
        _DOC_UUID_CONDITION,
        "status IN $statuses",
        f"pending_operation = '{PENDING_OP_REEMBED}'",
        _CANCEL_GUARD_SQL,
    ]
    if fence := _surreal_task_fence(params, include_cancel=False):
        conditions.append(fence)
    sql = f"UPDATE documents SET status = '{STATUS_EMBEDDING}', updated_at = time::now() WHERE {' AND '.join(conditions)} RETURN AFTER;"  # nosec B608 # noqa: S608
    rows = surreal_db.first_result(surreal_db.run(sql, params))
    return cast(DocumentRecord, rows[0]) if rows else None


def get_document(doc_uuid: str) -> DocumentRecord | None:
    """Retrieve a single document record by UUID."""
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)

    if is_offline():
        from extractor.models import SourceDocument

        try:
            doc = SourceDocument.objects.get(**offline_document_lookup_kwargs(doc_uuid))
            return surreal_db.model_to_dict(doc)
        except SourceDocument.DoesNotExist, ValueError:
            return None

    sql = "SELECT * FROM documents WHERE doc_uuid = $doc_uuid;"
    results = surreal_db.run(sql, {"doc_uuid": doc_uuid})
    rows = surreal_db.first_result(results)
    return cast(DocumentRecord, rows[0]) if rows else None


def get_documents(doc_uuids: list[str]) -> list[DocumentRecord]:
    """Retrieve multiple document records by a list of UUIDs."""
    from extractor import surreal_db

    if not doc_uuids:
        return []

    # Clean and strip possible table prefix (e.g. 'documents:uuid')
    clean_uuids = []
    for u in doc_uuids:
        u_str = str(u).strip()
        if ":" in u_str:
            u_str = u_str.split(":", 1)[1]
        if u_str:
            clean_uuids.append(u_str)

    if not clean_uuids:
        return []

    if is_offline():
        from django.db.models import Q

        from extractor.models import SourceDocument

        uuid_strs, int_ids, _unparsed = split_document_ids(clean_uuids)
        try:
            docs = SourceDocument.objects.filter(Q(id__in=int_ids) | Q(uuid__in=uuid_strs))
            return [surreal_db.model_to_dict(doc) for doc in docs]
        except Exception as exc:
            # Mirror the online leg, which propagates backend failures instead of
            # collapsing them into an empty result set.
            raise RuntimeError("Offline document lookup failed.") from exc

    sql = "SELECT * FROM documents WHERE doc_uuid IN $doc_uuids;"

    results = surreal_db.run(sql, {"doc_uuids": clean_uuids})
    return cast(list[DocumentRecord], surreal_db.first_result(results))


def list_documents(*, user_id: str | None = None, limit: int | None = None) -> list[DocumentRecord]:
    """Retrieve documents from SurrealDB (user-specific + public)."""

    from extractor import surreal_db

    if is_offline():
        from extractor.models import SourceDocument

        if user_id is not None:
            qs = SourceDocument.objects.filter(document_visibility_q(user_id))
        else:
            qs = SourceDocument.objects.all()
        # Round-20 DIVERGE-F8: same total-order tiebreak as the statuses lane —
        # tied created_at timestamps (bulk inserts, restores) must not slice
        # nondeterministically between the two legs.
        qs = qs.order_by("-created_at", "-id")
        if limit is not None:
            qs = qs[: max(1, int(limit))]
        return [surreal_db.model_to_dict(doc) for doc in qs]

    scope = ""
    params: dict[str, Any] = {}
    if user_id is not None:
        scope = f"WHERE {surreal_document_visibility_clause()} "  # nosec B608
        params["user_id"] = str(user_id)
    sql = f"SELECT * FROM documents {scope}ORDER BY created_at DESC, id DESC"  # nosec B608 # noqa: S608 -- static scope clause; values bound
    if limit is not None:
        sql += " LIMIT $limit;"
        params["limit"] = max(1, int(limit))
    else:
        sql += ";"
    return cast(list[DocumentRecord], surreal_db.first_result(surreal_db.run(sql, params)))


# Fields rendered by the dashboard/status snapshot views. Excludes the heavy
# content blobs (raw_markdown, refined_markdown, yaml_metadata, qa_dataset) so
# polling endpoints do not ship megabytes per document per request.
_STATUS_DOC_FIELDS = (
    "id",
    "doc_uuid",
    "uploaded_by_id",
    "status",
    "error_message",
    "title",
    "original_filename",
    "author",
    "language",
    "document_type",
    "publisher",
    "publication_year",
    "license_type",
    "doi",
    "page_count",
    "cost_usd",
    "input_tokens",
    "output_tokens",
    "created_at",
    "updated_at",
)


# Offline ORM legs emit the same key set as the SurrealDB projection; fields
# absent here pass through ``getattr`` because the Django model shares the
# wire name. Overrides cover only genuine shape differences (UUID/str,
# Decimal/float, FK raw id, nullable timestamps).
_OFFLINE_STATUS_FIELD_OVERRIDES: dict[str, Callable[[Any], Any]] = {
    "doc_uuid": lambda doc: str(doc.uuid),
    "uploaded_by_id": lambda doc: str(doc.uploaded_by_id) if doc.uploaded_by_id else None,
    "cost_usd": lambda doc: float(doc.cost_usd),
    "created_at": lambda doc: doc.created_at or None,
    "updated_at": lambda doc: doc.updated_at or None,
}


def _offline_document_statuses(user_id: str | None, limit: int | None) -> list[DocumentStatusRecord]:
    from extractor.models import SourceDocument

    if user_id is not None:
        qs = SourceDocument.objects.filter(document_visibility_q(user_id))
    else:
        qs = SourceDocument.objects.all()
    # Round-17 DASHPOLL-F6: the production read orders created_at DESC, id
    # DESC — a total order. The offline path relied on the model default
    # (-created_at alone), so tied timestamps could straddle the probe
    # window's boundary row in either order between the limited probe and
    # the unbounded poll read, breaking the prefix-invariant the render
    # contract depends on. The explicit tiebreaker restores totality.
    qs = qs.order_by("-created_at", "-id")
    if limit is not None:
        qs = qs[: max(1, int(limit))]
    return [
        cast(
            DocumentStatusRecord,
            {
                field: (
                    _OFFLINE_STATUS_FIELD_OVERRIDES[field](doc)
                    if field in _OFFLINE_STATUS_FIELD_OVERRIDES
                    else getattr(doc, field)
                )
                for field in _STATUS_DOC_FIELDS
            },
        )
        for doc in qs
    ]


def list_document_statuses(*, user_id: str | None = None, limit: int | None = None) -> list[DocumentStatusRecord]:
    """Lightweight document listing for dashboard/status snapshots.

    Same tenant scoping and ordering as ``surreal_db.list_documents`` but projects only
    the fields the dashboard views render, avoiding full-content blobs.
    """

    from extractor import surreal_db

    if is_offline():
        return _offline_document_statuses(user_id, limit)

    field_list = ", ".join(_STATUS_DOC_FIELDS)
    if user_id is not None:
        scope = f"WHERE {surreal_document_visibility_clause()} "  # nosec B608
        params: dict[str, Any] = {"user_id": str(user_id)}
    else:
        scope = ""
        params = {}
    sql = f"SELECT {field_list} FROM documents {scope}ORDER BY created_at DESC, id DESC"  # nosec B608 # noqa: S608 -- static field list and scope clause
    if limit is not None:
        sql += " LIMIT $limit;"
        params["limit"] = max(1, int(limit))
    else:
        sql += ";"
    return cast(list[DocumentStatusRecord], surreal_db.first_result(surreal_db.run(sql, params)))


def list_document_uuids(
    *,
    anonymous: bool = False,
    user_id: str | None = None,
    document_uuids: list[str] | None = None,
) -> list[str]:
    """Return ``doc_uuid`` strings for COMPLETED documents in the requested visibility scope.

    ``anonymous=True`` restricts to the public corpus (``is_public = true``);
    ``user_id`` applies the own + public visibility clause; neither returns
    every document (staff scope). ``document_uuids`` adds an exact-id filter —
    an empty list matches nothing rather than widening the result.

    The COMPLETED predicate is a retrieval-quality boundary, not a visibility
    rule: chunks of in-flight documents are a partial extraction (created
    mid-stage-3 before the completion write), and chunks of FAILED documents
    are grounded in content the pipeline itself adjudicated as broken — both
    must not ground answers, even when the owner explicitly selects the row.
    Completion therefore repartitions the RAG cache scope key for scoped
    users (the uuid set changes), which compounds the explicit completion
    purge as defense-in-depth. Staff scope reaches this function as
    ``user_id=None`` — no visibility clause, the COMPLETED predicate still
    unconditional: the unscoped ``None`` sentinel short-circuit scanned
    chunks of FAILED/in-flight documents for the broadest-reach caller
    class, so staff deliberately resolves the uuid list instead.
    """

    from extractor import surreal_db

    if is_offline():
        from extractor.models import SourceDocument

        qs = SourceDocument.objects.filter(status=STATUS_COMPLETED)
        if anonymous:
            qs = qs.filter(anonymous_document_visibility_q())
        elif user_id is not None:
            qs = qs.filter(document_visibility_q(user_id))
        if document_uuids is not None:
            qs = qs.filter(uuid__in=[str(u) for u in document_uuids])
        return [str(doc.uuid) for doc in qs]

    where_clauses: list[str] = [f"status = '{STATUS_COMPLETED}'"]
    params: dict[str, Any] = {}
    if anonymous:
        where_clauses.append(surreal_public_clause())
    elif user_id is not None:
        where_clauses.append(surreal_document_visibility_clause())
        params["user_id"] = str(user_id)
    if document_uuids is not None:
        where_clauses.append("doc_uuid INSIDE $document_ids")
        params["document_ids"] = [str(u) for u in document_uuids]

    sql = "SELECT doc_uuid FROM documents WHERE " + " AND ".join(where_clauses) + ";"  # nosec B608 # noqa: S608 -- constant literal clauses; values bind through params
    rows = surreal_db.first_result(surreal_db.run(sql, params))
    return [str(r["doc_uuid"]) for r in rows if isinstance(r, dict) and r.get("doc_uuid")]


def list_completed_document_uuids() -> list[str]:
    """Return ``doc_uuid`` strings for COMPLETED documents.

    Used to scope chunk loading for staff/superuser RAG queries where no
    per-user document filter applies.
    """

    from extractor import surreal_db

    if is_offline():
        from extractor.models import DocumentStatus, SourceDocument

        return [
            str(uuid)
            for uuid in SourceDocument.objects.filter(status=DocumentStatus.COMPLETED).values_list("uuid", flat=True)
        ]

    rows = surreal_db.first_result(
        surreal_db.run(f"SELECT doc_uuid FROM documents WHERE status = '{STATUS_COMPLETED}';")  # nosec B608 # noqa: S608 -- constant status literal
    )
    return [str(r["doc_uuid"]) for r in rows if isinstance(r, dict) and r.get("doc_uuid")]


def _document_aggregates_offline(user_id: str | None) -> DocumentAggregatesRecord:
    from django.db.models import Count, Sum

    from extractor.models import DocumentStatus, SourceDocument

    qs = SourceDocument.objects.all()
    if user_id is not None:
        qs = qs.filter(document_visibility_q(user_id))
    agg = qs.aggregate(
        total_cost=Sum("cost_usd"),
        total_in=Sum("input_tokens"),
        total_out=Sum("output_tokens"),
    )
    pages = qs.filter(status=DocumentStatus.COMPLETED).aggregate(total=Sum("page_count"))["total"] or 0
    status_counts = {row["status"]: row["n"] for row in qs.values("status").annotate(n=Count("id"))}
    return DocumentAggregatesRecord(
        total_cost=Decimal(str(agg["total_cost"] or 0)),
        total_in=int(agg["total_in"] or 0),
        total_out=int(agg["total_out"] or 0),
        total_pages=int(pages),
        status_counts=status_counts,
    )


def _aggregate_row(rows: list[Any]) -> dict[str, Any]:
    return rows[0] if rows and isinstance(rows[0], dict) else {}


def get_document_aggregates(*, user_id: str | None = None) -> DocumentAggregatesRecord:
    """Spend/token/page/status aggregates over the visibility-scoped document set.

    ``user_id=None`` aggregates all documents (staff scope); a value scopes to
    own + public rows, matching ``list_document_statuses``.
    """

    from extractor import surreal_db

    if is_offline():
        return _document_aggregates_offline(user_id)

    # Match list_document_statuses scoping: own docs plus the public corpus.
    scope = f" WHERE {surreal_document_visibility_clause()}" if user_id is not None else ""
    params: dict[str, Any] = {"user_id": str(user_id)} if user_id is not None else {}
    cost_rows = surreal_db.first_result(
        surreal_db.run(
            "SELECT math::sum(cost_usd) AS total_cost, math::sum(input_tokens) AS tin, "  # noqa: S608 -- scope is a static clause; values are bound params
            f"math::sum(output_tokens) AS tout FROM documents{scope} GROUP ALL;",  # nosec B608
            params,
        )
    )
    cost_row = _aggregate_row(cost_rows)
    page_rows = surreal_db.first_result(
        surreal_db.run(
            "SELECT math::sum(page_count) AS tp FROM documents"  # noqa: S608 -- scope is a static clause; values are bound params
            f"{scope}{' AND' if scope else ' WHERE'} status = '{STATUS_COMPLETED}' GROUP ALL;",  # nosec B608
            params,
        )
    )
    page_row = _aggregate_row(page_rows)
    status_rows = surreal_db.first_result(
        surreal_db.run(f"SELECT status, count() AS n FROM documents{scope} GROUP BY status;", params)  # nosec B608 # noqa: S608
    )
    status_counts = {str(r.get("status")): int(r.get("n") or 0) for r in (status_rows or []) if isinstance(r, dict)}
    return DocumentAggregatesRecord(
        total_cost=Decimal(str(cost_row.get("total_cost") or 0)),
        total_in=int(cost_row.get("tin") or 0),
        total_out=int(cost_row.get("tout") or 0),
        total_pages=int(page_row.get("tp") or 0),
        status_counts=status_counts,
    )


# Hourly-sweep batch ceilings (round-14 OPS-F3): the cleanup pass performs
# external work per row — GCS blob delete, chunk cascade, audit write — inside
# Cloud Scheduler's 3-minute default deadline, so an unbounded expired or
# stale backlog overran the delivery and chained redeliveries. Bounded
# oldest-first batches converge the backlog over successive hours instead;
# the ordering keeps the bound starvation-free (oldest debt dies first).
EXPIRED_DOCUMENT_SWEEP_LIMIT = 200
STALE_DOCUMENT_SWEEP_LIMIT = 200


def list_expired_documents(now: datetime) -> list[DocumentRecord]:
    """Oldest-first batch of documents whose ``expires_at`` is at or before ``now``.

    Bounded (round-14 OPS-F3): the sweep converges over successive hourly
    passes rather than overrunning the Scheduler deadline in one pass.
    """

    from extractor import surreal_db

    if is_offline():
        from extractor.models import SourceDocument

        return [
            surreal_db.model_to_dict(d)
            for d in SourceDocument.objects.filter(expires_at__lte=now).order_by("expires_at")[
                :EXPIRED_DOCUMENT_SWEEP_LIMIT
            ]
        ]

    from extractor.utils import format_datetime

    # expires_at is `none | datetime` and absent until stage-3 completion, so
    # every in-flight/FAILED row carries NONE. SurrealDB ordering sorts NONE
    # below every datetime, which makes `expires_at <= $now` match those rows:
    # unguarded, the hourly sweep would purge every document still processing
    # or awaiting retry. The Django offline leg excludes NULL rows from `__lte`
    # natively, so the guard is only needed — and only observable — here.
    rows = surreal_db.first_result(
        surreal_db.run(
            "SELECT * FROM documents WHERE expires_at IS NOT NONE AND expires_at <= <datetime> $now ORDER BY expires_at ASC LIMIT $limit;",
            {"now": format_datetime(now), "limit": EXPIRED_DOCUMENT_SWEEP_LIMIT},
        )
    )
    return cast(list[DocumentRecord], rows)


def list_stale_documents(*, states: Sequence[DocumentStatusValue], threshold: datetime) -> list[DocumentRecord]:
    """In-flight documents stale before ``threshold`` plus terminal docs
    (COMPLETED or FAILED) carrying a pending ``reembed`` marker past the same
    threshold.

    ``states`` is the caller's in-flight status vocabulary (e.g.
    ``task_state.IN_FLIGHT_STATUSES``); the re-embed leg is fixed by the
    document lifecycle contract. FAILED rows carry the same re-embed debt as
    COMPLETED rows — the reaper's terminal marking pins the marker into
    FAILED rather than clearing it — so excluding them stranded the debt in
    a state no scan recovered (the FAILED+reembed zombie).
    """

    from extractor import surreal_db

    if is_offline():
        from extractor.models import DocumentStatus, SourceDocument

        stale = SourceDocument.objects.filter(status__in=states, updated_at__lte=threshold).order_by("updated_at")[
            :STALE_DOCUMENT_SWEEP_LIMIT
        ]
        marked = SourceDocument.objects.filter(
            status__in=[DocumentStatus.COMPLETED, DocumentStatus.FAILED],
            pending_operation=PENDING_OP_REEMBED,
            updated_at__lte=threshold,
        ).order_by("updated_at")[:STALE_DOCUMENT_SWEEP_LIMIT]
        return [surreal_db.model_to_dict(d) for d in list(stale) + list(marked)]

    from extractor.utils import format_datetime

    threshold_str = format_datetime(threshold)
    in_flight = surreal_db.first_result(
        surreal_db.run(
            # updated_at IS NOT NONE guards the SurrealDB ordering contract:
            # NONE sorts below every datetime, so an unguarded <= matches rows
            # materialized without the field (e.g. restore-time explicit field
            # lists) — they would scan as permanently stale and churn to FAILED.
            "SELECT * FROM documents WHERE status INSIDE $states AND updated_at IS NOT NONE AND updated_at <= <datetime> $threshold ORDER BY updated_at ASC LIMIT $limit;",
            {"states": list(states), "threshold": threshold_str, "limit": STALE_DOCUMENT_SWEEP_LIMIT},
        )
    )
    sql = f"SELECT * FROM documents WHERE status INSIDE ['{STATUS_COMPLETED}', '{STATUS_FAILED}'] AND pending_operation = '{PENDING_OP_REEMBED}' AND updated_at IS NOT NONE AND updated_at <= <datetime> $threshold ORDER BY updated_at ASC LIMIT $limit;"  # nosec B608 # noqa: S608 -- constant literals; threshold bound
    marked = surreal_db.first_result(
        surreal_db.run(sql, {"threshold": threshold_str, "limit": STALE_DOCUMENT_SWEEP_LIMIT})
    )
    return cast(list[DocumentRecord], (in_flight or []) + (marked or []))


def get_user_total_spend(*, user_id: str | None = None, since: datetime | None = None) -> Decimal:
    """Aggregate monthly/live document spend in SurrealDB without loading document blobs."""

    from extractor import surreal_db

    if is_offline():
        from django.db.models import Sum

        from extractor.models import SourceDocument

        qs = SourceDocument.objects.all()
        if user_id is not None:
            qs = qs.filter(uploaded_by_id=user_id)
        if since is not None:
            # Spend is attributed by last activity (updated_at), matching the
            # worker budget gate — created_at would miss month-boundary runs.
            qs = qs.filter(updated_at__gte=since)
        agg = qs.aggregate(total=Sum("cost_usd"))["total"]
        return Decimal(str(agg or 0))

    from extractor.utils import format_datetime

    clauses: list[str] = []
    params: dict[str, Any] = {}
    if user_id is not None:
        clauses.append("uploaded_by_id = $user_id")
        params["user_id"] = str(user_id)
    if since is not None:
        clauses.append("updated_at >= type::datetime($since)")
        params["since"] = format_datetime(since)

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT math::sum(cost_usd) AS total FROM documents{where_sql} GROUP ALL;"  # nosec B608 # noqa: S608
    rows = surreal_db.first_result(surreal_db.run(sql, params))
    if rows and isinstance(rows[0], dict):
        return Decimal(str(rows[0].get("total") or 0))
    return Decimal(0)


def get_document_by_hash(file_hash: str, *, user_id: str | None = None) -> DocumentRecord | None:
    """Find document by file_hash (optionally for a specific user)."""

    from extractor import surreal_db

    if is_offline():
        from extractor.models import SourceDocument

        qs = SourceDocument.objects.filter(file_hash=file_hash)
        if user_id is not None:
            qs = qs.filter(uploaded_by_id=user_id)
        doc = qs.first()
        return surreal_db.model_to_dict(doc) if doc else None

    if user_id is not None:
        sql = "SELECT * FROM documents WHERE file_hash = $file_hash AND uploaded_by_id = $user_id LIMIT 1;"
        rows = surreal_db.first_result(surreal_db.run(sql, {"file_hash": file_hash, "user_id": str(user_id)}))
    else:
        sql = "SELECT * FROM documents WHERE file_hash = $file_hash LIMIT 1;"
        rows = surreal_db.first_result(surreal_db.run(sql, {"file_hash": file_hash}))
    return cast(DocumentRecord, rows[0]) if rows else None


def count_documents_with_path_excluding(file_path: str, exclude_doc_uuid: str) -> int:
    """Count other documents pointing at the same stored file path.

    The physical blob is identified by ``file`` (the storage path), not
    ``file_hash``: identical content uploaded by different tenants lands at
    different paths, so a hash-wide count would retain blobs that no
    surviving document references.
    """

    from extractor import surreal_db

    if is_offline():
        from django.db.models import Q

        from extractor.models import SourceDocument

        # Build the exclusion only from identifiers Django can actually
        # compare: split_document_ids partitions uuid/int/unparsed so invalid
        # strings never reach uuid__in (which raises ValidationError wholesale).
        uuid_strs, int_ids, _unparsed = split_document_ids([exclude_doc_uuid])
        qs = SourceDocument.objects.filter(file=file_path)
        if uuid_strs or int_ids:
            qs = qs.exclude(Q(uuid__in=uuid_strs) | Q(id__in=int_ids))
        return cast(int, qs.count())

    sql = "SELECT doc_uuid FROM documents WHERE file = $file_path;"
    rows = surreal_db.first_result(surreal_db.run(sql, {"file_path": file_path}))
    return len([r for r in rows if str(r.get("doc_uuid")) != str(exclude_doc_uuid)])


def count_documents_by_file_path(file_paths: list[str]) -> dict[str, int]:
    """Reference counts per stored file path across both backends.

    Used by document/expiry deletion to compute how many documents share
    each physical blob before deciding whether it can be removed. Keyed on
    ``file`` rather than ``file_hash`` so cross-tenant identical uploads —
    which occupy distinct storage paths — never pin each other's blobs.
    """

    from extractor import surreal_db

    paths = [p for p in file_paths if p]
    if not paths:
        return {}
    if is_offline():
        from django.db.models import Count

        from extractor.models import SourceDocument

        counts = SourceDocument.objects.filter(file__in=paths).values("file").annotate(n=Count("file"))
        return {str(item["file"]): item["n"] for item in counts}

    count_sql = "SELECT file, count() AS n FROM documents WHERE file IN $file_paths GROUP BY file;"
    res = surreal_db.first_result(surreal_db.run(count_sql, {"file_paths": paths}))
    return {str(r["file"]): r.get("n", 0) for r in (res or []) if isinstance(r, dict) and "file" in r}


def _supersede_offline_provenance_lineage(file_hash: str, owner_id: str) -> None:
    """Mirror the live delete cascade against the offline provenance stores.

    Round-16 HARNES-H2: the offline delete dropped only chunks and the ORM
    row, leaving the provenance lineage live — anchors kept serving verbatim
    quotes from the deleted document, verified crystals never downgraded,
    and redelivered anchor batches kept landing on a still-active source
    where production's tombstone gate rejects them. Keying mirrors the live
    transaction exactly: lineage resolves by (sha256, owner), active anchors
    supersede through source membership, verified crystals downgrade when
    their citations intersect the superseded set, and the source rows
    tombstone last.
    """
    if not file_hash:
        return
    lineage_source_ids = _offline_lineage_source_ids(file_hash, owner_id)
    if not lineage_source_ids:
        return
    superseded_anchor_ids = _offline_supersede_lineage_anchors(owner_id, lineage_source_ids)
    _offline_downgrade_lineage_crystals(owner_id, superseded_anchor_ids)
    _offline_tombstone_lineage_sources(lineage_source_ids)


def _offline_lineage_source_ids(file_hash: str, owner_id: str) -> set[str]:
    """Source rows belonging to the document's (sha256, owner) lineage — the
    same keying the live delete transaction's LET leg resolves."""
    return {
        sid
        for sid, rec in surreal_offline_store.offline_korda_sources.items()
        if str(rec.get("sha256") or "") == str(file_hash) and str(rec.get("owner_id") or "") == str(owner_id)
    }


def _offline_supersede_lineage_anchors(owner_id: str, lineage_source_ids: set[str]) -> set[str]:
    """Supersede active anchors through source membership; returns the ids."""
    from extractor.provenance_state import ANCHOR_STATUS_ACTIVE, ANCHOR_STATUS_SUPERSEDED

    superseded: set[str] = set()
    for anc in surreal_offline_store.offline_korda_anchors.values():
        if (
            str(anc.get("owner_id") or "") == str(owner_id)
            and anc.get("source_id") in lineage_source_ids
            and anc.get("status") == ANCHOR_STATUS_ACTIVE
        ):
            anc["status"] = ANCHOR_STATUS_SUPERSEDED
            superseded.add(str(anc.get("anchor_id") or ""))
    return superseded


def _offline_downgrade_lineage_crystals(owner_id: str, superseded_anchor_ids: set[str]) -> None:
    """Verified crystals citing any superseded anchor drop to draft — the
    offline mirror of the grounded_in traversal in the live transaction."""
    from extractor.provenance_state import CRYSTAL_STATUS_DRAFT, CRYSTAL_STATUS_VERIFIED

    if not superseded_anchor_ids:
        return
    for crystal in surreal_offline_store.offline_korda_crystals.values():
        if crystal.get("owner_id") != str(owner_id) or crystal.get("status") != CRYSTAL_STATUS_VERIFIED:
            continue
        if any(str(aid) in superseded_anchor_ids for aid in (crystal.get("anchor_ids") or [])):
            crystal["status"] = CRYSTAL_STATUS_DRAFT


def _offline_tombstone_lineage_sources(lineage_source_ids: set[str]) -> None:
    from extractor.provenance_state import SOURCE_STATUS_ACTIVE, SOURCE_STATUS_SUPERSEDED

    for sid in lineage_source_ids:
        source_rec = surreal_offline_store.offline_korda_sources.get(sid)
        if source_rec is not None and source_rec.get("status") == SOURCE_STATUS_ACTIVE:
            source_rec["status"] = SOURCE_STATUS_SUPERSEDED


def _delete_offline_document(doc_uuid: str) -> None:
    from extractor.models import SourceDocument

    surreal_offline_store.offline_chunks.pop(str(doc_uuid), None)
    try:
        doc = SourceDocument.objects.get(**offline_document_lookup_kwargs(doc_uuid))
        if doc and hasattr(doc, "uuid"):
            surreal_offline_store.offline_chunks.pop(str(doc.uuid), None)
        if doc and hasattr(doc, "id"):
            surreal_offline_store.offline_chunks.pop(str(doc.id), None)
        # The lineage key inputs must be read before the ORM row disappears —
        # the same ordering the live path relies on for its cache-erasure
        # keys. owner_id mirrors the provenance rows' owner vocabulary: the
        # uploader FK in string form, empty for ownerless rows.
        _supersede_offline_provenance_lineage(
            str(getattr(doc, "file_hash", "") or ""),
            str(getattr(doc, "uploaded_by_id", "") or ""),
        )
        doc.delete()
    except SourceDocument.DoesNotExist, ValueError:
        pass


def delete_document(doc_uuid: str) -> None:
    """Delete document record and all associated chunks/cache entries."""
    from extractor import surreal_db
    from extractor.surreal import surreal_audit

    doc_uuid = str(doc_uuid)

    if is_offline():
        _delete_offline_document(doc_uuid)
        return

    # BUG-02: Flush cost to MonthlySpendLog before deleting from SurrealDB.
    # Use a non-blocking approach: if flush fails (e.g. corrupt created_at),
    # log a warning and proceed rather than leaving the document permanently
    # undeletable with a hard RuntimeError.
    doc = surreal_db.get_document(doc_uuid)
    if doc:
        cost = doc.get("cost_usd") or 0.0
        if float(cost) > 0 and not doc.get("created_at"):
            # Patch missing created_at with current time so flush can proceed
            from django.utils import timezone as tz

            doc = cast(DocumentRecord, {**doc, "created_at": tz.now()})
            logger.warning(
                "[Delete] doc_uuid=%s has cost_usd=%.6f but no created_at; "
                "using current timestamp for MonthlySpendLog flush.",
                doc_uuid,
                float(cost),
            )
        if not surreal_audit.flush_document_cost(doc):
            logger.error(
                "[Delete] Cost flush failed for doc_uuid=%s; proceeding with delete to avoid soft-bricking.",
                doc_uuid,
            )

    # A1 provenance cascade: the content-addressed lineage is indexed by
    # (sha256, owner), so document deletion can join straight to its provenance
    # rows. Anchors are superseded rather than deleted — quiz evidence
    # deliberately surfaces superseded anchors as tombstones, and a same-bytes
    # re-upload regenerates active anchors at a higher version through the
    # normal ingest path. The source-row UPDATE additionally write-locks the
    # lineage: a concurrent in-flight anchor batch conflicts at commit instead
    # of writing fresh active anchors for a document that no longer exists.
    # Verified crystals citing any lineage anchor lose complete active
    # grounding by the write-path rule and must not keep the label (A4).
    file_hash = str((doc or {}).get("file_hash") or "")
    owner_id = str((doc or {}).get("uploaded_by_id") or "")
    if not file_hash:
        # A missing hash must never widen the join: sha256 is a plain string
        # column where "" is a storable value, so matching on empty would
        # supersede every hashless lineage the owner has. The sentinel matches
        # nothing, turning the cascade statements into no-ops.
        file_hash = "\x00-no-lineage"
    lineage_owner = owner_id
    sql = (
        "BEGIN TRANSACTION;"
        "LET $lineage_sources = (SELECT source_id FROM source WHERE sha256 = $file_hash AND owner_id = $owner_id);"
        "UPDATE anchor SET status = 'superseded'"
        " WHERE status = 'active' AND owner_id = $owner_id"
        " AND source_id INSIDE $lineage_sources.*.source_id;"
        "UPDATE crystal SET status = 'draft'"
        " WHERE status = 'verified' AND owner_id = $owner_id"
        " AND id INSIDE ("
        "  SELECT VALUE in FROM grounded_in"
        "  WHERE out INSIDE ("
        "   SELECT VALUE id FROM anchor"
        "   WHERE owner_id = $owner_id AND source_id INSIDE $lineage_sources.*.source_id"
        "  )"
        " );"
        "UPDATE source SET status = 'superseded', updated_at = time::now()"
        " WHERE sha256 = $file_hash AND owner_id = $owner_id AND status = 'active';"
        "DELETE FROM documents WHERE doc_uuid = $doc_uuid;"
        "DELETE FROM chunks WHERE doc_uuid = $doc_uuid;"
        "DELETE FROM rag_cache WHERE $doc_uuid INSIDE sources;"
        "DELETE FROM context_cache WHERE doc_uuid = $doc_uuid;"
        "COMMIT TRANSACTION;"
    )
    # Content-cache erasure runs BEFORE the delete transaction and its
    # failures propagate (CodeRabbit round-1 on #577): erasing after the
    # commit meant a failed erasure left full document text behind while the
    # deletion reported success — and the retry could no longer recompute the
    # keys because the row was already gone. Erasure-first keeps deletion
    # retryable end-to-end: a failed purge aborts before any destructive
    # write with the document (and hence the key inputs) intact; a purge
    # success followed by a delete-transaction failure costs only future
    # re-extraction spend, never content leakage. Both kv deletes target the
    # same backend as the transaction itself, so the ordering adds no
    # availability coupling the delete did not already carry.
    _purge_document_content_cache(doc_uuid, file_hash, owner_id, doc)
    params = {"doc_uuid": doc_uuid, "file_hash": file_hash, "owner_id": lineage_owner}
    # Surface statement-level ERR entries: an unchecked failure would report a
    # completed delete while leaving ghost document/chunk rows behind. The
    # conflict-retrying primitive covers the transient snapshot-conflict
    # class: every statement is keyed on this document's uuid, so replays
    # after an ambiguous commit are trivially safe, and a raw run would
    # report transient contention as a hard deletion failure.
    surreal_db.execute_write_transaction(sql, params)
    # Post-commit re-purge (CodeRabbit round-2 on #577): the content-cache
    # writers are existence-fenced, but a fenced write that committed BEFORE
    # this delete transaction still post-dates the pre-purge — only a
    # post-commit sweep covers that interleaving. Together the two layers
    # close the resurrection race completely: a write committing after the
    # delete is suppressed by the fence, and one committing before it is
    # erased here. Failure is bounded-residual rather than fatal (the row is
    # already gone, so a retry cannot recompute the keys) — but the fence
    # makes this sweep redundant in the common path, and anything it does
    # catch expires with the 24h TTL.
    try:
        _purge_document_content_cache(doc_uuid, file_hash, owner_id, doc)
    except Exception:
        logger.exception(
            "[Delete] Post-commit content-cache re-purge failed for doc_uuid=%s — "
            "residual entries (if any) expire with their TTL",
            doc_uuid,
        )


def _purge_document_content_cache(doc_uuid: str, file_hash: str, owner_id: str, doc: DocumentLike) -> None:
    """Erase the document's ocr:/refine: kv entries; failures propagate.

    Content-cache erasure (audit round 9 R9-2): the OCR/refine kv entries
    hold the document's full extracted text keyed by owner-scope+hash, and
    the deletion transaction cannot reach them because their keys derive in
    Python. Deletion must erase them or "delete my document" leaves the
    content behind indefinitely — and a same-bytes re-upload would then
    resurrect the text through the cache. The caller invokes this BEFORE the
    destructive transaction precisely so a failure aborts the deletion while
    the row — and therefore the key inputs — still exists for the retry;
    swallowing here would convert a transient backend failure into permanent
    unerased content behind a successful-looking delete (CodeRabbit round-1
    on #577). The owner scope recomputation mirrors ocr_cache_owner exactly —
    duplicated inline because tasks_parsing imports this module and the
    reverse edge would cycle."""
    if file_hash == "\x00-no-lineage":
        return
    from extractor import surreal_db as _sdb

    if owner_id:
        scope = owner_id
    elif doc.get("is_public") if isinstance(doc, dict) else getattr(doc, "is_public", False):
        scope = "public"
    else:
        scope = f"unowned:{doc_uuid}"
    for prefix in ("ocr", "refine"):
        _sdb.kv_cache_delete(f"{prefix}:{scope}:{file_hash}")


def delete_document_with_mirror(doc_uuid: str, doc: DocumentLike) -> None:
    """Delete a document across the primary store and the Django mirror.

    ``doc`` may be a SurrealDB-shaped dict or (offline) a SourceDocument
    instance. In online mode the ORM mirror row is removed best-effort after
    the primary delete so a mirror cleanup failure cannot resurrect the doc.
    """

    from extractor import surreal_db
    from extractor.models import SourceDocument

    doc_uuid = str(doc_uuid)
    if is_offline():
        if isinstance(doc, SourceDocument):
            # Bulk delete hands us the ORM instance directly; mirror
            # _delete_offline_document's chunk-store cleanup or the offline
            # chunk index keeps serving a deleted document's embeddings.
            for key in {doc_uuid, str(doc.uuid), str(doc.id)}:
                surreal_offline_store.offline_chunks.pop(key, None)
            doc.delete()
        else:
            surreal_db.delete_document(doc_uuid)
        return

    surreal_db.delete_document(doc_uuid)
    try:
        SourceDocument.objects.filter(uuid=doc_uuid).delete()
    except Exception as sqlite_cleanup_err:
        logger.debug("[Delete] SQLite cleanup for doc_uuid=%s skipped: %s", doc_uuid, sqlite_cleanup_err)
