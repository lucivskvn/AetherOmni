"""
KORDA SurrealDB Document & Chunk Store Adapter

Document metadata CRUD, status-guarded and CAS updates, chunk
persistence/search, and system-settings helpers split out of
``surreal_db.py``. Connection/RPC infrastructure, shared offline stores,
and the ``document_task_name`` context are resolved through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from extractor import surreal_offline_store
from extractor.document_record import ChunkRecord, DocumentRecord, SystemSettingsRecord
from extractor.surreal_offline_store import is_offline
from extractor.task_state import CANCEL_REQUESTED, CLOUD_TASK_NAME, PENDING_OPERATION
from extractor.tenant_scope import document_visibility_q, surreal_document_visibility_clause

logger = logging.getLogger(__name__)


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
    "language",
    "author",
    "title",
    "document_type",
    "page_count",
    "raw_markdown",
    "refined_markdown",
    "yaml_metadata",
    "qa_dataset",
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


_IDENTIFIER_REGEX = re.compile(r"^[a-zA-Z_]\w*$")


def _validate_field_name(field_name: str) -> None:
    """Ensure field names only contain alphanumeric characters and underscores."""
    if not _IDENTIFIER_REGEX.match(field_name):
        raise ValueError(f"Invalid field name: {field_name}")


def create_document(data: dict) -> DocumentRecord:
    """Create a new document metadata record in SurrealDB."""

    from extractor import surreal_db

    if is_offline():
        from django.contrib.auth import get_user_model

        from extractor.models import DocumentStatus, SourceDocument

        user_model = get_user_model()

        uploaded_by = None
        uid = data.get("uploaded_by_id")
        if uid:
            try:
                uploaded_by = user_model.objects.get(id=uid)
            except user_model.DoesNotExist, TypeError, ValueError:
                uploaded_by = None

        doc = SourceDocument.objects.create(
            uuid=data.get("doc_uuid"),
            file=data.get("file"),
            original_filename=data.get("original_filename", ""),
            file_hash=data.get("file_hash", ""),
            status=data.get("status", DocumentStatus.PENDING),
            uploaded_by=uploaded_by,
            language=data.get("language", ""),
            author=data.get("author", ""),
            title=data.get("title", ""),
            document_type=data.get("document_type", ""),
            page_count=data.get("page_count", 0),
            raw_markdown=data.get("raw_markdown", ""),
            refined_markdown=data.get("refined_markdown", ""),
            yaml_metadata=data.get("yaml_metadata", ""),
            qa_dataset=data.get("qa_dataset") or [],
            cost_usd=data.get("cost_usd", 0.0),
            semantic_signature=data.get("semantic_signature", ""),
            retry_count=data.get("retry_count", 0),
        )
        if data.get("expires_at"):
            from django.utils.dateparse import parse_datetime as django_parse

            doc.expires_at = django_parse(data["expires_at"])
            doc.save()
        return surreal_db.model_to_dict(doc)

    payload = {k: v for k, v in data.items() if v is not None and k in VALID_DOCUMENT_FIELDS}
    # Cast datetime-typed fields from ISO-8601 strings to Python datetime objects so that
    # the SurrealDB driver serialises them as the SurrealDB `datetime` type rather than
    # as opaque strings, which would fail the schema's type-coercion check on INSERT.
    for dt_field in _DATETIME_FIELDS:
        if dt_field in payload:
            payload[dt_field] = surreal_db._parse_datetime_field(payload[dt_field])
    for k in payload:
        _validate_field_name(k)
    sql = "INSERT INTO documents $payload;"
    rows = surreal_db._first_result(surreal_db._run(sql, {"payload": payload}))
    return rows[0] if rows else {}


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
        from django.utils.dateparse import parse_datetime as django_parse

        doc.expires_at = django_parse(v)
    else:
        doc.expires_at = None


def _apply_offline_doc_update(doc, data, user_model):
    for k, v in data.items():
        if k == "uploaded_by_id":
            _apply_user_update(doc, v, user_model)
        elif k == "expires_at":
            _apply_expires_update(doc, v)
        elif hasattr(doc, k):
            setattr(doc, k, v)


def _offline_document_lookup(doc_uuid):
    import uuid

    try:
        uuid.UUID(str(doc_uuid))
        return {"uuid": doc_uuid}
    except ValueError:
        return {"id": int(doc_uuid)}


def _retry_sqlite_lock(operation):
    """Retry only transient SQLite lock errors with a small bounded backoff."""
    import time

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


def _resolve_offline_owner_id(value, user_model):
    """Return value when it names an existing user PK, else None.

    Schema-less callers may pass non-numeric owner ids; an unguarded
    .filter(id=value) would raise ValueError and abort the whole update.
    """
    if not value:
        return None
    try:
        return value if user_model.objects.filter(id=value).exists() else None
    except TypeError, ValueError:
        return None


def _offline_update_values(data, user_model):
    from extractor.models import SourceDocument

    valid_fields = {field.name for field in SourceDocument._meta.fields}
    values = {}
    for key, value in data.items():
        if key not in valid_fields:
            continue
        if key == "uploaded_by_id":
            values[key] = _resolve_offline_owner_id(value, user_model)
        elif value is CLEAR_FIELD:
            values[key] = None
        elif key == "expires_at":
            from django.utils.dateparse import parse_datetime

            values[key] = parse_datetime(value) if value else None
        else:
            values[key] = value
    return values


def _update_document_worker_offline(source_document, lookup, data, user_model, expected_task) -> DocumentRecord:
    from extractor import surreal_db

    values = _offline_update_values(data, user_model)

    def conditional_update():
        from django.utils import timezone

        query = source_document.objects.filter(**lookup, cancel_requested=False)
        if expected_task:
            query = query.filter(cloud_task_name=expected_task)
        if not values:
            doc = query.first()
            return surreal_db.model_to_dict(doc) if doc else {}
        if query.update(**values, updated_at=timezone.now()) != 1:
            return {}
        return surreal_db.model_to_dict(source_document.objects.get(**lookup))

    return _retry_sqlite_lock(conditional_update)


def _update_document_offline(doc_uuid, data) -> DocumentRecord:
    from django.contrib.auth import get_user_model
    from django.db import transaction

    from extractor import surreal_db
    from extractor.models import SourceDocument

    user_model = get_user_model()
    try:
        lookup = _offline_document_lookup(doc_uuid)
    except ValueError:
        return {}

    expected_task = surreal_db.document_task_name.get()
    if CANCEL_REQUESTED not in data:
        return _update_document_worker_offline(SourceDocument, lookup, data, user_model, expected_task)

    with transaction.atomic():
        try:
            doc = SourceDocument.objects.select_for_update().get(**lookup)
        except SourceDocument.DoesNotExist:
            return {}

        _apply_offline_doc_update(doc, data, user_model)
        doc.save()
        return surreal_db.model_to_dict(doc)


def _update_document_surreal(doc_uuid, data) -> DocumentRecord:
    from extractor import surreal_db

    # doc_uuid is the record identity used by the WHERE clause and $doc_uuid
    # param; letting payload rewrite it would silently re-key or no-op the
    # update. Identity changes are not a supported operation.
    payload = {k: v for k, v in data.items() if v is not None and k in VALID_DOCUMENT_FIELDS and k != "doc_uuid"}
    if not payload:
        return surreal_db.get_document(doc_uuid) or {}

    set_parts = []
    params = {"doc_uuid": doc_uuid}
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

    if "updated_at" not in payload:
        set_parts.append("updated_at = time::now()")

    condition = ""
    if task_name := surreal_db.document_task_name.get():
        condition = " AND cloud_task_name = $expected_task AND cancel_requested != true"
        params["expected_task"] = task_name
    sql = f"UPDATE documents SET {', '.join(set_parts)} WHERE doc_uuid = $doc_uuid{condition};"  # nosec B608 # noqa: S608
    rows = surreal_db._first_result(surreal_db._run(sql, params))
    return rows[0] if rows else {}


def update_document(doc_uuid: str, data: dict) -> DocumentRecord:
    """Update fields on a document record in SurrealDB."""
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
            lookup = _offline_document_lookup(doc_uuid)
        except TypeError, ValueError:
            return False
        qs = SourceDocument.objects.filter(**lookup)
        if expected_task:
            qs = qs.filter(cloud_task_name=expected_task, cancel_requested=False)
        return qs.update(updated_at=timezone.now()) == 1

    params: dict[str, Any] = {"doc_uuid": doc_uuid}
    condition = ""
    if expected_task:
        condition = " AND cloud_task_name = $expected_task AND cancel_requested != true"
        params["expected_task"] = expected_task
    sql = f"UPDATE documents SET updated_at = time::now() WHERE doc_uuid = $doc_uuid{condition};"  # nosec B608 # noqa: S608
    return bool(surreal_db._first_result(surreal_db._run(sql, params)))


def _conditional_update_document_offline(doc_uuid, data, allowed_statuses) -> DocumentRecord | None:
    """Atomic compare-and-swap update guarded by the document's current status."""
    from django.utils import timezone

    from extractor import surreal_db
    from extractor.models import SourceDocument

    try:
        lookup = _offline_document_lookup(doc_uuid)
    except TypeError, ValueError:
        return None

    payload = {
        k: (None if v is CLEAR_FIELD else v)
        for k, v in data.items()
        if k in {"status", "retry_count", "error_message", CANCEL_REQUESTED} and v is not None
    }
    if not payload:
        return None
    payload["updated_at"] = timezone.now()

    qs = SourceDocument.objects.filter(**lookup, status__in=list(allowed_statuses), cancel_requested=False)
    if task_name := surreal_db.document_task_name.get():
        qs = qs.filter(cloud_task_name=task_name)
    updated = qs.update(**payload)
    if updated != 1:
        return None
    try:
        return surreal_db.model_to_dict(SourceDocument.objects.get(**lookup))
    except SourceDocument.DoesNotExist:
        return None


