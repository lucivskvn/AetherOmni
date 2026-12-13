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

"""Request actor identity and document-authorization predicates.

``get_request_actor_id`` resolves the durable Supabase subject;
``is_doc_owner_or_staff`` / ``get_authorized_wrapped_doc`` are the canonical
document-ownership checks. Extracted from ``view_common``; that module
re-exports these names so ``view_common.X`` call and patch sites keep working.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, NamedTuple

from django.http import HttpRequest

from extractor import surreal_db
from extractor.documents.document_projection import build_users_map, doc_owner_id, wrap_surreal_doc
from extractor.request_utils import is_staff_or_admin
from extractor.surreal.surreal_offline_store import is_offline
from extractor.views.view_logging import VIEWS_LOGGER_NAME

if TYPE_CHECKING:
    from extractor.documents.document_projection import DocumentView
    from extractor.documents.document_record import DocumentRecord
    from extractor.models import SourceDocument

logger = logging.getLogger(VIEWS_LOGGER_NAME)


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


def is_doc_owner_or_staff(
    request: HttpRequest,
    doc: DocumentRecord | SourceDocument | DocumentView | dict[str, Any] | None,
) -> bool:
    """Canonical document-ownership predicate shared by all view paths.

    Accepts a raw SurrealDB dict or a wrapped document. Staff/superuser
    always pass; owners match on either the durable actor id
    (``get_request_actor_id``) or the local Django pk fallback, plus the
    resolved ``uploaded_by`` User object for wrapped docs.
    """
    if is_staff_or_admin(request.user):
        return True
    uploaded_by_id = doc_owner_id(doc)
    uploaded_by = None if isinstance(doc, dict) else getattr(doc, "uploaded_by", None)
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


class AuthorizedDocument(NamedTuple):
    """Result of ``get_authorized_wrapped_doc``.

    ``raw_doc`` is the SurrealDB record dict (field reads via ``.get``);
    ``doc`` is the wrapped view object (attribute access for templates and
    helpers). ``users_map`` resolves owner ids to Django users for re-wrapping
    post-write documents.
    """

    raw_doc: DocumentRecord | None
    doc: SourceDocument | DocumentView | None
    is_authorized: bool
    users_map: dict[str, Any]


def get_authorized_wrapped_doc(request: HttpRequest, doc_uuid: str, allow_public: bool = False) -> AuthorizedDocument:
    """
    Fetch a raw SurrealDB document by UUID, wrap it with Django user mappings,
    and verify user ownership / staff authorization. ``allow_public`` grants
    access to documents in the explicit shared corpus (``is_public = true``);
    ownerless alone never widens access.
    """
    raw_doc = surreal_db.get_document(doc_uuid)
    if not raw_doc:
        return AuthorizedDocument(None, None, False, {})

    uid = raw_doc.get("uploaded_by_id")
    users_map = build_users_map([uid], fallback_user=request.user)
    doc = wrap_surreal_doc(raw_doc, users_map)

    # "Public" must key off the recorded is_public flag, not the resolved
    # User: uploaded_by is None whenever the owner key cannot be mapped to a
    # Django user (e.g. another tenant's Supabase subject), which would
    # otherwise make allow_public=True grant access to every other user's
    # document.
    is_public = bool(raw_doc.get("is_public"))
    is_authorized = is_doc_owner_or_staff(request, doc) or (allow_public and is_public)
    return AuthorizedDocument(raw_doc, doc, is_authorized, users_map)
