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

"""Tenant-visibility scope helpers — single owner of the shared-corpus rule.

A non-staff user may see documents they own plus documents flagged
``is_public`` (the explicit shared corpus). ``uploaded_by_id = NONE`` alone
does NOT grant visibility: ownerless rows are private unless explicitly
marked public. Private document deduplication is tenant-only and must NOT
use this scope — see AGENTS.md.

Tenancy backfill: schema.surql marks pre-existing unowned rows
``is_public = true`` once (guarded by ``is_public = NONE``); migration 0027
does the same for the offline Django store, preserving the legacy audience.
New documents default ``is_public = false`` — sharing must be opted into.

Tenant-identity naming convention: the Supabase Auth subject UUID is always
the same value, but the Python parameter name follows the schema field it
binds. ``user_id``/``owner_id`` kwargs feed SurrealQL ``$user_id`` /
``$owner_id`` params and ``owner_id = $owner_id`` filters (and Django
``uploaded_by_id`` in the offline leg), so they intentionally mirror schema
column names. ``actor_id`` is reserved for the view/service boundary, where
``get_request_actor_id`` resolves the request identity before it is passed
down as ``user_id``/``owner_id``. Do not rename kwargs to ``actor_id``
without renaming the underlying schema fields.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
    from django.db.models import Q


def document_visibility_q(user_id: Any) -> Q:
    """Django ORM ``Q`` for own + public document visibility (offline leg)."""
    from django.db.models import Q

    if not user_id:
        # Round-18 UPLOAD-F1: an authenticated production session that lost
        # supabase_user_id resolves actor "" — and "" = "" matched every
        # ownerless row ever written by any broken session, a quiet
        # cross-tenant leak. The ownership leg must never bind empty: public
        # corpus is the only honest scope for an unresolved identity.
        return Q(is_public=True)
    return Q(uploaded_by_id=user_id) | Q(is_public=True)


def anonymous_document_visibility_q() -> Q:
    """Django ORM ``Q`` for the anonymous-visible corpus: public documents only."""
    from django.db.models import Q

    return Q(is_public=True)


def offline_document_visibility_q(user: AbstractBaseUser | AnonymousUser | None) -> Q | None:
    """Django ORM ``Q`` scoped to ``user``'s full visibility, or ``None``.

    Anonymous users see only the public corpus; staff/superusers are
    unrestricted (``None`` — callers skip filtering). Authenticated non-staff
    users see their own uploads plus the public corpus.
    """
    from extractor.request_utils import is_staff_or_admin

    if not user or not user.is_authenticated:
        return anonymous_document_visibility_q()
    if is_staff_or_admin(user):
        return None
    from django.db.models import Q

    return Q(uploaded_by=user) | Q(is_public=True)


def surreal_document_visibility_clause(param: str = "user_id") -> str:
    """SurrealQL boolean expression for own + public visibility.

    Returns a parenthesized clause; the caller binds ``$<param>`` to the
    actor id and embeds the clause in its own WHERE/AND composition.
    """
    # Empty-actor guard mirroring document_visibility_q (UPLOAD-F1): the
    # ownership leg binds only a non-empty actor, so a broken session's ""
    # resolves to the public corpus alone instead of every ownerless row.
    return f"((uploaded_by_id = ${param} AND ${param} != '') OR is_public = true)"


def surreal_public_clause() -> str:
    """SurrealQL predicate for the anonymous-visible corpus: public documents only."""
    return "is_public = true"