def _conditional_update_document_surreal(doc_uuid, data, allowed_statuses) -> DocumentRecord | None:
    """SurrealDB counterpart: UPDATE ... WHERE status still in the allowed set."""
    from extractor import surreal_db

    VALID_FIELDS = {"status", "retry_count", "error_message", CANCEL_REQUESTED}
    payload = {k: v for k, v in data.items() if k in VALID_FIELDS and v is not None}
    if not payload:
        return None

    set_parts = []
    params: dict[str, Any] = {"doc_uuid": doc_uuid, "allowed_statuses": list(allowed_statuses)}
    for k, v in payload.items():
        _validate_field_name(k)
        if v is CLEAR_FIELD:
            set_parts.append(f"{k} = NONE")
        else:
            set_parts.append(f"{k} = ${k}")
            params[k] = v
    set_parts.append("updated_at = time::now()")

    conditions = ["doc_uuid = $doc_uuid", "status IN $allowed_statuses", "cancel_requested != true"]
    if task_name := surreal_db.document_task_name.get():
        # Worker task-name fencing: a superseded worker must not mark FAILED a
        # document now claimed by the replacement task.
        conditions.append("cloud_task_name = $expected_task")
        params["expected_task"] = task_name
    sql = f"UPDATE documents SET {', '.join(set_parts)} WHERE {' AND '.join(conditions)} RETURN AFTER;"  # nosec B608 # noqa: S608
    rows = surreal_db._first_result(surreal_db._run(sql, params))
    return rows[0] if rows else None


def update_document_if_status(doc_uuid: str, data: dict, *, allowed_statuses: list[str]) -> DocumentRecord | None:
    """Conditionally update a document only while its status remains in allowed_statuses.

    Compare-and-swap guard for the stale-task reaper: a worker that completes or
    fails the document between the scan snapshot and this write makes the UPDATE
    match zero rows, so the reaper cannot overwrite a fresher terminal state.
    Restricted to the reaper's narrow field set; views needing a full-payload
    CAS must use ``surreal_db.update_document_cas`` instead.
    Returns the updated row, or None when the guard rejected the write.
    """
    doc_uuid = str(doc_uuid)

    if is_offline():
        return _conditional_update_document_offline(doc_uuid, data, allowed_statuses)
    return _conditional_update_document_surreal(doc_uuid, data, allowed_statuses)


def _cas_update_document_offline(
    doc_uuid, data, allowed_statuses, allowed_pending_operations=None
) -> DocumentRecord | None:
    """Offline counterpart of ``_cas_update_document_surreal``: single-statement
    UPDATE guarded by status so the check-and-write cannot interleave."""
    from django.contrib.auth import get_user_model
    from django.utils import timezone

    from extractor import surreal_db
    from extractor.models import SourceDocument

    try:
        lookup = _offline_document_lookup(doc_uuid)
    except TypeError, ValueError:
        return None

    values = _offline_update_values(data, get_user_model())
    if not values:
        return None
    values["updated_at"] = timezone.now()

    qs = SourceDocument.objects.filter(**lookup, status__in=list(allowed_statuses))
    # Guard only writes that do not carry the cancellation control field:
    # restart/retry legitimately clears cancel_requested on a stopped doc, and
    # filtering on the pre-write value would reject that CAS offline while the
    # online path (which checks cancel_requested only under a worker task
    # fence) allows it.
    if "cancel_requested" not in data:
        qs = qs.filter(cancel_requested=False)
    if allowed_pending_operations is not None:
        qs = qs.filter(pending_operation__in=list(allowed_pending_operations))
    updated = qs.update(**values)
    if updated != 1:
        return None
    try:
        return surreal_db.model_to_dict(SourceDocument.objects.get(**lookup))
    except SourceDocument.DoesNotExist:
        return None


