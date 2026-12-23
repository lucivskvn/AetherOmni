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

"""Request guards and URL-safety helpers shared by view modules.

Budget pre-flight gate, distributed rate limiting, and metadata source-link
sanitization. Extracted from ``view_common``; that module re-exports these
names so ``view_common.X`` call and patch sites keep working.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
from typing import Any
from urllib.parse import urlparse

from django.conf import settings

from extractor.request_utils import is_staff_or_admin
from extractor.surreal.surreal_offline_store import is_offline
from extractor.views.view_logging import VIEWS_LOGGER_NAME

logger = logging.getLogger(VIEWS_LOGGER_NAME)


def is_budget_exceeded(user: Any) -> bool:
    """
    Pre-flight budget gate mirroring the worker-side check in llm_gateway:
    live document spend + monthly spend ledger + deleted-document
    reconciliations vs the configured cap (cap <= 0 halts all spend).
    Staff / superusers are never budget-gated. Fails closed in production.
    Returns True when the budget is exhausted.
    """
    if is_staff_or_admin(user):
        return False
    try:
        from django.utils import timezone

        from extractor import surreal_db

        # Same shared snapshot the worker gate and dashboard consume: live +
        # ledger + deleted-reconciliation legs and the cap resolve in one
        # assembly, so the three surfaces cannot diverge (AUD-394/AUD-402).
        snapshot = surreal_db.monthly_spend_snapshot(now=timezone.now(), offline=is_offline())

        # Mirror the worker gate: an incomplete spend read must fail closed in
        # production rather than under-report the monthly total (AUD-402).
        # Offline dev mode proceeds on partial legs, relying on the ledger.
        if not is_offline() and not snapshot.complete:
            return True

        # The snapshot owns the cap<=0 halt and total>=cap verdict shared with
        # the worker gate (AUD-402).
        return snapshot.budget_exceeded
    except Exception as exc:
        if is_offline():
            logger.warning("[Budget Check] Offline budget evaluation failed; allowing local-only request: %s", exc)
            return False
        logger.exception("[Budget Check] Budget evaluation failed; denying production request")
        return True


def consume_distributed_rate_limit_slot(
    *,
    surreal_key: str,
    cache_key: str,
    max_requests: int,
    window_seconds: int = 60,
) -> bool:
    """Check the rate limit via SurrealDB in production, or local cache in debug/offline mode."""
    if not getattr(settings, "DEBUG", False) and not is_offline():
        try:
            from extractor import surreal_db

            return bool(
                surreal_db.consume_rate_limit_slot_atomic(
                    surreal_key,
                    max_requests=max_requests,
                    window_seconds=window_seconds,
                )
            )
        except Exception as surreal_err:
            logger.warning("[RateLimit] SurrealDB distributed rate limit error for %s: %s", surreal_key, surreal_err)
            return False

    from django.core.cache import cache

    try:
        if cache.add(cache_key, 1, window_seconds):
            rl_count = 1
        else:
            try:
                rl_count = cache.incr(cache_key)
            except ValueError:
                cache.set(cache_key, 1, window_seconds)
                rl_count = 1
        return rl_count <= max_requests
    except Exception as exc:
        logger.debug("[RateLimit] Cache backend error, falling back to SurrealDB: %s", exc)
        try:
            from extractor import surreal_db

            return bool(
                surreal_db.consume_rate_limit_slot_atomic(
                    surreal_key,
                    max_requests=max_requests,
                    window_seconds=window_seconds,
                )
            )
        except Exception as surreal_err:
            logger.warning("[RateLimit] SurrealDB fallback error for %s: %s", surreal_key, surreal_err)
            return False


def _coerce_ip_literal(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _literal_ip_address(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Resolve a hostname to a literal IP, or None when it is not IP-shaped.

    inet_aton normalization catches shorthand forms browsers still resolve —
    "127.1", "2130706433", "0x7f.1" all mean 127.0.0.1 (AUD-429).
    """
    direct = _coerce_ip_literal(hostname.strip("[]"))
    if direct is not None:
        return direct
    try:
        normalized = socket.inet_ntoa(socket.inet_aton(hostname))
    except OSError, ValueError:
        return None
    return _coerce_ip_literal(normalized)


def safe_metadata_source_link(value: object) -> str:
    """Return only absolute HTTPS metadata links safe for a document anchor.

    Cleartext http:// and private/internal hosts are rejected: the value is
    rendered as a clickable source link and may originate from LLM output.
    Literal-IP hosts bypass the name checks, so private/loopback/link-local
    targets are blocked here; non-IP hostnames already passed the name checks.
    """
    source_link = str(value or "").strip()
    parsed_url = urlparse(source_link)
    if parsed_url.scheme != "https" or not parsed_url.netloc:
        return ""
    hostname = (parsed_url.hostname or "").lower()
    if hostname in {"localhost", "metadata.google.internal"} or hostname.endswith(".internal"):
        return ""
    addr = _literal_ip_address(hostname)
    if addr is not None and (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved):
        return ""
    return source_link


def acquire_single_flight_slot(*, surreal_key: str, cache_key: str, window_seconds: int) -> bool:
    """Acquire a single-flight in-flight-work guard, or False when already held.

    Rate limiting meters pressure over a window; this guards WORK — at most
    one holder at a time per key, with the window as the crash backstop and
    explicit release (``release_single_flight_slot``) as the normal path.
    Production acquires through the atomic distributed primitive so
    concurrent web instances cannot both win; offline/debug uses the cache
    backend's atomic add. Fail-closed on backend errors like every other
    enforcement read: an indeterminate backend must never open a paid-work
    duplication channel.
    """
    if not getattr(settings, "DEBUG", False) and not is_offline():
        try:
            from extractor import surreal_db

            return bool(
                surreal_db.consume_rate_limit_slot_atomic(surreal_key, max_requests=1, window_seconds=window_seconds)
            )
        except Exception as surreal_err:
            logger.warning("[SingleFlight] SurrealDB acquire error for %s: %s", surreal_key, surreal_err)
            return False

    from django.core.cache import cache

    try:
        return bool(cache.add(cache_key, 1, window_seconds))
    except Exception as exc:
        logger.warning("[SingleFlight] Cache acquire error for %s: %s", cache_key, exc)
        return False


def release_single_flight_slot(*, surreal_key: str, cache_key: str) -> None:
    """Release a single-flight guard after the guarded work finishes.

    Best-effort in both backends: the acquire window expiry is the crash
    backstop, so a failed release costs at most one window of blocking —
    never a correctness leak. Releasing on failure outcomes is exactly what
    distinguishes this from a fixed-window dedupe: a transiently failed
    generation must stay retryable immediately.
    """
    if not getattr(settings, "DEBUG", False) and not is_offline():
        from extractor.surreal import surreal_rate_limit

        surreal_rate_limit.release_rate_limit_window(surreal_key)
        return

    from django.core.cache import cache

    try:
        cache.delete(cache_key)
    except Exception as exc:
        logger.debug("[SingleFlight] Cache release error for %s (expiry backstop governs): %s", cache_key, exc)
