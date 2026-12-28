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

Walks ``X-Forwarded-For`` only when the
direct peer is a trusted internal proxy, so spoofed forwarded headers
from untrusted clients cannot forge the recorded client address.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any, Final

from django.conf import settings
from django.http import HttpRequest

APPLICATION_JSON = "application/json"

# System-settings dict key for the admin-configured CSRF trusted-origins list.
# The Final annotation is load-bearing: mypy only accepts the constant as a
# TypedDict key when its literal type is sealed.
KEY_CSRF_TRUSTED_ORIGINS: Final = "csrf_trusted_origins"
logger = logging.getLogger(__name__)
_PROXY_TOKEN_SPLIT = re.compile(r"[,|\s]+")


def _configured_proxy_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    raw = getattr(settings, "TRUSTED_PROXY_CIDRS", ("127.0.0.0/8", "::1/128"))
    if raw is None:
        return ()
    try:
        tokens = _PROXY_TOKEN_SPLIT.split(raw) if isinstance(raw, str) else list(raw)
    except TypeError:
        return ()
    networks = []
    for token in tokens:
        token = str(token).strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            logger.warning("[ClientIP] Ignoring invalid trusted proxy CIDR entry.")
    return tuple(networks)


def _parse_ip_address(raw_token: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    candidate = raw_token.strip()
    if not candidate:
        return None
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def parse_forwarded_for(x_forwarded_for: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Parse an ``X-Forwarded-For`` header into valid IP addresses in wire order.

    Shared tokenizer for forwarded-header consumers: invalid tokens are
    dropped rather than rejected so one malformed hop cannot hide the rest
    of the chain.
    """
    return [addr for part in str(x_forwarded_for).split(",") if (addr := _parse_ip_address(part)) is not None]


def is_ip_in_networks(ip_str: str, networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]) -> bool:
    """True when ``ip_str`` parses and falls inside any of ``networks``."""
    addr = _parse_ip_address(ip_str)
    return addr is not None and any(addr in network for network in networks)


def get_client_ip(request: HttpRequest) -> str:
    """Extract the true client IP, ignoring spoofed X-Forwarded-For from untrusted peers."""
    # Missing REMOTE_ADDR collapses into one shared bucket deliberately: the
    # peer is unknowable only under server misconfiguration or test harnesses,
    # and fail-closed strictness is the correct posture there. Widening the
    # bucket (e.g. per-request unique keys) would silently disable throttling.
    remote_addr = str(request.META.get("REMOTE_ADDR", "127.0.0.1")).strip() or "127.0.0.1"
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    trusted_networks = _configured_proxy_networks()
    if not x_forwarded_for or not is_ip_in_networks(remote_addr, trusted_networks):
        return remote_addr

    parsed = [str(addr) for addr in parse_forwarded_for(str(x_forwarded_for))]
    if not parsed:
        return remote_addr

    # Walk inward past configured proxy hops only. Private/network-local XFF
    # entries are not inherently trusted: outside Cloud Run they may be direct
    # clients capable of spoofing the chain.
    for ip_str in reversed(parsed):
        if not is_ip_in_networks(ip_str, trusted_networks):
            return ip_str
    return parsed[-1]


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