def _cas_update_document_surreal(
    doc_uuid, data, allowed_statuses, allowed_pending_operations=None
) -> DocumentRecord | None:
    """Full-payload CAS: same field handling as ``_update_document_surreal`` but
    the WHERE clause additionally requires status IN allowed_statuses. Worker
    task-name fencing is preserved when the ContextVar is set."""
    from extractor import surreal_db

    payload = {k: v for k, v in data.items() if v is not None and k in VALID_DOCUMENT_FIELDS and k != "doc_uuid"}
    if not payload:
        return surreal_db.get_document(doc_uuid) or {}

    set_parts = []
    params: dict[str, Any] = {"doc_uuid": doc_uuid, "allowed_statuses": list(allowed_statuses)}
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

    if "updated_at" not in payload:
        set_parts.append("updated_at = time::now()")

    conditions = ["doc_uuid = $doc_uuid", "status IN $allowed_statuses"]
    if allowed_pending_operations is not None:
        # Rows predating the field hold NONE (DEFAULT applies on create only);
        # treat NONE as the empty marker so legacy docs remain retryable.
        conditions.append(
            "(pending_operation IN $allowed_pending_operations "
            "OR (pending_operation = NONE AND '' IN $allowed_pending_operations))"
        )
        params["allowed_pending_operations"] = list(allowed_pending_operations)
    if task_name := surreal_db.document_task_name.get():
        conditions.append("cloud_task_name = $expected_task AND cancel_requested != true")
        params["expected_task"] = task_name
    sql = f"UPDATE documents SET {', '.join(set_parts)} WHERE {' AND '.join(conditions)};"  # nosec B608 # noqa: S608
    rows = surreal_db._first_result(surreal_db._run(sql, params))
    return rows[0] if rows else None


def update_document_cas(
    doc_uuid: str,
    data: dict,
    *,
    allowed_statuses: list[str],
    allowed_pending_operations: list[str] | None = None,
) -> DocumentRecord | None:
    """Update a document only while its status remains in ``allowed_statuses``.

    General-purpose compare-and-swap for view-layer read-check-write flows:
    unlike ``surreal_db.update_document_if_status`` (reaper field whitelist) this accepts
    the full writable field set. Returns the updated row, or None when the
    status guard rejected the write (the document changed state concurrently).
    """
    doc_uuid = str(doc_uuid)

    if is_offline():
        return _cas_update_document_offline(doc_uuid, data, allowed_statuses, allowed_pending_operations)
    return _cas_update_document_surreal(doc_uuid, data, allowed_statuses, allowed_pending_operations)


def claim_document_for_processing(doc_uuid: str) -> DocumentRecord | None:
    """Atomically claim a pending document for a single processing attempt."""
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)

    if is_offline():
        from extractor.models import DocumentStatus, SourceDocument

        try:
            import uuid

            try:
                document_id = (
                    SourceDocument.objects.filter(uuid=uuid.UUID(doc_uuid), status=DocumentStatus.PENDING)
                    .values_list("id", flat=True)
                    .first()
                )
            except ValueError:
                pending_docs = SourceDocument.objects.filter(id=int(doc_uuid), status=DocumentStatus.PENDING)
                document_id = pending_docs.values_list("id", flat=True).first()
        except TypeError, ValueError:
            return None
        if document_id is None:
            return None
        claim = SourceDocument.objects.filter(id=document_id, status=DocumentStatus.PENDING, cancel_requested=False)
        if task_name := surreal_db.document_task_name.get():
            claim = claim.filter(cloud_task_name=task_name)
        if claim.update(status=DocumentStatus.EXTRACTING) != 1:
            return None
        # BUG-11: Wrap in try/except — a concurrent delete between the atomic
        # .update() and this .get() would otherwise crash the worker thread.
        try:
            return surreal_db.model_to_dict(SourceDocument.objects.get(id=document_id))
        except SourceDocument.DoesNotExist:
            return None

    params = {"doc_uuid": doc_uuid}
    sql = (
        "UPDATE documents SET status = 'EXTRACTING', updated_at = time::now(), pending_operation = '' "
        "WHERE doc_uuid = $doc_uuid AND status = 'PENDING' AND cancel_requested != true RETURN AFTER;"
    )
    if task_name := surreal_db.document_task_name.get():
        params["expected_task"] = task_name
        sql = (
            "UPDATE documents SET status = 'EXTRACTING', updated_at = time::now(), pending_operation = '' "
            "WHERE doc_uuid = $doc_uuid AND status = 'PENDING' "
            "AND cloud_task_name = $expected_task AND cancel_requested != true RETURN AFTER;"
        )
    rows = surreal_db._first_result(surreal_db._run(sql, params))
    return rows[0] if rows else None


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
        claim = SourceDocument.objects.filter(uuid=document["doc_uuid"], status__in=statuses, cancel_requested=False)
        if task_name:
            claim = claim.filter(cloud_task_name=task_name)
        if claim.update(status=DocumentStatus.EMBEDDING) != 1:
            return None
        return surreal_db.get_document(doc_uuid)
    if task_name:
        sql = (
            "UPDATE documents SET status = 'EMBEDDING', updated_at = time::now() "
            "WHERE doc_uuid = $doc_uuid AND status IN $statuses "
            "AND cancel_requested != true AND cloud_task_name = $expected_task RETURN AFTER;"
        )
        params: dict[str, Any] = {"doc_uuid": doc_uuid, "statuses": statuses, "expected_task": task_name}
    else:
        sql = (
            "UPDATE documents SET status = 'EMBEDDING', updated_at = time::now() "
            "WHERE doc_uuid = $doc_uuid AND status IN $statuses AND cancel_requested != true RETURN AFTER;"
        )
        params = {"doc_uuid": doc_uuid, "statuses": statuses}
    rows = surreal_db._first_result(surreal_db._run(sql, params))
    return rows[0] if rows else None


def get_document(doc_uuid: str) -> DocumentRecord | None:
    """Retrieve a single document record by UUID."""
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)

    if is_offline():
        from extractor.models import SourceDocument

        try:
            import uuid

            try:
                uuid.UUID(str(doc_uuid))
                doc = SourceDocument.objects.get(uuid=doc_uuid)
            except ValueError:
                doc = SourceDocument.objects.get(id=int(doc_uuid))
            return surreal_db.model_to_dict(doc)
        except SourceDocument.DoesNotExist, ValueError:
            return None

    sql = "SELECT * FROM documents WHERE doc_uuid = $doc_uuid;"
    results = surreal_db._run(sql, {"doc_uuid": doc_uuid})
    rows = surreal_db._first_result(results)
    return rows[0] if rows else None


def _split_offline_document_ids(clean_uuids: list[str]) -> tuple[list[int], list[str]]:
    """Split lookup keys into integer PKs and valid UUID strings.

    Invalid UUID strings make the ORM raise ValidationError for the whole
    IN clause — one bad entry must not drop the rest of the batch.
    """
    import uuid as _uuid

    int_ids: list[int] = []
    uuid_strs: list[str] = []
    for item in clean_uuids:
        try:
            int_ids.append(int(item))
            continue
        except ValueError, TypeError:
            pass
        try:
            _uuid.UUID(str(item))
        except ValueError, TypeError, AttributeError:
            continue
        uuid_strs.append(str(item))
    return int_ids, uuid_strs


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

        int_ids, uuid_strs = _split_offline_document_ids(clean_uuids)
        try:
            docs = SourceDocument.objects.filter(Q(id__in=int_ids) | Q(uuid__in=uuid_strs))
            return [surreal_db.model_to_dict(doc) for doc in docs]
        except Exception as exc:
            logger.debug("[SurrealDB] Offline surreal_db.get_documents lookup failed: %s", exc)
            return []

    sql = "SELECT * FROM documents WHERE doc_uuid IN $doc_uuids;"

    results = surreal_db._run(sql, {"doc_uuids": clean_uuids})
    return surreal_db._first_result(results)


