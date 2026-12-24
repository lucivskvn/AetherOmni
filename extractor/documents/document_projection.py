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

"""Generic SurrealDB document projection helpers.

Leaf module owning document→object projection (build_users_map,
build_synthetic_surreal_doc, wrap_surreal_doc) and identity/uuid helpers so
export, task, and view layers share one boundary instead of reaching into
view_* modules. ``view_common`` re-exports these names for the view layer.

Error contract: raises ``ValueError`` on contract violations (e.g. a
missing required collection); returns ``None`` only for absent optional
enrichment fields.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, TypeAlias, cast

from django.core.exceptions import ValidationError

from extractor import task_state
from extractor.document_record import DocumentRecord
from extractor.request_utils import is_staff_or_admin
from extractor.surreal.surreal_offline_store import is_offline
from extractor.utils import parse_datetime

if TYPE_CHECKING:
    from extractor.models import SourceDocument

logger = logging.getLogger(__name__)


def extract_clean_doc_uuid(doc_or_id: Any) -> str:
    """Safely extract clean UUID string from dict, model, RecordID, or prefixed string."""
    if not doc_or_id:
        return ""
    if isinstance(doc_or_id, dict):
        raw = str(doc_or_id.get("doc_uuid") or doc_or_id.get("uuid") or doc_or_id.get("id") or "")
    else:
        raw = ""
        for attr in ("uuid", "doc_uuid", "id"):
            value = getattr(doc_or_id, attr, None)
            if value is not None:
                raw = str(value)
                break
        if not raw:
            raw = str(doc_or_id).strip()
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw.strip()


def split_document_ids(items: Iterable[Any]) -> tuple[list[str], list[int], list[str]]:
    """Partition document-id candidates into ``(uuid_strs, int_ids, unparsed)``.

    Each candidate is normalized via :func:`extract_clean_doc_uuid` (strip +
    ``table:`` prefix removal). UUID-parseable values land in ``uuid_strs``
    normalized; integer-lookalikes land in ``int_ids``; everything else is
    returned in ``unparsed`` so callers can keep or drop it. UUIDs are tried
    before ints so 32-digit hex strings keep their uuid interpretation.
    Callers feeding ``uuid__in`` ORM filters must drop ``unparsed`` —
    invalid UUID strings raise ``ValidationError`` for the whole ``IN``
    clause.
    """
    uuid_strs: list[str] = []
    int_ids: list[int] = []
    unparsed: list[str] = []
    for item in items:
        if item is None:
            continue
        text = extract_clean_doc_uuid(item)
        if not text:
            continue
        try:
            uuid_strs.append(str(uuid.UUID(text)))
            continue
        except ValueError, TypeError, AttributeError:
            pass
        try:
            int_ids.append(int(text))
            continue
        except ValueError, TypeError:
            pass
        unparsed.append(text)
    return uuid_strs, int_ids, unparsed


def parse_user_query_ids(needed_ids: set[str], pk_field: Any) -> list[Any]:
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


@dataclass(frozen=True)
class DocumentView:
    """Read-model projection of a ``documents`` row for view/template consumers.

    Mirrors the ``SourceDocument`` attribute surface that views, exports, and
    templates consume, so the synthetic SurrealDB projection fails statically
    on a missing field instead of rendering a blank at template time. Fields
    the builder coerces carry concrete types; raw passthrough fields stay
    ``Any`` because ``DocumentRecord`` values are untyped at the storage
    boundary.
    """

    doc_uuid: Any = None
    id: Any = None
    uuid: Any = None
    uploaded_by_id: str | None = None
    is_public: bool = False
    file: str | None = None
    file_hash: str | None = None
    original_filename: str | None = None
    title: str | None = None
    author: str | None = None
    language: str | None = None
    document_type: str | None = None
    status: str | None = None
    cost_usd: Decimal = Decimal("0")
    page_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    raw_markdown: str | None = None
    refined_markdown: str | None = None
    yaml_metadata: str | None = None
    qa_dataset: list[Any] | None = None
    semantic_signature: str | None = None
    publisher: str = ""
    publication_year: str = ""
    license_type: str = ""
    doi: str = ""
    error_message: str | None = None
    retry_count: int = 0
    # Task identity fencing fields: the editor template renders cloud_task_name
    # as the save-CAS precondition base; missing it fails every production save
    # with a false concurrent-edit conflict (DOCLIFE-F1).
    cloud_task_name: str | None = None
    pending_operation: str | None = None
    cancel_requested: bool = False
    expires_at: datetime | None = None
    created_at: datetime = datetime(1970, 1, 1, tzinfo=UTC)
    updated_at: datetime = datetime(1970, 1, 1, tzinfo=UTC)
    uploaded_by: Any = None

    def get_status_display(self) -> str:
        """Status label matching ``SourceDocument.get_status_display``."""
        from extractor.models import SourceDocument

        choices = dict(SourceDocument.STATUS_CHOICES)
        return str(choices.get(self.status, str(self.status or "").title()))


# Document-shaped input accepted by projection helpers and view authz:
# raw SurrealDB record dict, Django ``SourceDocument`` mirror row,
# ``DocumentView`` read projection, plain mapping, or ``None``.
DocumentLike: TypeAlias = "DocumentRecord | SourceDocument | DocumentView | dict[str, Any] | None"  # noqa: UP040  # semgrep cannot parse the PEP 695 `type` statement  # NOSONAR python:S6794 -- the PEP 695 type statement would break the semgrep gate's parser; TypeAlias is deliberate


def build_users_map(user_ids: Iterable[Any], fallback_user: Any = None) -> dict[str, Any]:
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
        raise ValueError("build_users_map requires an explicit user_ids collection")

    needed_ids = {str(uid) for uid in user_ids if uid and str(uid) not in users_map}
    if not needed_ids:
        return users_map

    try:
        query_ids = parse_user_query_ids(needed_ids, user_model._meta.pk)
        if query_ids:
            for pk_val, user_obj in user_model.objects.in_bulk(query_ids).items():
                users_map[str(pk_val)] = user_obj
    except Exception as exc:
        logger.debug("[Users Map] Scoped user query skipped: %s", exc)

    return users_map


def get_offline_surreal_doc(doc_uuid: str | None) -> SourceDocument | None:
    """Look up the offline ORM row by uuid; ``None`` on missing or malformed ids."""
    from extractor.models import SourceDocument

    try:
        return cast(SourceDocument, SourceDocument.objects.get(uuid=doc_uuid))
    except SourceDocument.DoesNotExist, ValueError, TypeError, ValidationError:
        logger.warning("[SurrealDB Wrapper] SourceDocument with doc_uuid=%s not found in database.", doc_uuid)
        return None


def _coerce_retry_count(value: Any) -> int:
    """Legacy rows hold retry_count=NONE; int comparisons must never see None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def build_synthetic_surreal_doc(raw_doc: DocumentRecord, users_map: dict[str, Any] | None = None) -> DocumentView:
    """Project a ``DocumentRecord`` into a ``DocumentView``.

    Missing/corrupt timestamps surface as the epoch sentinel (not "now") so
    they cannot be misattributed to the current budget month; ``users_map``
    enriches ``uploaded_by`` when provided.
    """
    doc_uuid = raw_doc.get("doc_uuid") or raw_doc.get("id")
    uid = raw_doc.get("uploaded_by_id")
    page_count = raw_doc.get("page_count")
    input_tokens = raw_doc.get("input_tokens")
    output_tokens = raw_doc.get("output_tokens")

    # Missing/corrupt timestamps surface as the epoch sentinel rather than
    # "now" so they cannot be misattributed to the current budget month.
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    return DocumentView(
        id=doc_uuid,
        uuid=doc_uuid,
        doc_uuid=doc_uuid,
        file=raw_doc.get("file"),
        file_hash=raw_doc.get("file_hash"),
        original_filename=raw_doc.get("original_filename"),
        title=raw_doc.get("title"),
        author=raw_doc.get("author"),
        language=raw_doc.get("language"),
        document_type=raw_doc.get("document_type"),
        status=raw_doc.get("status"),
        cost_usd=Decimal(str(raw_doc.get("cost_usd") if raw_doc.get("cost_usd") is not None else 0.0)),
        page_count=page_count if page_count is not None else 0,
        input_tokens=input_tokens if input_tokens is not None else 0,
        output_tokens=output_tokens if output_tokens is not None else 0,
        raw_markdown=raw_doc.get("raw_markdown"),
        refined_markdown=raw_doc.get("refined_markdown"),
        yaml_metadata=raw_doc.get("yaml_metadata"),
        qa_dataset=raw_doc.get("qa_dataset"),
        semantic_signature=raw_doc.get("semantic_signature"),
        publisher=raw_doc.get("publisher") or "",
        publication_year=str(raw_doc.get("publication_year") or ""),
        license_type=raw_doc.get("license_type") or "",
        doi=raw_doc.get("doi") or "",
        error_message=raw_doc.get("error_message"),
        retry_count=_coerce_retry_count(raw_doc.get("retry_count")),
        cloud_task_name=raw_doc.get(task_state.CLOUD_TASK_NAME),
        pending_operation=raw_doc.get(task_state.PENDING_OPERATION),
        cancel_requested=bool(raw_doc.get(task_state.CANCEL_REQUESTED)),
        is_public=bool(raw_doc.get("is_public")),
        created_at=parse_datetime(raw_doc.get("created_at")) or epoch,
        updated_at=parse_datetime(raw_doc.get("updated_at")) or epoch,
        expires_at=parse_datetime(raw_doc.get("expires_at")) if raw_doc.get("expires_at") else None,
        uploaded_by_id=uid,
        uploaded_by=users_map.get(uid) if (users_map and uid in users_map) else None,
    )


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


