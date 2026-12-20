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


def adoption_safe_selector() -> str | None:
    """The current model when it is safe to drive cross-model adoption, else None.

    Adoption clears every vector whose stamp differs from the selector so the
    sweep can re-embed in the current space. An empty/blank selector — the
    realistic wiring misconfiguration (an env var left empty, a secret bound
    to nothing) — inverts that into a fleet-wide clear: ``!=`` against '' is
    true for every stamped value and for NONE-stamped legacy rows alike, while
    the provider can never generate embeddings for an empty model name, so the
    sweep cannot restore what it cleared. Worse, the clear defeats the cheap
    recovery path — reverting the misconfiguration no longer revives the
    original vectors because retrieval excludes NONE rows; recovery then
    depends on the bounded re-embed sweep instead of a config rollback. None
    means the caller must skip adoption entirely; the raw (unstripped) value
    is returned when valid because stamps, retrieval filters, and adoption
    selectors must agree byte-for-byte.
    """
    model = current_embedding_model()
    return model if model.strip() else None