def list_documents(user_id: str | None = None, limit: int | None = None) -> list[DocumentRecord]:
    """Retrieve documents from SurrealDB (user-specific + public)."""

    from extractor import surreal_db

    if is_offline():
        from extractor.models import SourceDocument

        if user_id:
            qs = SourceDocument.objects.filter(document_visibility_q(user_id))
        else:
            qs = SourceDocument.objects.all()
        if limit is not None:
            qs = qs[: max(1, int(limit))]
        return [surreal_db.model_to_dict(doc) for doc in qs]

    if user_id:
        if limit is not None:
            return surreal_db._first_result(
                surreal_db._run(
                    f"SELECT * FROM documents WHERE {surreal_document_visibility_clause()} "  # nosec B608 # noqa: S608 -- static scope clause; values bound
                    "ORDER BY created_at DESC LIMIT $limit;",
                    {"user_id": str(user_id), "limit": max(1, int(limit))},
                )
            )
        return surreal_db._first_result(
            surreal_db._run(
                f"SELECT * FROM documents WHERE {surreal_document_visibility_clause()} "  # nosec B608 # noqa: S608 -- static scope clause; values bound
                "ORDER BY created_at DESC;",
                {"user_id": str(user_id)},
            )
        )
    if limit is not None:
        return surreal_db._first_result(
            surreal_db._run(
                "SELECT * FROM documents ORDER BY created_at DESC LIMIT $limit;", {"limit": max(1, int(limit))}
            )
        )
    return surreal_db._first_result(surreal_db._run("SELECT * FROM documents ORDER BY created_at DESC;"))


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


def _offline_document_statuses(user_id: str | None, limit: int | None) -> list[dict]:
    from extractor.models import SourceDocument

    if user_id:
        qs = SourceDocument.objects.filter(document_visibility_q(user_id))
    else:
        qs = SourceDocument.objects.all()
    if limit is not None:
        qs = qs[: max(1, int(limit))]
    return [
        {
            "id": doc.id,
            "doc_uuid": str(doc.uuid),
            "uploaded_by_id": str(doc.uploaded_by_id) if doc.uploaded_by_id else None,
            "status": doc.status,
            "error_message": doc.error_message,
            "title": doc.title,
            "original_filename": doc.original_filename,
            "author": doc.author,
            "language": doc.language,
            "document_type": doc.document_type,
            "publisher": doc.publisher,
            "publication_year": doc.publication_year,
            "license_type": doc.license_type,
            "doi": doc.doi,
            "page_count": doc.page_count,
            "cost_usd": float(doc.cost_usd),
            "input_tokens": doc.input_tokens,
            "output_tokens": doc.output_tokens,
            "created_at": doc.created_at if doc.created_at else None,
            "updated_at": doc.updated_at if doc.updated_at else None,
        }
        for doc in qs
    ]


def list_document_statuses(user_id: str | None = None, limit: int | None = None) -> list[dict]:
    """Lightweight document listing for dashboard/status snapshots.

    Same tenant scoping and ordering as ``surreal_db.list_documents`` but projects only
    the fields the dashboard views render, avoiding full-content blobs.
    """

    from extractor import surreal_db

    if is_offline():
        return _offline_document_statuses(user_id, limit)

    field_list = ", ".join(_STATUS_DOC_FIELDS)
    if user_id:
        scope = f"WHERE {surreal_document_visibility_clause()} "  # nosec B608
        params: dict[str, Any] = {"user_id": str(user_id)}
    else:
        scope = ""
        params = {}
    sql = f"SELECT {field_list} FROM documents {scope}ORDER BY created_at DESC"  # nosec B608 # noqa: S608 -- static field list and scope clause
    if limit is not None:
        sql += " LIMIT $limit;"
        params["limit"] = max(1, int(limit))
    else:
        sql += ";"
    return surreal_db._first_result(surreal_db._run(sql, params))


def get_user_total_spend(user_id: str | None = None, since: datetime | None = None) -> Decimal:
    """Aggregate monthly/live document spend in SurrealDB without loading document blobs."""

    from extractor import surreal_db

    if is_offline():
        from django.db.models import Sum

        from extractor.models import SourceDocument

        qs = SourceDocument.objects.all()
        if user_id:
            qs = qs.filter(uploaded_by_id=user_id)
        if since is not None:
            # Spend is attributed by last activity (updated_at), matching the
            # worker budget gate — created_at would miss month-boundary runs.
            qs = qs.filter(updated_at__gte=since)
        agg = qs.aggregate(total=Sum("cost_usd"))["total"]
        return Decimal(str(agg or 0))

    clauses: list[str] = []
    params: dict[str, Any] = {}
    if user_id:
        clauses.append("uploaded_by_id = $user_id")
        params["user_id"] = str(user_id)
    if since is not None:
        clauses.append("updated_at >= type::datetime($since)")
        params["since"] = since.isoformat()

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT math::sum(cost_usd) AS total FROM documents{where_sql} GROUP ALL;"  # nosec B608 # noqa: S608
    rows = surreal_db._first_result(surreal_db._run(sql, params))
    if rows and isinstance(rows[0], dict):
        return Decimal(str(rows[0].get("total") or 0))
    return Decimal(0)


def get_document_by_hash(file_hash: str, user_id: str | None = None) -> DocumentRecord | None:
    """Find document by file_hash (optionally for a specific user)."""

    from extractor import surreal_db

    if is_offline():
        from extractor.models import SourceDocument

        qs = SourceDocument.objects.filter(file_hash=file_hash)
        if user_id:
            qs = qs.filter(uploaded_by_id=user_id)
        doc = qs.first()
        return surreal_db.model_to_dict(doc) if doc else None

    if user_id:
        sql = "SELECT * FROM documents WHERE file_hash = $file_hash AND uploaded_by_id = $user_id LIMIT 1;"
        rows = surreal_db._first_result(surreal_db._run(sql, {"file_hash": file_hash, "user_id": str(user_id)}))
    else:
        sql = "SELECT * FROM documents WHERE file_hash = $file_hash LIMIT 1;"
        rows = surreal_db._first_result(surreal_db._run(sql, {"file_hash": file_hash}))
    return rows[0] if rows else None


