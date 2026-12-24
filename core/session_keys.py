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

"""Canonical Django session-key constants.

Import-safe without Django (mirrors core.public_routes) so middleware,
views, and contract checkers share one spelling instead of drifting
literals.
"""

from __future__ import annotations

# The Supabase Auth subject UUID — the tenant-ownership binding every
# production session must carry.
SUPABASE_USER_ID_SESSION_KEY = "supabase_user_id"

# Unix epoch of the last successful GoTrue token revalidation (Auth-1).
# The subject middleware flushes sessions whose stamp outlives
# SUPABASE_SESSION_REVALIDATION_TTL_SECONDS.
SUPABASE_VALIDATED_AT_SESSION_KEY = "supabase_validated_at"

# The GoTrue refresh token captured at login, held server-side in the
# DB-backed session — never in browser storage (Auth-1 redesign after
# CodeRabbit on #611: the deliberate SDK-session wipe left the heartbeat
# no token pipeline, so renewal must be server-driven). Rotated on every
# successful renewal; GoTrue rejection of it is the revocation signal.
SUPABASE_REFRESH_TOKEN_SESSION_KEY = "supabase_refresh_token"  # noqa: S105  # nosec B105 -- session-key label, not a credential
