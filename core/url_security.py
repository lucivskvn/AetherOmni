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

"""Import-safe host/origin wildcard classification helpers.

Pure string logic with no Django or settings dependency so middleware,
views, and tests can classify wildcard trust without executing settings
validation.
"""

from __future__ import annotations

import urllib.parse

# Registerable shared-service suffixes: a wildcard over these extends trust
# to every tenant of the platform — any Cloudflare Zero Trust team can claim
# <team>.cloudflareaccess.com and every GCP customer shares *.run.app — so
# they must never appear in host or CSRF origin allowlists. Exact
# deployment-owned hosts (e.g. team.cloudflareaccess.com) remain allowed.
SHARED_WILDCARD_SUFFIXES = ("cloudflareaccess.com", "run.app")


def _normalized_wildcard_host(value: str) -> tuple[bool, str]:
    """Return (is_wildcard, bare_host) for host-or-origin strings."""
    normalized = value.strip().lower().rstrip(".")
    if "://" in normalized:
        normalized = urllib.parse.urlparse(normalized).hostname or ""
    is_wildcard = normalized.startswith(("*.", "."))
    return is_wildcard, normalized.removeprefix("*.").removeprefix(".")


def _is_wildcard_over_suffix(value: str, suffixes: tuple[str, ...]) -> bool:
    is_wildcard, bare = _normalized_wildcard_host(value)
    return is_wildcard and any(bare == suffix or bare.endswith("." + suffix) for suffix in suffixes)


def is_cloudflare_access_wildcard(value: str) -> bool:
    """True for the registerable Cloudflare Access wildcard, not exact team hosts."""
    return _is_wildcard_over_suffix(value, ("cloudflareaccess.com",))


def is_shared_service_wildcard(value: str) -> bool:
    """True for wildcards over registerable shared-service suffixes.

    Covers every suffix in ``SHARED_WILDCARD_SUFFIXES`` at any subdomain
    depth; non-wildcard hosts and exact deployment-owned origins are unaffected.
    """
    return _is_wildcard_over_suffix(value, SHARED_WILDCARD_SUFFIXES)