def doc_field(doc: DocumentLike, attr: str, default: Any = None) -> Any:
    """Read a field from a raw dict or an attribute-bearing document/ORM row."""
    if isinstance(doc, dict):
        return doc.get(attr, default)
    return getattr(doc, attr, default)


def doc_owner_id(doc: DocumentLike) -> str | None:
    """Return the uploaded_by_id owner key from a raw dict or wrapped document."""
    return cast("str | None", doc_field(doc, "uploaded_by_id"))


def doc_field_str(doc: DocumentLike, attr: str, default: str = "") -> str:
    """Read a document field coerced to ``str``, falling back on ``None``/empty."""
    val = doc_field(doc, attr)
    return str(val) if val is not None and val != "" else default


def is_document_owner_or_staff(
    user: Any,
    actor_id: str | None,
    doc: DocumentLike,
    *,
    offline: bool,
) -> bool:
    """Canonical owner-or-staff rule shared by view and export paths.

    Staff/superuser always pass; owners match on the durable actor id plus
    the local Django pk fallback in offline mode, and on the resolved
    ``uploaded_by`` User object for wrapped docs (offline only).
    """
    if is_staff_or_admin(user):
        return True
    uploaded_by_id = doc_owner_id(doc)
    uploaded_by = None if isinstance(doc, dict) else getattr(doc, "uploaded_by", None)
    owner_ids = {actor_id} if actor_id else set()
    if offline:
        owner_ids.add(str(getattr(user, "id", "") or ""))
    if uploaded_by_id and str(uploaded_by_id) in owner_ids:
        return True
    # The resolved Django User object is an offline compatibility projection
    # for numeric local IDs only. In production it must not reintroduce local
    # PK authority alongside the Supabase subject.
    return offline and uploaded_by is not None and uploaded_by == user


def wrap_surreal_doc(
    raw_doc: DocumentRecord | None, users_map: dict[str, Any] | None = None
) -> SourceDocument | DocumentView | None:
    """Return the document in display shape: ORM row offline, synthetic view online.

    ``None`` for empty input; offline mode prefers the live ORM row when the
    uuid resolves, falling back to the synthetic projection otherwise.
    """
    if not raw_doc:
        return None

    if is_offline():
        offline_doc = get_offline_surreal_doc(raw_doc.get("doc_uuid") or raw_doc.get("id"))
        if offline_doc is not None:
            return offline_doc

    return build_synthetic_surreal_doc(raw_doc, users_map)


def render_sanitized_markdown(markdown_text: str) -> str:
    """Render Markdown only after render_markdown_to_html applies HTML sanitization."""
    from django.utils.safestring import mark_safe

    from extractor.documents.file_markup import render_markdown_to_html

    return cast(str, mark_safe(render_markdown_to_html(markdown_text)))  # nosec B308 B703 # nosemgrep: python.django.security.audit.avoid-mark-safe.avoid-mark-safe -- render_markdown_to_html applies the nh3 allowlist before marking sanitized HTML safe.
