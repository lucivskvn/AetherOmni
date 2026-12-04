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

"""Client-IP resolution behind trusted reverse proxies.

Split out of ``file_utils.py``: walks ``X-Forwarded-For`` only when the
direct peer is a trusted internal proxy, so spoofed forwarded headers
from untrusted clients cannot forge the recorded client address.
"""

from __future__ import annotations

import ipaddress
from typing import Any

APPLICATION_JSON = "application/json"

# System-settings dict key for the admin-configured CSRF trusted-origins list.
KEY_CSRF_TRUSTED_ORIGINS = "csrf_trusted_origins"


def _is_internal_proxy_addr(addr: Any) -> bool:
    if addr.is_loopback or addr.is_link_local:
        return True
    packed = addr.packed
    if addr.version == 4:
        return (
            packed[0] == 10 or (packed[0] == 172 and 16 <= packed[1] <= 31) or (packed[0] == 192 and packed[1] == 168)
        )
    return (packed[0] & 0xFE) == 0xFC


def _is_trusted_proxy_ip(ip_str: str) -> bool:

    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return _is_internal_proxy_addr(addr)


def _parse_valid_ip(raw_token: str) -> tuple[str, bool] | None:

    candidate = raw_token.strip()
    if not candidate:
        return None
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    return str(addr), _is_internal_proxy_addr(addr)


def get_client_ip(request: Any) -> str:
    """Extract the true client IP, ignoring spoofed X-Forwarded-For from untrusted peers."""
    remote_addr = str(request.META.get("REMOTE_ADDR", "127.0.0.1")).strip() or "127.0.0.1"
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if not x_forwarded_for or not _is_trusted_proxy_ip(remote_addr):
        return remote_addr

    parsed = [res for part in str(x_forwarded_for).split(",") if (res := _parse_valid_ip(part)) is not None]
    if not parsed:
        return remote_addr

    for ip_str, is_internal in reversed(parsed):
        if not is_internal:
            return ip_str
    return parsed[-1][0]


def is_staff_or_admin(user: Any) -> bool:
    """True when the user holds staff or superuser privileges.

    ``sync_supabase_user`` sets both flags identically, so the two are
    treated as equivalent for read-scoping and non-destructive gates.
    Destructive admin operations (settings save, deployment scaling,
    purge-all, Sentry debug) keep their stricter superuser-only checks
    deliberately — do not widen those to this predicate.
    """
    return bool(user and (getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)))


def is_superuser_only(user: Any) -> bool:
    """True only for Django superusers (excludes staff).

    Destructive admin operations — settings saves, deployment scaling,
    purge-all, container logs, Sentry debug — require this stricter tier;
    ``is_staff_or_admin`` is intentionally broader for read-scoping.
    """
    return bool(user and getattr(user, "is_superuser", False))
