"""
KORDA SurrealDB Rate-Limit Adapter

Atomic fixed-window rate limiting and expired-window purging. Split out
of ``surreal_cache.py``; infrastructure resolves through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.
"""

from __future__ import annotations

import logging
from typing import Any

from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)


def check_rate_limit_atomic(key: str, max_requests: int, *, window_seconds: int = 3600) -> bool:
    """
    Atomic fixed-window rate limit checker in SurrealDB (window anchored at
    first request, not sliding). Every call records/consumes one request slot
    in the same transaction before returning the decision.

    Returns True when the request is allowed and False when the window's
    quota is already exhausted. Contract notes:

    - Offline mode (``is_offline()``) returns True unconditionally; no
      accounting is performed.
    - Any backend error, indeterminate transaction result, or unexpected
      response shape returns False (fail-closed): backend outages are
      indistinguishable from quota exhaustion for callers.
    """
    from extractor import surreal_db

    if is_offline():
        return True

    try:
        from datetime import timedelta

        from django.utils import timezone as tz

        window_sec = max(1, int(window_seconds))
        expires_at = tz.now() + timedelta(seconds=window_sec)
        sql = (
            "BEGIN TRANSACTION;"
            "DELETE FROM rate_limits WHERE key = $key AND expires_at <= time::now();"
            "LET $existing = (SELECT * FROM rate_limits WHERE key = $key AND expires_at > time::now() LIMIT 1);"
            "IF array::len($existing) = 0 {"
            "  INSERT INTO rate_limits { key: $key, request_count: 1, window_start: time::now(), expires_at: $expires_at };"
            "  RETURN true;"
            "} ELSE IF $existing[0].request_count >= $max_requests {"
            "  RETURN false;"
            "} ELSE {"
            "  UPDATE rate_limits SET request_count += 1 WHERE key = $key;"
            "  RETURN true;"
            "};"
            "COMMIT TRANSACTION;"
        )
        params = {"key": key, "max_requests": max_requests, "expires_at": expires_at}
        # The key column is UNIQUE-indexed: under concurrent first-requests the
        # loser's INSERT aborts the transaction. Retry once so the second
        # attempt observes the committed row and returns a correct decision
        # instead of a spurious deny (AUD-374).
        decision = None
        last_exc: Exception | None = None
        for _attempt in range(2):
            try:
                res = surreal_db.run(sql, params)
                decision = _parse_rate_limit_transaction_result(res, max_requests)
                break
            except Exception as exc:
                last_exc = exc
                logger.debug("[RateLimit] Transaction attempt %d failed: %s", _attempt + 1, exc)
        if last_exc is not None and decision is None:
            raise last_exc
        if decision is not None:
            return decision
        logger.warning("[RateLimit] Unexpected SurrealDB transaction result; denying request.")
        return False
    except Exception as exc:
        logger.warning("[RateLimit] Error checking rate limit in SurrealDB; denying request: %s", exc)
        return False


def _extract_stmt_decision(val: Any, max_requests: int) -> bool | None:
    if isinstance(val, bool):
        return val
    if isinstance(val, list) and val:
        first = val[0]
        if isinstance(first, bool):
            return first
        if isinstance(first, dict) and "request_count" in first:
            # Row-count heuristic sees the pre-increment LET $existing select
            # (it precedes the UPDATE in statement order), so allow requires
            # request_count < max_requests — matching the SQL guard
            # 'request_count >= max_requests -> deny' at the exact boundary.
            return bool(first.get("request_count", 0) < max_requests)
    return None


def _is_bool_decision(val: Any) -> bool:
    """True when the statement result carries an authoritative boolean."""
    if isinstance(val, bool):
        return True
    return isinstance(val, list) and bool(val) and isinstance(val[0], bool)


def _parse_rate_limit_transaction_result(res: Any, max_requests: int) -> bool | None:
    """Extract boolean decision from SurrealDB rate limit transaction statement results.

    Authoritative boolean RETURN values are preferred over row-count
    heuristics regardless of statement order: the LET $existing select can
    surface a pre-increment request_count before the IF...RETURN bool, and
    trusting it first would allow one extra request at the quota boundary.
    """
    from extractor import surreal_db

    if isinstance(res, bool):
        return res
    candidates = res if isinstance(res, list) else [res]
    heuristic: bool | None = None
    for stmt in candidates:
        if isinstance(stmt, bool):
            return stmt
        if isinstance(stmt, dict):
            surreal_db.check_surreal_error(stmt)
            result = stmt.get("result")
            if _is_bool_decision(result):
                return _extract_stmt_decision(result, max_requests)
            if heuristic is None:
                heuristic = _extract_stmt_decision(result, max_requests)
    return heuristic


def purge_expired_rate_limits() -> int:
    """Delete expired rate_limits windows for keys that are never reused."""
    from extractor.surreal import surreal_cache

    return surreal_cache._purge_expired_table("rate_limits")
