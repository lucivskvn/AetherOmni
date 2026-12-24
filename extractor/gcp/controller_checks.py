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

"""Deployment-controller console checks: local QA subprocesses and app-dependency probes.

These helpers serve the deployment-controller view only; they perform no GCP
control-plane calls, so they live outside ``deployment.py``'s Cloud Run remit.
"""

from __future__ import annotations

import logging

from django.conf import settings

from extractor import http_utils
from extractor.surreal_db import check_health
from extractor.utils import validate_url_scheme

logger = logging.getLogger(__name__)


def check_service_dependencies_health() -> dict[str, bool]:
    """Fast pre-flight connectivity probe checking SurrealDB and Supabase reachability."""
    surreal_ok = check_health()

    # Read through the settings layer: core/settings.py owns the tolerant
    # parse plus production HTTPS enforcement, and raw env reads would bypass
    # both while freezing override_settings in tests (round-12 E4).
    supabase_url = getattr(settings, "SUPABASE_URL", "")
    supabase_key = getattr(settings, "SUPABASE_PUBLIC_KEY", "")
    supabase_ok = bool(supabase_url and supabase_key)
    if not supabase_ok:
        logger.warning("[Deployment] Supabase health probe skipped: SUPABASE_URL/SUPABASE_PUBLIC_KEY not configured.")

    if supabase_ok:
        try:
            health_url = f"{supabase_url.rstrip('/')}/auth/v1/health"
            validate_url_scheme(health_url)
            resp = http_utils.request("GET", health_url, headers={"apikey": supabase_key}, timeout=3)
            supabase_ok = resp.status_code in (200, 204)
        except Exception as exc:
            logger.warning("[Deployment] Supabase health probe failed: %s", exc)
            supabase_ok = False

    return {
        "surrealdb": surreal_ok,
        "supabase": supabase_ok,
    }