def count_documents_with_hash_excluding(file_hash: str, exclude_doc_uuid: str) -> int:
    """Count other documents sharing a content hash (de-dup reference count)."""

    from extractor import surreal_db

    if is_offline():
        from django.db.models import Q

        from extractor.models import SourceDocument

        try:
            int_id = int(exclude_doc_uuid)
            return (
                SourceDocument.objects.filter(file_hash=file_hash)
                .exclude(Q(id=int_id) | Q(uuid=str(exclude_doc_uuid)))
                .count()
            )
        except ValueError, TypeError:
            return SourceDocument.objects.filter(file_hash=file_hash).exclude(uuid=str(exclude_doc_uuid)).count()

    sql = "SELECT doc_uuid FROM documents WHERE file_hash = $file_hash;"
    rows = surreal_db._first_result(surreal_db._run(sql, {"file_hash": file_hash}))
    return len([r for r in rows if str(r.get("doc_uuid")) != str(exclude_doc_uuid)])


def count_documents_by_file_hash(file_hashes: list[str]) -> dict[str, int]:
    """Reference counts per file_hash across both backends.

    Used by bulk delete to compute how many documents share each stored
    file before deciding whether the physical blob can be removed.
    """

    from extractor import surreal_db

    hashes = [h for h in file_hashes if h]
    if not hashes:
        return {}
    if is_offline():
        from django.db.models import Count

        from extractor.models import SourceDocument

        counts = SourceDocument.objects.filter(file_hash__in=hashes).values("file_hash").annotate(n=Count("file_hash"))
        return {item["file_hash"]: item["n"] for item in counts}

    count_sql = "SELECT file_hash, count() AS n FROM documents WHERE file_hash IN $file_hashes GROUP BY file_hash;"
    res = surreal_db._first_result(surreal_db._run(count_sql, {"file_hashes": hashes}))
    return {r["file_hash"]: r.get("n", 0) for r in (res or []) if isinstance(r, dict) and "file_hash" in r}


# ── System Settings helpers ─────────────────────────────────────────────────


_SYSTEM_SETTINGS_CACHE_KEY = "surreal:system_settings"
_SYSTEM_SETTINGS_CACHE_TTL = 30


def get_system_settings() -> SystemSettingsRecord:
    """Get the global system settings record. Creates default if missing."""

    from extractor import surreal_db

    if is_offline():
        from extractor.models import SystemSettings

        s = SystemSettings.get_settings()
        return surreal_db._settings_to_dict(s)

    # Settings change rarely but are read on every page render; a short TTL
    # avoids one extra RPC per request. Enforcement paths (budget checks) read
    # system_settings:1 transactionally and are unaffected by this cache.
    from django.core.cache import cache

    cached = cache.get(_SYSTEM_SETTINGS_CACHE_KEY)
    if cached is not None:
        # Return a copy: callers may mutate the dict (e.g. settings migration
        # flows), and the cached object must stay pristine for other readers.
        return cast(SystemSettingsRecord, dict(cached))

    sql = "SELECT * FROM system_settings:1;"
    rows = surreal_db._first_result(surreal_db._run(sql))
    if rows:
        result = rows[0]
    else:
        # Create default settings if empty. Provider credentials are deployment-managed.
        default_data = {"monthly_budget_usd": 10.0, "selected_model": "auto", "currency": "auto"}
        rows = surreal_db._first_result(
            surreal_db._run("UPSERT system_settings:1 CONTENT $data;", {"data": default_data})
        )
        result = rows[0] if rows else default_data
    # Cache a copy so caller-side mutation cannot poison the shared entry.
    cache.set(_SYSTEM_SETTINGS_CACHE_KEY, dict(result), _SYSTEM_SETTINGS_CACHE_TTL)
    return result


# Provider credentials are intentionally excluded from ALLOWED_SETTINGS_KEYS.
# They must only be resolved from GCP Secret Manager or environment variables.
ALLOWED_SETTINGS_KEYS = frozenset(
    {
        "monthly_budget_usd",
        "selected_model",
        "currency",
        "csrf_trusted_origins",
        "source_library_uri",
    }
)


def save_system_settings(data: dict) -> SystemSettingsRecord:
    """Upsert system settings record in SurrealDB."""

    from extractor import surreal_db

    if is_offline():
        from extractor.models import SystemSettings

        s = SystemSettings.get_settings()
        for k, v in data.items():
            if hasattr(s, k) and k in ALLOWED_SETTINGS_KEYS:
                setattr(s, k, v)
        s.save()
        return surreal_db._settings_to_dict(s)

    payload = {k: v for k, v in data.items() if v is not None and k in ALLOWED_SETTINGS_KEYS}
    if "monthly_budget_usd" in payload:
        payload["monthly_budget_usd"] = float(payload["monthly_budget_usd"])
    sql = "UPSERT system_settings:1 MERGE $data;"
    rows = surreal_db._first_result(surreal_db._run(sql, {"data": payload}))
    from django.core.cache import cache

    cache.delete(_SYSTEM_SETTINGS_CACHE_KEY)
    return rows[0] if rows else {}


def _delete_offline_document(doc_uuid: str) -> None:
    from extractor.models import SourceDocument

    surreal_offline_store.offline_chunks.pop(str(doc_uuid), None)
    try:
        import uuid

        try:
            uuid.UUID(str(doc_uuid))
            doc = SourceDocument.objects.get(uuid=doc_uuid)
        except ValueError:
            doc = SourceDocument.objects.get(id=int(doc_uuid))
        if doc and hasattr(doc, "uuid"):
            surreal_offline_store.offline_chunks.pop(str(doc.uuid), None)
        if doc and hasattr(doc, "id"):
            surreal_offline_store.offline_chunks.pop(str(doc.id), None)
        doc.delete()
    except SourceDocument.DoesNotExist, ValueError:
        pass


def delete_document(doc_uuid: str) -> None:
    """Delete document record and all associated chunks/cache entries."""
    from extractor import surreal_audit, surreal_db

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
        if not surreal_audit._flush_document_cost(doc):
            logger.error(
                "[Delete] Cost flush failed for doc_uuid=%s; proceeding with delete to avoid soft-bricking.",
                doc_uuid,
            )

    sql = (
        "BEGIN TRANSACTION;"
        "DELETE FROM documents WHERE doc_uuid = $doc_uuid;"
        "DELETE FROM chunks WHERE doc_uuid = $doc_uuid;"
        "DELETE FROM rag_cache WHERE $doc_uuid INSIDE sources;"
        "DELETE FROM context_cache WHERE doc_uuid = $doc_uuid;"
        "COMMIT TRANSACTION;"
    )
    surreal_db._run(sql, {"doc_uuid": doc_uuid})


def delete_document_with_mirror(doc: Any, doc_uuid: str) -> None:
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
            doc.delete()
        else:
            surreal_db.delete_document(doc_uuid)
        return

    surreal_db.delete_document(doc_uuid)
    try:
        SourceDocument.objects.filter(uuid=doc_uuid).delete()
    except Exception as sqlite_cleanup_err:
        logger.debug("[Delete] SQLite cleanup for doc_uuid=%s skipped: %s", doc_uuid, sqlite_cleanup_err)


# ── Chunk helpers ─────────────────────────────────────────────────────────────


