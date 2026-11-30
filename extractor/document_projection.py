"""Generic SurrealDB document projection helpers.

Leaf module owning document→object projection (_build_users_map,
_build_synthetic_surreal_doc, _wrap_surreal_doc) and identity/uuid helpers so
export, task, and view layers share one boundary instead of reaching into
view_* modules. view_doc_projection re-exports these names for compatibility.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from django.core.exceptions import ValidationError

from extractor.views.view_json import parse_datetime

logger = logging.getLogger("extractor.views")


def _extract_clean_doc_uuid(doc_or_id: Any) -> str:
    """Safely extract clean UUID string from dict, model, RecordID, or prefixed string."""
    if not doc_or_id:
        return ""
    if hasattr(doc_or_id, "uuid"):
        raw = str(doc_or_id.uuid)
    elif hasattr(doc_or_id, "doc_uuid"):
        raw = str(doc_or_id.doc_uuid)
    elif hasattr(doc_or_id, "id"):
        raw = str(doc_or_id.id)
    elif isinstance(doc_or_id, dict):
        raw = str(doc_or_id.get("doc_uuid") or doc_or_id.get("uuid") or doc_or_id.get("id") or "")
    else:
        raw = str(doc_or_id).strip()
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw.strip()


def _parse_user_query_ids(needed_ids: set[str], pk_field: Any) -> list[Any]:
    """Parse candidate user string IDs into valid primary key lookup types."""
    query_ids = []
    has_to_python = hasattr(pk_field, "to_python")
    for uid_str in needed_ids:
        if not has_to_python:
            query_ids.append(uid_str)
            continue
        try:
            query_ids.append(pk_field.to_python(uid_str))
        except Exception as exc:
            logger.debug("[Users Map] Failed to coerce user ID '%s' with pk field to_python: %s", uid_str, exc)
    return query_ids


def _build_users_map(user_ids=None, fallback_user=None) -> dict[str, Any]:
    """
    Build a mapping of {str(user_id): user_obj} targeting only requested user_ids
    instead of bulk-loading all users in the database.
    """
    from django.contrib.auth import get_user_model

    user_model = get_user_model()
    users_map = {}
    if fallback_user and getattr(fallback_user, "is_authenticated", False):
        users_map[str(fallback_user.id)] = fallback_user
        actor_id = getattr(fallback_user, "actor_id", None)
        if actor_id:
            users_map[str(actor_id)] = fallback_user

    if user_ids is None:
        raise ValueError("_build_users_map requires an explicit user_ids collection")

    needed_ids = {str(uid) for uid in user_ids if uid and str(uid) not in users_map}
    if not needed_ids:
        return users_map

    try:
        query_ids = _parse_user_query_ids(needed_ids, user_model._meta.pk)
        if query_ids:
            for pk_val, user_obj in user_model.objects.in_bulk(query_ids).items():
                users_map[str(pk_val)] = user_obj
    except Exception as exc:
        logger.debug("[Users Map] Scoped user query skipped: %s", exc)

    return users_map


def _get_offline_surreal_doc(doc_uuid: str | None):
    from extractor.models import SourceDocument

    try:
        return SourceDocument.objects.get(uuid=doc_uuid)
    except SourceDocument.DoesNotExist, ValueError, TypeError, ValidationError:
        logger.warning("[SurrealDB Wrapper] SourceDocument with doc_uuid=%s not found in database.", doc_uuid)
        return None


def _build_synthetic_surreal_doc(d: dict, users_map: dict | None = None) -> SimpleNamespace:
    from extractor.models import SourceDocument

    doc_obj = SimpleNamespace()
    doc_uuid = d.get("doc_uuid") or d.get("id")
    doc_obj.id = doc_uuid
    doc_obj.uuid = doc_uuid
    doc_obj.doc_uuid = doc_uuid
    doc_obj.file = d.get("file")
    doc_obj.file_hash = d.get("file_hash")
    doc_obj.original_filename = d.get("original_filename")
    doc_obj.title = d.get("title")
    doc_obj.author = d.get("author")
    doc_obj.language = d.get("language")
    doc_obj.document_type = d.get("document_type")
    doc_obj.status = d.get("status")
    doc_obj.cost_usd = Decimal(str(d.get("cost_usd") if d.get("cost_usd") is not None else 0.0))
    doc_obj.page_count = d.get("page_count") if d.get("page_count") is not None else 0
    doc_obj.input_tokens = d.get("input_tokens") if d.get("input_tokens") is not None else 0
    doc_obj.output_tokens = d.get("output_tokens") if d.get("output_tokens") is not None else 0
    doc_obj.raw_markdown = d.get("raw_markdown")
    doc_obj.refined_markdown = d.get("refined_markdown")
    doc_obj.yaml_metadata = d.get("yaml_metadata")
    doc_obj.qa_dataset = d.get("qa_dataset")
    doc_obj.semantic_signature = d.get("semantic_signature")
    doc_obj.publisher = d.get("publisher") or ""
    doc_obj.publication_year = str(d.get("publication_year") or "")
    doc_obj.license_type = d.get("license_type") or ""
    doc_obj.doi = d.get("doi") or ""
    doc_obj.error_message = d.get("error_message")
    doc_obj.retry_count = d.get("retry_count", 0)

    # Missing/corrupt timestamps surface as the epoch sentinel rather than
    # "now" so they cannot be misattributed to the current budget month.
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    doc_obj.created_at = parse_datetime(d.get("created_at")) or epoch
    doc_obj.updated_at = parse_datetime(d.get("updated_at")) or epoch
    doc_obj.expires_at = parse_datetime(d.get("expires_at")) if d.get("expires_at") else None

    uid = d.get("uploaded_by_id")
    doc_obj.uploaded_by_id = uid
    doc_obj.uploaded_by = users_map.get(uid) if (users_map and uid in users_map) else None

    status_display_map = dict(SourceDocument.STATUS_CHOICES)
    doc_obj.get_status_display = lambda: status_display_map.get(doc_obj.status, str(doc_obj.status or "").title())
    return doc_obj


def resolve_user_by_id(uploaded_by_id: Any) -> Any | None:
    """
    Safely resolve a Django User instance from uploaded_by_id.

    Only numeric Django integer PKs resolve; Supabase Auth subject UUIDs
    intentionally return None. Callers that key persistent records by the
    request actor (e.g. user memories) rely on this — resolving UUIDs here
    would silently re-key those records.
    """
    if not uploaded_by_id:
        return None
    from django.contrib.auth import get_user_model

    user_model = get_user_model()
    # Try integer lookup if uploaded_by_id is numeric
    val_str = str(uploaded_by_id).strip()
    if val_str.isdigit():
        return user_model.objects.filter(id=int(val_str)).first()
    return None


def _doc_owner_id(doc: Any) -> str | None:
    """Return the uploaded_by_id owner key from a raw dict or wrapped document."""
    if isinstance(doc, dict):
        return doc.get("uploaded_by_id")
    return getattr(doc, "uploaded_by_id", None)


def _wrap_surreal_doc(d, users_map=None):
    if not d:
        return None
    from django.conf import settings

    if getattr(settings, "SURREALDB_OFFLINE", False):
        offline_doc = _get_offline_surreal_doc(d.get("doc_uuid") or d.get("id"))
        if offline_doc is not None:
            return offline_doc

    return _build_synthetic_surreal_doc(d, users_map)
