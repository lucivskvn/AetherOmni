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
"""Single owner of embedding-model identity for vector rows.

Every embedding-bearing table stamps the producing model generation so
retrieval can filter model-strict (cross-space cosine similarity is
mathematically meaningless) and rotations can detect stale vectors. The
field name, settings key, and current-value resolution live here exactly
once — the literal-dedup gate forbids repeating them per module.
"""

from __future__ import annotations

EMBEDDING_MODEL_FIELD = "embedding_model"
EMBEDDING_MODEL_SETTING_KEY = "GEMINI_EMBEDDING_MODEL"


def current_embedding_model() -> str:
    """The embedding model selector's current value, read at call time.

    Read-time resolution (not import-time) keeps tests and settings
    overrides honest, and mirrors how every other settings-injected value
    is consumed in the surreal layer.
    """
    from django.conf import settings as django_settings

    return getattr(django_settings, EMBEDDING_MODEL_SETTING_KEY, "") or ""
