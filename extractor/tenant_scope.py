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

"""Tenant-visibility scope helpers.

Single owner of the shared-corpus visibility rule: a non-staff user may see
documents they own plus documents with no owner (``uploaded_by`` NULL /
``uploaded_by_id`` NONE). Private document deduplication is tenant-only and
must NOT use this scope — see AGENTS.md.
"""

from __future__ import annotations

from typing import Any


def document_visibility_q(user_id: Any):
    """Django ORM ``Q`` for own + unowned document visibility (offline leg)."""
    from django.db.models import Q

    return Q(uploaded_by_id=user_id) | Q(uploaded_by__isnull=True)


def surreal_document_visibility_clause(param: str = "user_id") -> str:
    """SurrealQL boolean expression for own + unowned visibility.

    Returns a parenthesized clause; the caller binds ``$<param>`` to the
    actor id and embeds the clause in its own WHERE/AND composition.
    """
    return f"(uploaded_by_id = ${param} OR uploaded_by_id = NONE)"
