"""Request actor identity and document-authorization predicates.

``get_request_actor_id`` resolves the durable Supabase subject;
``is_doc_owner_or_staff`` / ``get_authorized_wrapped_doc`` are the canonical
document-ownership checks. Extracted from ``view_common``; that module
re-exports these names so ``view_common.X`` call and patch sites keep working.
"""

from __future__ import annotations

import logging

from django.http import HttpRequest

from extractor import surreal_db
from extractor.documents.document_projection import build_users_map, wrap_surreal_doc
from extractor.request_utils import is_staff_or_admin
from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__package__)


def get_request_actor_id(request: HttpRequest) -> str:
    """Return the durable Supabase subject in production, not a local Django PK."""
    if not request.user.is_authenticated:
        return ""
    if is_offline():
        return str(request.user.id)
    supabase_id = request.session.get("supabase_user_id")
    if not supabase_id:
        # Production ownership and rate-limit identity are the Supabase subject.
        # Falling back to the Django PK writes rows under a local implementation
        # identifier that the repaired session cannot read later (AUD-377).
        logger.warning("[Auth] supabase_user_id missing from session for user pk=%s", request.user.pk)
        return ""
    return str(supabase_id)


def is_doc_owner_or_staff(doc, request: HttpRequest) -> bool:
    """Canonical document-ownership predicate shared by all view paths.

    Accepts a raw SurrealDB dict or a wrapped document. Staff/superuser
    always pass; owners match on either the durable actor id
    (``get_request_actor_id``) or the local Django pk fallback, plus the
    resolved ``uploaded_by`` User object for wrapped docs.
    """
    if is_staff_or_admin(request.user):
        return True
    if isinstance(doc, dict):
        uploaded_by_id = doc.get("uploaded_by_id")
        uploaded_by = None
    else:
        uploaded_by_id = getattr(doc, "uploaded_by_id", None)
        uploaded_by = getattr(doc, "uploaded_by", None)
    actor_id = get_request_actor_id(request)
    offline = is_offline()
    owner_ids = {actor_id} if actor_id else set()
    if offline:
        owner_ids.add(str(getattr(request.user, "id", "") or ""))
    if uploaded_by_id and str(uploaded_by_id) in owner_ids:
        return True
    # The resolved Django User object is an offline compatibility projection
    # for numeric local IDs only. In production it must not reintroduce local
    # PK authority alongside the Supabase subject.
    return offline and uploaded_by is not None and uploaded_by == request.user


def get_authorized_wrapped_doc(request: HttpRequest, doc_uuid: str, allow_unowned: bool = False):
    """
    Fetch a raw SurrealDB document by UUID, wrap it with Django user mappings,
    and verify user ownership / staff authorization.
    Returns (raw_doc, doc_wrapped, is_authorized, users_map).
    """
    raw_doc = surreal_db.get_document(doc_uuid)
    if not raw_doc:
        return None, None, False, {}

    uid = raw_doc.get("uploaded_by_id")
    users_map = build_users_map([uid], fallback_user=request.user)
    doc = wrap_surreal_doc(raw_doc, users_map)

    # "Unowned" must key off the recorded owner id, not the resolved User:
    # uploaded_by is None whenever the owner key cannot be mapped to a Django
    # user (e.g. another tenant's Supabase subject), which would otherwise
    # make allow_unowned=True grant access to every other user's document.
    is_unowned = not raw_doc.get("uploaded_by_id")
    is_authorized = is_doc_owner_or_staff(doc, request) or (allow_unowned and is_unowned)
    return raw_doc, doc, is_authorized, users_map
