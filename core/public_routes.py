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

"""Canonical public/exempt route classification.

Single source of truth for endpoints reachable without a Supabase-bound
session or while a default-password change is pending. Consumed by
``core.middleware`` (session-repair and force-password-change gates) and
``scripts/checks/check_reliability_contracts.py`` (view-authorization audit).

This module must stay import-safe without Django so the standalone
contract checker can load it directly; keep it free of project imports.
"""

from __future__ import annotations

HEALTHCHECK_PATH = "/livez"

# Canonical callable name of the Sentry debug view; shared by the public-view
# registry below, the extractor.views export map, and the view's Sentry tag.
SENTRY_DEBUG_VIEW_NAME = "sentry_debug_view"

# Path prefixes reachable on every authentication gate: static/media
# assets and OIDC-authenticated internal task/event callbacks.
PUBLIC_PATH_PREFIXES = ("/static/", "/media/", "/internal/tasks/", "/internal/events/")

# Exact paths reachable on every authentication gate.
PUBLIC_EXACT_PATHS = (HEALTHCHECK_PATH, "/release/", "/favicon.ico", "/csp-report/")

# URL route names reachable without a Supabase-bound session; the
# session-repair middleware reverses these into path allowlists.
PUBLIC_SESSION_REPAIR_URL_NAMES = (
    "login",
    "logout",
    "register",
    "forgot_password",
    "reset_password_confirm",
    "supabase_session_exchange",
)

# Authenticated URL route names exempt from the forced-password-change
# gate while a default password is pending (not public endpoints).
PASSWORD_CHANGE_EXEMPT_URL_NAMES = (
    "password_change",
    "password_change_done",
    "logout",
    "release_metadata",
)

# View callables the contract checker's authorization audit treats as
# public, covering both class-based (*View) and function-based (*_view)
# routable views.
PUBLIC_VIEW_NAMES = frozenset(
    {
        "KordaLoginView",
        "SupabaseSessionExchangeView",
        "favicon_view",
        "livez_view",
        "release_metadata_view",
        "register_view",
        "forgot_password_view",
        "reset_password_confirm_view",
        # Unauthenticated browser telemetry: violation reports carry no session
        # and must ingest regardless of session state; the view mutates nothing.
        "csp_report_view",
    }
)

# Views exempt from the auth decorator because they enforce their own
# access gate (superuser/DEBUG checks) rather than being publicly reachable.
SELF_GATED_VIEW_NAMES = frozenset(
    {
        SENTRY_DEBUG_VIEW_NAME,
        # JSON revalidation heartbeat: LoginRequiredMixin's 302-to-login is
        # wrong for a fetch API (the client would follow the redirect and
        # parse the login HTML), so the view self-gates with a JSON 401 and
        # never exposes anything to anonymous callers.
        "SupabaseSessionRefreshView",
    }
)
