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
import secrets
import socket
import threading
from typing import Any
from urllib.parse import urlparse

from django.conf import settings

from extractor.request_utils import is_staff_or_admin
from extractor.surreal.surreal_offline_store import is_offline
from extractor.views.view_logging import VIEWS_LOGGER_NAME

logger = logging.getLogger(VIEWS_LOGGER_NAME)


class BudgetGateVerdict:
    """Atomic budget-gate outcome: the denial AND its cause decided in one read.

    Round-18 BILLING-F3: the bare-bool gate made callers render "monthly
    budget reached" copy for fail-closed store outages — a transient outage
    presented as a billing event. Splitting the verdict into two sequential
    gate calls would race (a flaky read can fail the first and succeed the
    second), so the cause must be decided inside the same evaluation.
    """

    def __init__(self, exceeded: bool, unreadable: bool):
        self.exceeded = exceeded
        self.unreadable = unreadable

    def __bool__(self) -> bool:
        return self.exceeded


def budget_gate_verdict(user: Any) -> BudgetGateVerdict:
    """Evaluate the budget gate once, returning the verdict with its cause."""
    if is_staff_or_admin(user):
        return BudgetGateVerdict(exceeded=False, unreadable=False)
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
            return BudgetGateVerdict(exceeded=True, unreadable=True)

        # The snapshot owns the cap<=0 halt and total>=cap verdict shared with
        # the worker gate (AUD-402).
        return BudgetGateVerdict(exceeded=snapshot.budget_exceeded, unreadable=False)
    except Exception as exc:
        if is_offline():
            logger.warning("[Budget Check] Offline budget evaluation failed; allowing local-only request: %s", exc)
            return BudgetGateVerdict(exceeded=False, unreadable=False)
        logger.exception("[Budget Check] Budget evaluation failed; denying production request")
        return BudgetGateVerdict(exceeded=True, unreadable=True)


def is_budget_exceeded(user: Any) -> bool:
    """
    Pre-flight budget gate mirroring the worker-side check in llm_gateway:
    live document spend + monthly spend ledger + deleted-document
    reconciliations vs the configured cap (cap <= 0 halts all spend).
    Staff / superusers are never budget-gated. Fails closed in production.
    Returns True when the budget is exhausted.
    """
    return budget_gate_verdict(user).exceeded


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


# The offline release must be compound-atomic: cache.add for the replacement
# owner and the stale owner's compare-delete can otherwise interleave (the
# export lock carries the same mutex for the same reason).
_OFFLINE_SINGLE_FLIGHT_MUTEX = threading.Lock()


def acquire_single_flight_slot(*, key: str, ttl_seconds: int) -> str | None:
    """Acquire a single-flight in-flight-work guard; return its ownership token.

    Returns None when the slot is already held or the backend is indeterminate
    (fail-closed like every other enforcement read: an indeterminate backend
    must never open a paid-work duplication channel). The token IS the
    ownership proof for release: the TTL is the crash backstop, so an expired
    slot can be reclaimed by a replacement owner while the original work is
    still finishing — and an unconditional release would then delete the
    replacement's live slot, converting a one-window overlap into perpetual
    concurrency (round-10 audit: the rate-limit-window primitive used before
    this redesign had exactly that stale-release race). The export inflight
    lock is the same shape by the same reasoning. The TTL must exceed
    worst-case guarded work or the backstop itself misfires mid-flight.
    """
    token = secrets.token_urlsafe(24)
    if not getattr(settings, "DEBUG", False) and not is_offline():
        try:
            from extractor import surreal_db

            if surreal_db.kv_cache_add(key, token, ttl_seconds=ttl_seconds):
                return token
            return None
        except Exception as surreal_err:
            logger.warning("[SingleFlight] SurrealDB acquire error for %s: %s", key, surreal_err)
            return None

    from django.core.cache import cache

    try:
        with _OFFLINE_SINGLE_FLIGHT_MUTEX:
            if cache.add(key, token, ttl_seconds):
                return token
        return None
    except Exception as exc:
        logger.warning("[SingleFlight] Cache acquire error for %s: %s", key, exc)
        return None


def release_single_flight_slot(*, key: str, token: str | None) -> None:
    """Release a single-flight guard, but only if the caller still owns it.

    Compare-and-delete on the ownership token: a stale holder whose slot
    expired mid-work and was reclaimed must not delete the replacement
    owner's live slot. Best-effort in both backends — the TTL backstop bounds
    the worst case, and a failed release costs at most one window of
    blocking. Releasing on failure outcomes is exactly what distinguishes
    this from a fixed-window dedupe: a transiently failed operation must
    stay retryable immediately.
    """
    if not token:
        return
    if not getattr(settings, "DEBUG", False) and not is_offline():
        try:
            from extractor import surreal_db

            surreal_db.kv_cache_delete_if_value(key, token)
        except Exception as exc:
            logger.warning("[SingleFlight] Release error for %s (TTL backstop governs): %s", key, exc)
        return

    from django.core.cache import cache

    try:
        with _OFFLINE_SINGLE_FLIGHT_MUTEX:
            if cache.get(key) == token:
                cache.delete(key)
    except Exception as exc:
        logger.debug("[SingleFlight] Cache release error for %s (expiry backstop governs): %s", key, exc)