# Deterministic record ids (doc_uuid:chunk_index) make chunk writes idempotent:
# an ambiguous transport failure retried by surreal_db._async_run UPSERTs the same records
# instead of duplicating them (same pattern as user_memories, AUD-370).
_CHUNK_UPSERT_MUTATION = (
    "FOR $c IN $payloads { "
    'LET $rec = type::record("chunks", $c.doc_uuid + ":" + <string>$c.chunk_index); '
    "UPSERT $rec MERGE $c; "
    "};"
)


def _write_worker_chunks(doc_uuid: str, payloads: list[dict] | None = None) -> bool:
    """Fence each chunk mutation against cancellation, deletion, and replacement tasks.

    Returns True when the document guard passed and the mutation ran, False when
    the write was fenced out (superseded task, cancelled, or deleted document).
    """
    from extractor import surreal_db

    params = {"doc_uuid": doc_uuid, "expected_task": surreal_db.document_task_name.get(), "payloads": payloads}
    exists = (
        "(SELECT id FROM documents WHERE doc_uuid = $doc_uuid "
        "AND cloud_task_name = $expected_task AND cancel_requested != true)"
    )
    if payloads is None:
        mutation = "DELETE FROM chunks WHERE doc_uuid = $doc_uuid;"
    else:
        mutation = _CHUNK_UPSERT_MUTATION
    sql = f"BEGIN TRANSACTION; LET $guard = array::len({exists}) > 0; IF $guard {{ {mutation} }} RETURN $guard; COMMIT TRANSACTION;"  # nosec B608
    res = surreal_db._run(sql, params)
    return _transaction_flag(res)


def _transaction_flag(res: Any) -> bool:
    """Extract a boolean LET/RETURN flag from a SurrealDB transaction result."""
    candidates = res if isinstance(res, list) else [res]
    for stmt in candidates:
        if isinstance(stmt, bool):
            return stmt
        if isinstance(stmt, dict):
            val = stmt.get("result", stmt.get("RETURN"))
            if isinstance(val, bool):
                return val
            if isinstance(val, list) and val and isinstance(val[0], bool):
                return val[0]
    return False


def _write_unfenced_chunks(doc_uuid: str, payloads: list[dict] | None = None) -> bool:
    """Non-worker chunk mutation fenced only on document existence.

    Used by regeneration/clone/admin paths that carry no task identity: writes
    are skipped when the document was deleted mid-operation so orphaned chunks
    are never left behind (AUD-354). Returns the transaction guard flag.
    """
    from extractor import surreal_db

    params = {"doc_uuid": doc_uuid, "payloads": payloads}
    exists = "(SELECT id FROM documents WHERE doc_uuid = $doc_uuid)"
    if payloads is None:
        mutation = "DELETE FROM chunks WHERE doc_uuid = $doc_uuid;"
    else:
        mutation = _CHUNK_UPSERT_MUTATION
    sql = f"BEGIN TRANSACTION; LET $guard = array::len({exists}) > 0; IF $guard {{ {mutation} }} RETURN $guard; COMMIT TRANSACTION;"  # nosec B608
    res = surreal_db._run(sql, params)
    surreal_db._check_surreal_error(res)
    guard_ok = _transaction_flag(res)
    if not guard_ok:
        logger.warning(
            "[Chunks] Chunk mutation for %s was skipped: document does not exist (deleted mid-operation).",
            doc_uuid,
        )
    return guard_ok


def _write_chunks_guarded(doc_uuid: str, payloads: list[dict] | None = None) -> bool:
    """Dispatch a chunk mutation to the worker-fenced or existence-fenced writer."""
    from extractor import surreal_db

    if surreal_db.document_task_name.get():
        return _write_worker_chunks(doc_uuid, payloads)
    return _write_unfenced_chunks(doc_uuid, payloads)


def _insert_chunk_batches(doc_uuid: str, chunk_payloads: list[dict]) -> bool:
    """Insert chunk payloads in small per-batch transactions.

    Large serialized vector payloads exceed the HTTP request size limit in a
    single call, so each batch is its own transaction. Returns True when any
    write was fenced out.
    """
    batch_size = 15
    fenced_out = False
    for i in range(0, len(chunk_payloads), batch_size):
        batch = chunk_payloads[i : i + batch_size]
        fenced_out = not _write_chunks_guarded(doc_uuid, batch) or fenced_out
    return fenced_out


def _compensating_delete_chunks(doc_uuid: str) -> None:
    """Best-effort chunk cleanup after a mid-insert failure."""
    try:
        _write_chunks_guarded(doc_uuid)
    except Exception as cleanup_err:
        logger.error(
            "[Chunks] Compensating delete failed for %s after batch insert failure: %s",
            doc_uuid,
            cleanup_err,
        )


def recreate_chunks(doc_uuid: str, chunk_payloads: list[ChunkRecord]) -> None:
    """
    Replace all chunks for a document.

    The delete commits first, then new chunks are inserted in small batches —
    each batch its own transaction — because large serialized vector payloads
    exceed the HTTP request size limit in a single call. On any batch failure
    the document's chunks are deleted again so a partial set is never left
    behind for RAG to serve as complete. The worker path fences each mutation
    on task identity and cancellation state instead.

    If a write is fenced out (task superseded, document cancelled, or deleted
    mid-write) the call still returns normally — callers cannot distinguish
    "chunks replaced" from "writes skipped" from the return value; check the
    document/chunk state afterwards when that distinction matters.
    """
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)
    payloads: list[dict[str, Any]] = [dict(c) for c in chunk_payloads]

    if is_offline():
        surreal_offline_store.offline_chunks[doc_uuid] = payloads
        # Execute mock run if patched in tests
        surreal_db._run("INSERT INTO chunks $payloads;", {"payloads": payloads})
        return

    for chunk in payloads:
        chunk["doc_uuid"] = doc_uuid

    # First, atomically delete all existing chunks for this document
    fenced_out = not _write_chunks_guarded(doc_uuid)

    if not payloads:
        return

    try:
        fenced_out = _insert_chunk_batches(doc_uuid, payloads) or fenced_out
    except Exception:
        # Batches commit independently (payload-size limit prevents a single
        # transaction), so a mid-loop failure would otherwise leave a partial
        # chunk set that RAG silently serves as complete. Compensate by
        # removing this document's chunks before propagating the failure.
        _compensating_delete_chunks(doc_uuid)
        raise

    if fenced_out:
        # Silent IF-guard skips previously made "success" indistinguishable
        # from "fenced out"; a COMPLETED doc could end up with zero chunks.
        logger.warning(
            "[Chunks] One or more chunk writes for %s were fenced out "
            "(task superseded, document cancelled, or deleted mid-write).",
            doc_uuid,
        )


