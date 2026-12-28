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

"""System settings persistence for the SurrealDB backend.

Split out of ``surreal_documents.py``; infrastructure resolves through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, cast

from extractor.document_record import SystemSettingsRecord
from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)


class SurrealSettings:
    """Read-only proxy over the SurrealDB ``system_settings`` record.

    Returned by ``SystemSettings.get_or_create_settings`` in production so
    callers see the same attribute surface as the Django model without a
    local row. Writes are rejected: settings persist via SaveSettingsView.
    """

    def __init__(self, raw_data: SystemSettingsRecord) -> None:
        from decimal import Decimal

        self.id = 1
        self.pk = 1
        self.monthly_budget_usd: Decimal = Decimal(str(raw_data.get("monthly_budget_usd", 10.0)))
        self.selected_model: str = raw_data.get("selected_model", "auto")
        self.currency: str = raw_data.get("currency", "auto")
        self.csrf_trusted_origins: str = raw_data.get("csrf_trusted_origins", "")

    def save(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("SurrealSettings is a read-only proxy; persist settings via SaveSettingsView.")

    def delete(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("SurrealSettings is a read-only proxy; deletion is unsupported for remote settings.")

    def __str__(self) -> str:
        return f"SystemSettings(Budget=${self.monthly_budget_usd}, Model={self.selected_model})"


# ── System Settings helpers ─────────────────────────────────────────────────


_SYSTEM_SETTINGS_CACHE_KEY = "surreal:system_settings"
_SYSTEM_SETTINGS_CACHE_TTL = 30


def get_or_create_system_settings_record() -> SystemSettingsRecord:
    """Get the global system settings record. Creates default if missing."""

    from extractor import surreal_db

    if is_offline():
        from extractor.models import SystemSettings

        s = SystemSettings.get_or_create_settings()
        return surreal_db.settings_to_dict(s)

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
    rows = surreal_db.first_result(surreal_db.run(sql))
    if rows:
        result = rows[0]
    else:
        # Create default settings if empty. Provider credentials are deployment-managed.
        default_data = {"monthly_budget_usd": 10.0, "selected_model": "auto", "currency": "auto"}
        rows = surreal_db.first_result(
            surreal_db.run("UPSERT system_settings:1 CONTENT $data;", {"data": default_data})
        )
        result = rows[0] if rows else default_data
    # Cache a copy so caller-side mutation cannot poison the shared entry.
    cache.set(_SYSTEM_SETTINGS_CACHE_KEY, dict(result), _SYSTEM_SETTINGS_CACHE_TTL)
    return cast(SystemSettingsRecord, result)


# Provider credentials are intentionally excluded from ALLOWED_SETTINGS_KEYS.
# They must only be resolved from GCP Secret Manager or environment variables.
ALLOWED_SETTINGS_KEYS = frozenset(
    {
        "monthly_budget_usd",
        "selected_model",
        "currency",
        "csrf_trusted_origins",
    }
)


def save_system_settings(data: Mapping[str, Any]) -> SystemSettingsRecord:
    """Upsert system settings record in SurrealDB.

    Returns the persisted settings row on both backends. If the SurrealDB
    ``UPSERT ... MERGE`` response carries no row (backend dropped the
    statement output), the record is re-read so callers never receive an
    empty dict masquerading as a ``SystemSettingsRecord``.
    """

    from extractor import surreal_db

    if is_offline():
        from extractor.models import SystemSettings

        s = SystemSettings.get_or_create_settings()
        # Round-20 DIVERGE-F4: mirror the production leg's None-filter and
        # float coercion — an explicit null is a silent no-op online but an
        # IntegrityError against the NOT NULL columns offline, and the type
        # drift diverges in the direction tests never catch.
        for k, v in data.items():
            if v is None or not hasattr(s, k) or k not in ALLOWED_SETTINGS_KEYS:
                continue
            if k == "monthly_budget_usd":
                v = float(v)
            setattr(s, k, v)
        s.save()
        return surreal_db.settings_to_dict(s)

    payload = {k: v for k, v in data.items() if v is not None and k in ALLOWED_SETTINGS_KEYS}
    if "monthly_budget_usd" in payload:
        payload["monthly_budget_usd"] = float(payload["monthly_budget_usd"])
    sql = "UPSERT system_settings:1 MERGE $data;"
    rows = surreal_db.first_result(surreal_db.run(sql, {"data": payload}))
    from django.core.cache import cache

    cache.delete(_SYSTEM_SETTINGS_CACHE_KEY)
    if rows:
        return cast(SystemSettingsRecord, rows[0])
    logger.warning("[Settings] UPSERT returned no row; re-reading system_settings:1.")
    return get_or_create_system_settings_record()
