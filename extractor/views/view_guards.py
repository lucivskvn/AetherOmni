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
from urllib.parse import urlparse

from django.conf import settings

from extractor.request_utils import is_staff_or_admin
from extractor.surreal.surreal_offline_store import is_offline
from extractor.views.view_logging import VIEWS_LOGGER_NAME

logger = logging.getLogger(VIEWS_LOGGER_NAME)


def is_budget_exceeded(user) -> bool:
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
        from decimal import Decimal

        from django.utils import timezone

        from extractor.models import MonthlySpendLog, SystemSettings

        settings_obj = SystemSettings.get_or_create_settings()
        # `or` would treat a configured 0 cap as unset; only None defaults.
        raw_cap = settings_obj.monthly_budget_usd
        budget_cap = Decimal(str(10.0 if raw_cap is None else raw_cap))
        # Mirror the worker gate: a configured cap of 0 halts all spend; only a
        # missing value defaults to the fallback cap.
        if budget_cap <= 0:
            return True

        now = timezone.now()
        # Single-read detail: a failed spend leg is reported via the
        # completeness flag instead of silently contributing zero, which a
        # later separate ledger probe could not detect (divergent read).
        monthly_logged, logged_complete = MonthlySpendLog.total_for_month_detail(now.year, now.month)

        # Add live spend from active SurrealDB documents if available, plus
        # spend of deleted documents (document_spend_reconciliations) so the
        # pre-check cannot under-report what the worker-side gate enforces.
        monthly_live = Decimal(0)
        try:
            from datetime import UTC, datetime

            from extractor import surreal_db

            first_of_month = datetime(now.year, now.month, 1, tzinfo=UTC)
            if is_offline():
                # Offline facade legs are ORM-backed; the worker gate's
                # offline branch reads the same Django rows.
                monthly_live = surreal_db.get_user_total_spend(None, since=first_of_month)
                deleted_total = surreal_db.deleted_document_spend_total(now.year, now.month)
                if deleted_total is None:
                    raise RuntimeError("deleted-document spend read failed")
                monthly_live += Decimal(str(deleted_total))
            else:
                # Same atomic evaluation the worker gate runs: live + deleted
                # spend and the cap in one transaction, eliminating the
                # divergent-read window separate spend reads allowed (AUD-402).
                evaluation = surreal_db.monthly_budget_evaluation(
                    first_of_month=first_of_month, year=now.year, month=now.month
                )
                monthly_live = evaluation.live_spent + evaluation.deleted_spent
                budget_cap = evaluation.cap
            # Mirror the worker gate: an incomplete spend read must fail
            # closed rather than under-report the monthly total (AUD-402).
            if not logged_complete:
                raise RuntimeError("monthly spend log read incomplete")
        except Exception as err:
            # Fail closed in production: an unreadable spend source must not
            # let uploads/quiz generation slip past the budget pre-check.
            # The worker-side gate remains the authoritative enforcement.
            if not is_offline():
                logger.warning("[Budget Check] SurrealDB live-spend read failed; denying request: %s", err)
                return True
            logger.debug("[Budget Check] SurrealDB query bypassed, relying on MonthlySpendLog: %s", err)

        return (monthly_live + monthly_logged) >= budget_cap
    except Exception as exc:
        if is_offline():
            logger.warning("[Budget Check] Offline budget evaluation failed; allowing local-only request: %s", exc)
            return False
        logger.exception("[Budget Check] Budget evaluation failed; denying production request")
        return True


def enforce_distributed_rate_limit(
    surreal_key: str,
    cache_key: str,
    max_requests: int,
    window_seconds: int = 60,
) -> bool:
    """Enforce rate limit via SurrealDB in production, or local cache in debug/offline mode."""
    if not getattr(settings, "DEBUG", False) and not is_offline():
        try:
            from extractor import surreal_db

            return bool(
                surreal_db.check_rate_limit_atomic(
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
                surreal_db.check_rate_limit_atomic(
                    surreal_key,
                    max_requests=max_requests,
                    window_seconds=window_seconds,
                )
            )
        except Exception as surreal_err:
            logger.warning("[RateLimit] SurrealDB fallback error for %s: %s", surreal_key, surreal_err)
            return False


def safe_metadata_source_link(value: object) -> str:
    """Return only absolute HTTPS metadata links safe for a document anchor.

    Cleartext http:// and private/internal hosts are rejected: the value is
    rendered as a clickable source link and may originate from LLM output.
    """
    source_link = str(value or "").strip()
    parsed_url = urlparse(source_link)
    if parsed_url.scheme != "https" or not parsed_url.netloc:
        return ""
    hostname = (parsed_url.hostname or "").lower()
    if hostname in {"localhost", "metadata.google.internal"} or hostname.endswith(".internal"):
        return ""
    # Literal-IP hosts bypass the name checks: block private/loopback/link-local
    # targets so LLM-influenced metadata cannot render internal-service links.
    # inet_aton normalization catches shorthand forms browsers still resolve —
    # "127.1", "2130706433", "0x7f.1" all mean 127.0.0.1 (AUD-429).
    import socket

    try:
        addr = ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        try:
            addr = ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(hostname)))
        except OSError, ValueError:
            return source_link
    if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
        return ""
    return source_link