def delete_chunks(doc_uuid: str) -> None:
    """Remove all vector chunks for a document."""
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)

    if is_offline():
        surreal_offline_store.offline_chunks.pop(doc_uuid, None)
        surreal_db._run("DELETE FROM chunks WHERE doc_uuid = $doc_uuid;", {"doc_uuid": doc_uuid})
        return

    # Route through the shared dispatcher so the delete gets the same fencing
    # contract as every other chunk mutation: task-identity fence on the
    # worker path, document-existence fence elsewhere.
    _write_chunks_guarded(doc_uuid)


def count_document_chunks(doc_uuid: str) -> int:
    """Returns the number of chunks stored in SurrealDB for the given doc_uuid."""
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)

    if is_offline():
        sql = "SELECT count() AS n FROM chunks WHERE doc_uuid = $doc_uuid GROUP ALL;"
        results = surreal_db._first_result(surreal_db._run(sql, {"doc_uuid": doc_uuid}))
        if results:
            return results[0].get("n", 0)
        return len(surreal_offline_store.offline_chunks.get(doc_uuid, []))

    sql = "SELECT count() AS n FROM chunks WHERE doc_uuid = $doc_uuid GROUP ALL;"
    results = surreal_db._first_result(surreal_db._run(sql, {"doc_uuid": doc_uuid}))
    if results:
        return results[0].get("n", 0)
    return 0


def _parse_chunk_counts(results, doc_uuids):
    counts = dict.fromkeys(doc_uuids, 0)
    for row in results:
        uuid = row.get("doc_uuid")
        if uuid:
            counts[uuid] = row.get("n", 0)
    return counts


def count_documents_chunks(doc_uuids: list[str]) -> dict[str, int]:
    """
    Returns a dictionary mapping doc_uuid to the number of chunks stored in SurrealDB
    for each doc_uuid in the provided list.
    """
    from extractor import surreal_db

    doc_uuids = [str(u) for u in doc_uuids]

    if is_offline():
        sql = "SELECT count() AS n, doc_uuid FROM chunks WHERE doc_uuid INSIDE $doc_uuids GROUP BY doc_uuid;"
        results = surreal_db._first_result(surreal_db._run(sql, {"doc_uuids": doc_uuids}))
        if results:
            return _parse_chunk_counts(results, doc_uuids)
        return {u: len(surreal_offline_store.offline_chunks.get(u, [])) for u in doc_uuids}

    if not doc_uuids:
        return {}
    sql = "SELECT count() AS n, doc_uuid FROM chunks WHERE doc_uuid INSIDE $doc_uuids GROUP BY doc_uuid;"
    results = surreal_db._first_result(surreal_db._run(sql, {"doc_uuids": doc_uuids}))
    if results:
        return _parse_chunk_counts(results, doc_uuids)
    return dict.fromkeys(doc_uuids, 0)


def get_document_chunks(doc_uuid: str, limit: int = 100, start: int = 0) -> list[ChunkRecord]:
    """Retrieve chunks for a document ordered by chunk_index."""
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)
    limit = min(max(1, int(limit)), 500)
    start = max(0, int(start))

    if is_offline():
        sql = "SELECT * FROM chunks WHERE doc_uuid = $doc_uuid ORDER BY chunk_index ASC LIMIT $limit START $start;"
        result = surreal_db._first_result(surreal_db._run(sql, {"doc_uuid": doc_uuid, "limit": limit, "start": start}))
        if isinstance(result, list) and result:
            return result
        chunks = surreal_offline_store.offline_chunks.get(doc_uuid, [])
        return cast(list[ChunkRecord], sorted(chunks, key=lambda x: int(x.get("chunk_index", 0))))[
            start : start + limit
        ]

    sql = "SELECT * FROM chunks WHERE doc_uuid = $doc_uuid ORDER BY chunk_index ASC LIMIT $limit START $start;"
    result = surreal_db._first_result(surreal_db._run(sql, {"doc_uuid": doc_uuid, "limit": limit, "start": start}))
    if isinstance(result, list):
        return result
    return []


def get_document_all_chunks(doc_uuid: str) -> list[ChunkRecord]:
    """Retrieve every chunk for a document in one query.

    Unlike surreal_db.get_document_chunks this applies no LIMIT, so callers needing a
    complete, generation-consistent snapshot (e.g. exports) get all rows from
    a single atomic read instead of paginated windows that can straddle a
    concurrent surreal_db.recreate_chunks delete+insert cycle.
    """
    from extractor import surreal_db

    doc_uuid = str(doc_uuid)

    if is_offline():
        sql = "SELECT * FROM chunks WHERE doc_uuid = $doc_uuid ORDER BY chunk_index ASC;"
        result = surreal_db._first_result(surreal_db._run(sql, {"doc_uuid": doc_uuid}))
        if isinstance(result, list) and result:
            return result
        chunks = surreal_offline_store.offline_chunks.get(doc_uuid, [])
        return cast(list[ChunkRecord], sorted(chunks, key=lambda x: int(x.get("chunk_index", 0))))

    sql = "SELECT * FROM chunks WHERE doc_uuid = $doc_uuid ORDER BY chunk_index ASC;"
    result = surreal_db._first_result(surreal_db._run(sql, {"doc_uuid": doc_uuid}))
    if isinstance(result, list):
        return result
    return []


def clone_chunks(source_uuid: str, target_uuid: str) -> None:
    """Copy all chunks from source_uuid to target_uuid (deduplication flow)."""
    from extractor import surreal_db

    source_uuid = str(source_uuid).strip()
    target_uuid = str(target_uuid).strip()
    if ":" in source_uuid:
        source_uuid = source_uuid.split(":", 1)[1]
    if ":" in target_uuid:
        target_uuid = target_uuid.split(":", 1)[1]

    if is_offline():
        source_chunks = surreal_offline_store.offline_chunks.get(source_uuid, [])
        surreal_offline_store.offline_chunks[target_uuid] = [{**c, "doc_uuid": target_uuid} for c in source_chunks]
        return

    # Single atomic read: paginated windows can straddle a concurrent
    # re-embed's delete+insert cycle and mix two chunk generations into the
    # dedup target (AUD-356 follow-up).
    stored_chunks = surreal_db.get_document_all_chunks(source_uuid)
    if not stored_chunks:
        return

    new_payloads: list[ChunkRecord] = []
    for c in stored_chunks:
        payload: ChunkRecord = {
            "doc_uuid": target_uuid,
            "chunk_index": c.get("chunk_index", 0),
            "content": c.get("content", ""),
            "token_count": c.get("token_count", 0),
            "language": c.get("language", ""),
            "page_number": c.get("page_number", 1),
            "chapter_title": c.get("chapter_title", ""),
            "anchor_id": c.get("anchor_id", ""),
            "embedding": c.get("embedding"),
        }
        new_payloads.append(payload)

    surreal_db.recreate_chunks(target_uuid, new_payloads)


