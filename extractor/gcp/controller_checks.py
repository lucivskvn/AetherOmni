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
import os
import subprocess  # nosec B404
import sys
from pathlib import Path

from extractor import http_utils
from extractor.utils import validate_url_scheme

logger = logging.getLogger(__name__)


def render_qa_report() -> str:
    """
    Executes Ruff linting, formatting checks, and Django systems check
    within the workspace environment and returns a rendered report string.
    """
    # Repo root: extractor/gcp/controller_checks.py -> parents[2].
    base_dir = str(Path(__file__).resolve().parents[2])

    # (label, command, missing-tool name or None when the interpreter is
    # guaranteed present, success detail, failure detail)
    checks = (
        ("Ruff Linter", ["ruff", "check", "."], "Ruff", "Passed. No issues found.", "Found Issues:"),
        (
            "Ruff Formatter",
            ["ruff", "format", "--check", "."],
            "Ruff",
            "Passed. Code formatting is consistent.",
            "Code has formatting inconsistencies:",
        ),
        ("Django System Check", [sys.executable, "manage.py", "check"], None, "Passed successfully.", "Failed:"),
    )

    results = []
    for label, cmd, missing_tool, ok_detail, fail_detail in checks:
        try:
            # Legitimate QA subprocess invocation (untrusted input is not accepted)
            subprocess.check_output(cmd, cwd=base_dir, stderr=subprocess.STDOUT, timeout=30)  # nosec B603 B607
            results.append(f"✓ [{label}] {ok_detail}\n")
        except subprocess.CalledProcessError as e:
            results.append(f"✗ [{label}] {fail_detail}\n{e.output.decode('utf-8')}\n")
        except subprocess.TimeoutExpired:
            results.append(f"⚠️ [{label}] Timed out after 30s; result inconclusive.\n")
        except FileNotFoundError:
            if missing_tool is None:
                raise
            results.append(f"⚠️ [{label}] {missing_tool} not installed in host/container.\n")

    return "".join(results)


def check_service_dependencies_health() -> dict[str, bool]:
    """Fast pre-flight connectivity probe checking SurrealDB and Supabase reachability."""
    from extractor.surreal_db import check_health

    surreal_ok = check_health()

    supabase_url = os.getenv("SUPABASE_URL", "")
    supabase_key = os.getenv("SUPABASE_PUBLIC_KEY", "")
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
