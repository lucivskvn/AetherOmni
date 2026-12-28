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

"""
KORDA SurrealDB Rate-Limit Adapter

Atomic fixed-window rate limiting and expired-window purging. Split out
of ``surreal_cache.py``; infrastructure resolves through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)


def _execute_rate_limit_txn(sql: str, params: dict[str, Any], heuristic_max: int | None) -> bool | None:
    """Run a rate-limit transaction with one UNIQUE-key retry (AUD-374).

    The key column is UNIQUE-indexed: under concurrent first-requests the
    loser's INSERT aborts the transaction, so a single retry lets the second
    attempt observe the committed row and decide correctly instead of a
    spurious deny. Returns the parsed allow/deny decision, or ``None`` when
    the statement result shape is indeterminate. Re-raises the last backend
    error when attempts failed without producing a decision; callers own the
    fail-closed warning-and-deny tail.
    """
    from extractor import surreal_db

    decision = None
    last_exc: Exception | None = None
    for _attempt in range(2):
        try:
            res = surreal_db.run(sql, params)
            decision = _parse_rate_limit_transaction_result(res, heuristic_max)
            break
        except surreal_db.SurrealStatementError:
            # Round-20 MIDW-F5: deterministic statement errors cannot succeed
            # on identical re-issue — the transport itself refuses to retry
            # them for exactly that reason. Retrying here doubled RPC latency
            # and quota per denied request for zero possible benefit; the
            # retry exists for transport failures and the first-write unique
            # collision the docstring scopes it to.
            raise
        except Exception as exc:
            last_exc = exc
            logger.debug("[RateLimit] Transaction attempt %d failed: %s", _attempt + 1, exc)
    if last_exc is not None and decision is None:
        raise last_exc
    return decision


def consume_rate_limit_slot_atomic(key: str, max_requests: int, *, window_seconds: int) -> bool:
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
    if is_offline():
        return True

    try:
        window_sec = max(1, int(window_seconds))
        # Expiry must be computed on the server clock: a client-clock timestamp
        # compared against time::now() fails open under host clock skew (the row
        # is born expired, every request mints a fresh window, and the limiter
        # silently allows unlimited traffic).
        sql = (
            "BEGIN TRANSACTION;"
            "DELETE FROM rate_limits WHERE key = $key AND expires_at IS NOT NONE AND expires_at <= time::now();"
            "LET $existing = (SELECT * FROM rate_limits WHERE key = $key AND expires_at > time::now() LIMIT 1);"
            # Re-execution dedupe: when the transport retry re-runs this
            # transaction after an ambiguous commit (server committed, response
            # lost), the stored request id matches ours — the increment already
            # happened and must not double-apply. Denials write nothing, so a
            # rid match is only reachable from a committed allow: RETURN true
            # is always the correct replay decision. Legacy rows lack the field
            # entirely and NONE = $rid is false, falling through correctly.
            "IF array::len($existing) = 0 {"
            "  INSERT INTO rate_limits { key: $key, request_count: 1, window_start: time::now(),"
            "    expires_at: time::now() + type::duration(string::concat(<string> $window_sec, 's')),"
            "    last_request_id: $rid };"
            "  RETURN true;"
            "} ELSE IF $existing[0].last_request_id = $rid {"
            "  RETURN true;"
            "} ELSE IF $existing[0].request_count >= $max_requests {"
            "  RETURN false;"
            "} ELSE {"
            "  UPDATE rate_limits SET request_count += 1, last_request_id = $rid WHERE key = $key;"
            "  RETURN true;"
            "};"
            "COMMIT TRANSACTION;"
        )
        # One request id per logical request, constant across the transport
        # retry loop (params are reused) — the dedupe branches key on it.
        params = {"key": key, "max_requests": max_requests, "window_sec": window_sec, "rid": uuid.uuid4().hex}
        decision = _execute_rate_limit_txn(sql, params, max_requests)
        if decision is not None:
            return decision
        logger.warning("[RateLimit] Unexpected SurrealDB transaction result; denying request.")
        return False
    except Exception as exc:
        logger.warning("[RateLimit] Error checking rate limit in SurrealDB; denying request: %s", exc)
        return False


def release_rate_limit_window(key: str) -> None:
    """Best-effort delete of a fixed-window row — the single-flight release half.

    ``consume_rate_limit_slot_atomic`` windows are fixed and self-expiring,
    which is correct for quota pressure but wrong for in-flight work
    duplication guards: there the window must end when the WORK ends, not
    when the clock does. Explicit release after the guarded operation lets
    the next legitimate attempt proceed immediately (success or failure),
    while the window expiry remains the crash backstop. Best-effort because
    the backstop already bounds the worst case — a release failure must
    never break the guarded operation's own outcome. Idempotent by nature.
    """
    if is_offline():
        return
    try:
        from extractor import surreal_db

        surreal_db.run("DELETE FROM rate_limits WHERE key = $key;", {"key": key})
    except Exception as exc:
        logger.warning("[RateLimit] Window release failed for %s (expiry backstop governs): %s", key, exc)


def consume_rate_limit_slot_pair_atomic(
    *,
    key1: str,
    max_requests1: int,
    key2: str,
    max_requests2: int,
    window_seconds: int,
) -> bool:
    """
    Atomic two-key fixed-window rate limit check in SurrealDB.

    Reserves one slot on BOTH keys inside a single transaction, or none at
    all: callers that gate on two independent keys (e.g. export's per-actor
    and per-IP limits) must not leave a partial reservation burning the
    first key's quota when the second key is already exhausted. Identical
    keys delegate to ``consume_rate_limit_slot_atomic`` with the stricter cap.

    Returns True only when both windows have quota remaining; backend
    errors or indeterminate results return False (fail-closed), matching
    ``consume_rate_limit_slot_atomic``.
    """
    if is_offline():
        return True
    if key1 == key2:
        return consume_rate_limit_slot_atomic(key1, min(max_requests1, max_requests2), window_seconds=window_seconds)

    try:
        window_sec = max(1, int(window_seconds))
        sql = (
            "BEGIN TRANSACTION;"
            "DELETE FROM rate_limits WHERE key = $key1 AND expires_at IS NOT NONE AND expires_at <= time::now();"
            "DELETE FROM rate_limits WHERE key = $key2 AND expires_at IS NOT NONE AND expires_at <= time::now();"
            "LET $c1 = (SELECT VALUE request_count FROM rate_limits WHERE key = $key1 AND expires_at > time::now() LIMIT 1)[0];"
            "LET $c2 = (SELECT VALUE request_count FROM rate_limits WHERE key = $key2 AND expires_at > time::now() LIMIT 1)[0];"
            "LET $r1 = (SELECT VALUE last_request_id FROM rate_limits WHERE key = $key1 AND expires_at > time::now() LIMIT 1)[0];"
            "LET $r2 = (SELECT VALUE last_request_id FROM rate_limits WHERE key = $key2 AND expires_at > time::now() LIMIT 1)[0];"
            "LET $ok1 = $c1 == NONE OR $c1 < $max1;"
            "LET $ok2 = $c2 == NONE OR $c2 < $max2;"
            # Ambiguous-commit replay: the transaction is atomic, so one key
            # carrying our request id implies both do — the reservations
            # already happened and must not double-apply (see single-key).
            "IF $r1 = $rid OR $r2 = $rid {"
            "  RETURN true;"
            "} ELSE IF $ok1 AND $ok2 {"
            "  IF $c1 == NONE {"
            "    INSERT INTO rate_limits { key: $key1, request_count: 1, window_start: time::now(),"
            "      expires_at: time::now() + type::duration(string::concat(<string> $window_sec, 's')),"
            "      last_request_id: $rid };"
            "  } ELSE {"
            "    UPDATE rate_limits SET request_count += 1, last_request_id = $rid WHERE key = $key1;"
            "  };"
            "  IF $c2 == NONE {"
            "    INSERT INTO rate_limits { key: $key2, request_count: 1, window_start: time::now(),"
            "      expires_at: time::now() + type::duration(string::concat(<string> $window_sec, 's')),"
            "      last_request_id: $rid };"
            "  } ELSE {"
            "    UPDATE rate_limits SET request_count += 1, last_request_id = $rid WHERE key = $key2;"
            "  };"
            "  RETURN true;"
            "} ELSE {"
            "  RETURN false;"
            "};"
            "COMMIT TRANSACTION;"
        )
        max1 = max(1, int(max_requests1))
        max2 = max(1, int(max_requests2))
        params = {
            "key1": key1,
            "key2": key2,
            "max1": max1,
            "max2": max2,
            "window_sec": window_sec,
            "rid": uuid.uuid4().hex,
        }
        decision = _execute_rate_limit_txn(sql, params, None)
        if decision is not None:
            return decision
        logger.warning("[RateLimit] Unexpected SurrealDB pair transaction result; denying request.")
        return False
    except Exception as exc:
        logger.warning("[RateLimit] Error checking pair rate limit in SurrealDB; denying request: %s", exc)
        return False


def _extract_stmt_decision(val: Any, max_requests: int | None) -> bool | None:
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
            return bool(max_requests is not None and first.get("request_count", 0) < max_requests)
    return None


def _is_bool_decision(val: Any) -> bool:
    """True when the statement result carries an authoritative boolean."""
    if isinstance(val, bool):
        return True
    return isinstance(val, list) and bool(val) and isinstance(val[0], bool)


def _parse_rate_limit_transaction_result(res: Any, max_requests: int | None) -> bool | None:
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
            if heuristic is None and max_requests is not None:
                heuristic = _extract_stmt_decision(result, max_requests)
    return heuristic


def purge_expired_rate_limits() -> int:
    """Delete expired rate_limits windows for keys that are never reused."""
    from extractor.surreal import surreal_cache

    return surreal_cache.purge_expired_table("rate_limits")