def search_chunks_hnsw(
    query_embedding: list[float], *, limit: int = 10, allowed_doc_uuids: list[str] | None = None
) -> list[dict]:
    """
    Approximate nearest-neighbour chunk search using the HNSW index.
    Optionally restricts results to an allowlist of doc UUIDs (tenant isolation).
    Uses the KNN operator so idx_chunks_hnsw is actually consulted, and excludes
    chunks whose embedding failed to generate (stored as NONE).
    """
    from extractor import surreal_db

    params = {"query_embedding": query_embedding, "limit": limit}
    knn_k = min(max(int(limit), 1) * 3, 100)
    # knn_k is a bounded integer derived from limit; never user-controlled text.
    knn_predicate = f"embedding <|{knn_k},40|> $query_embedding"
    select_fields = (
        "id, doc_uuid, content, language, chunk_index, page_number, chapter_title, anchor_id, "
        "vector::distance::knn() AS score "
    )
    where_parts = ["embedding != NONE"]
    if allowed_doc_uuids is not None:
        params["allowed_doc_uuids"] = allowed_doc_uuids
        where_parts.append("doc_uuid INSIDE $allowed_doc_uuids")
    where_parts.append(knn_predicate)
    sql = " ".join(
        [
            f"SELECT {select_fields}",
            "FROM chunks",
            "WHERE " + " AND ".join(where_parts),
            "ORDER BY score ASC",
            "LIMIT $limit;",
        ]
    )
    return surreal_db._first_result(surreal_db._run(sql, params))


def _bm25_query_terms(query_text: str, max_terms: int = 8) -> list[str]:
    """Split a query into matchable terms for sparse retrieval (AUD-323).

    Whole-phrase CONTAINS gives near-zero recall for multi-word queries; match
    per-term instead and rank by term coverage.
    """
    import re

    terms: list[str] = []
    seen: set[str] = set()
    for tok in re.split(r"\s+", query_text.strip()):
        term = tok.strip(".,;:!?()[]{}\"'`“”‘’«»-–—")  # noqa: RUF001 -- intentionally strips smart quotes/dashes
        key = term.lower()
        if len(term) >= 2 and key not in seen:
            seen.add(key)
            terms.append(term)
        if len(terms) >= max_terms:
            break
    return terms


def _rank_bm25_rows(rows: list[dict], terms: list[str], limit: int) -> list[dict]:
    """Order candidate rows by number of distinct query terms present."""
    if not terms:
        return rows[:limit]
    lowered = [t.lower() for t in terms]

    def coverage(row: dict) -> int:
        content = str(row.get("content") or "").lower()
        return sum(1 for t in lowered if t in content)

    return sorted(rows, key=coverage, reverse=True)[:limit]


def _bm25_offline_chunks(
    query_text: str, terms: list[str], limit: int, allowed_doc_uuids: list[str] | None
) -> list[dict]:

    chunks = []
    if allowed_doc_uuids is not None:
        for uuid_str in allowed_doc_uuids:
            chunks.extend(surreal_offline_store.offline_chunks.get(uuid_str, []))
    else:
        for c_list in surreal_offline_store.offline_chunks.values():
            chunks.extend(c_list)
    lowered = [t.lower() for t in terms]
    if terms:
        candidates = [c for c in chunks if any(t in str(c.get("content") or "").lower() for t in lowered)]
    else:
        candidates = [c for c in chunks if query_text.lower() in c.get("content", "").lower()]
    return _rank_bm25_rows(candidates, terms, limit)


def _bm25_surreal_params(
    query_text: str, terms: list[str], limit: int, allowed_doc_uuids: list[str] | None
) -> tuple[str, dict]:
    params: dict[str, Any] = {"query_text": query_text, "limit": limit}
    select_cols = (
        "SELECT id, doc_uuid, content, language, chunk_index, page_number, chapter_title, anchor_id FROM chunks "
    )
    if terms:
        # Match any term, then rank by coverage — whole-phrase CONTAINS misses
        # nearly every multi-word query (AUD-323).
        clauses = " OR ".join(f"content CONTAINS $t{i}" for i in range(len(terms)))
        where = f"WHERE ({clauses})"
        params.update({f"t{i}": t for i, t in enumerate(terms)})
        # Over-fetch candidates for ranking; cap to keep the query bounded.
        params["limit"] = max(limit * 5, 50)
    else:
        where = "WHERE content CONTAINS $query_text"
    scope = ""
    if allowed_doc_uuids is not None:
        scope = " AND doc_uuid INSIDE $allowed_doc_uuids"
        params["allowed_doc_uuids"] = allowed_doc_uuids
    return f"{select_cols}{where}{scope} LIMIT $limit;", params  # nosec B608 -- clauses/cols are static; values are bound params


def search_chunks_bm25(query_text: str, *, limit: int = 10, allowed_doc_uuids: list[str] | None = None) -> list[dict]:
    """Execute keyword search over SurrealDB document chunks for sparse retrieval."""
    from extractor import surreal_db

    terms = _bm25_query_terms(query_text)

    if is_offline():
        return _bm25_offline_chunks(query_text, terms, limit, allowed_doc_uuids)

    sql, params = _bm25_surreal_params(query_text, terms, limit, allowed_doc_uuids)
    rows = surreal_db._first_result(surreal_db._run(sql, params))
    return _rank_bm25_rows(rows if isinstance(rows, list) else [], terms, limit)


# ── Chunk-embedding reuse lookups ─────────────────────────────────────────────


def _valid_embedding_dim(embedding: Any) -> bool:
    """Accept only vectors matching the production embedding dimension.

    Cached vectors bypass the generate_query_embedding dimension guard, so a
    wrong-dim row written before that guard (or by any future path) would be
    re-injected into new chunk sets forever. Reject anything that is not a
    non-empty list of the expected length.
    """
    return isinstance(embedding, list) and len(embedding) == 768


def find_chunk_embedding(text: str) -> list[float] | None:
    """Finds an existing embedding for the exact text block from any previously ingested document."""
    from extractor import surreal_db

    # embedding != NONE: a chunk row without an embedding must not shadow a
    # reusable one for identical content (AUD-372).
    sql = "SELECT embedding FROM chunks WHERE content = $text AND embedding != NONE LIMIT 1;"
    results = surreal_db._first_result(surreal_db._run(sql, {"text": text}))
    if results and isinstance(results[0], dict) and "embedding" in results[0]:
        emb = results[0]["embedding"]
        return emb if _valid_embedding_dim(emb) else None
    return None


def find_chunk_embeddings_batch(texts: list[str]) -> dict[str, list[float]]:
    """
    Finds existing embeddings for a batch of text blocks in a single SurrealDB query.
    Returns a mapping of {content: embedding}.
    """
    from extractor import surreal_db

    if not texts:
        return {}
    unique_texts = [t for t in set(texts) if t][:500]
    if not unique_texts:
        return {}
    sql = "SELECT content, embedding FROM chunks WHERE content IN $texts AND embedding != NONE;"
    results = surreal_db._first_result(surreal_db._run(sql, {"texts": unique_texts}))
    mapping: dict[str, list[float]] = {}
    if results and isinstance(results, list):
        for row in results:
            if (
                isinstance(row, dict)
                and "content" in row
                and "embedding" in row
                and _valid_embedding_dim(row["embedding"])
            ):
                mapping[row["content"]] = row["embedding"]
    return mapping
