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
KORDA SurrealDB KV Cache Adapter

Key-value cache entries with optional TTL, including the INSERT-only
``kv_cache_add`` mutual-exclusion primitive. Split out of
``surreal_cache.py``; infrastructure resolves through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

# Server-clock TTL expression shared by every kv write path: a client-clock
# timestamp compared against time::now() mis-expires rows under host skew.
_KV_EXPIRY_SQL = "time::now() + type::duration(string::concat(<string> $window_sec, 's'))"

RAG_SEARCH_CACHE_PREFIX = "rag_search_cache:"


def kv_cache_get(key: str) -> Any | None:
    """Retrieve a cached value by key. Returns None on miss or expiry."""
    from extractor import surreal_db

    sql = (
        "SELECT cache_value FROM kv_cache "
        "WHERE cache_key = $cache_key AND (expires_at IS NONE OR expires_at > time::now());"
    )
    rows = surreal_db.first_result(surreal_db.run(sql, {"cache_key": key}))
    if rows:
        val_data = rows[0].get("cache_value")
        if val_data is not None:
            try:
                if isinstance(val_data, str):
                    return json.loads(val_data)
                return val_data
            except ValueError:
                # A corrupt or legacy non-JSON entry must read as a clean
                # miss: returning the raw string leaks a wrong-typed value
                # that truthiness checks treat as a hit (e.g. exchange rates).
                logger.debug("[KV Cache] Discarding unparseable cache_value for key %s", key)
    return None


def kv_cache_set(key: str, value: Any, *, ttl_seconds: int | None = None) -> None:
    """Store a value in the KV cache with optional TTL."""

    from extractor import surreal_db

    # Expiry is computed on the server clock: a client-clock timestamp compared
    # against time::now() mis-expires rows under host clock skew.
    expiry_sql = _KV_EXPIRY_SQL if ttl_seconds is not None else "NONE"
    window_sec = max(1, int(ttl_seconds)) if ttl_seconds is not None else 1

    # expiry_sql is one of two static literals selected by the Python
    # conditional above — no untrusted data enters the composition.
    sql = (
        "BEGIN TRANSACTION;"  # noqa: S608 -- expiry_sql is a static literal selected above
        "DELETE FROM kv_cache WHERE cache_key = $cache_key;"
        "INSERT INTO kv_cache {"
        "  cache_key: $cache_key,"
        "  cache_value: $cache_value,"
        f"  expires_at: {expiry_sql} "  # nosec B608
        "};"
        "COMMIT TRANSACTION;"
    )
    try:
        # json.dumps inside the try: a non-serializable value must degrade to
        # a skipped cache write, not propagate to callers (AUD-373).
        json_value = json.dumps(value)
        res = surreal_db.run(
            sql,
            {
                "cache_key": key,
                "cache_value": json_value,
                "window_sec": window_sec,
            },
        )
        # ERR entries return without raising; surface them so the best-effort
        # handler below logs the skipped write instead of staying silent.
        surreal_db.check_surreal_error(res)
    except Exception as exc:
        # Cache writes are best-effort: a same-key race losing the UNIQUE
        # constraint must not propagate to callers (AUD-328).
        logger.debug("[KVCache] Set failed for key %r: %s", key, exc)


def kv_cache_set_if_document_exists(key: str, value: Any, doc_uuid: str, *, ttl_seconds: int | None = None) -> bool:
    """Existence-fenced KV write for document-content cache entries.

    Deletion-resurrection closure (CodeRabbit round-2 on #577): the content
    cache key derives from owner+hash, not from the document row, so the
    deletion transaction cannot cover it — a pipeline completing AFTER the
    delete commits would resurrect the erased full text for the TTL window.
    Fencing the write inside the same transaction as the existence check
    makes the interleaving impossible rather than merely narrow: SurrealDB
    serializes the two transactions, so either this write commits first (and
    the deletion's post-commit re-purge erases it) or the deletion committed
    first (and the existence check suppresses the write). Returns True when
    the write executed. Best-effort like every cache write: transport or
    serialization failures degrade to a skipped write, never a raised error.
    """
    if not doc_uuid:
        return False

    from extractor import surreal_db

    if surreal_db.is_offline():
        # Offline run() is a no-op envelope with no kv storage at all; the
        # fence still honors the existence predicate through the ORM so test
        # semantics match the production contract.
        try:
            from extractor.models import SourceDocument
            from extractor.surreal.surreal_documents import offline_document_lookup_kwargs

            return bool(SourceDocument.objects.filter(**offline_document_lookup_kwargs(doc_uuid)).exists())
        except Exception:
            return False

    expiry_sql = _KV_EXPIRY_SQL if ttl_seconds is not None else "NONE"
    window_sec = max(1, int(ttl_seconds)) if ttl_seconds is not None else 1
    # expiry_sql is one of two static literals selected by the Python
    # conditional above — no untrusted data enters the composition. The IF
    # block is the statement form proven in surreal_exam: writes execute only
    # when the document row exists at transaction commit time.
    sql = (
        "BEGIN TRANSACTION;"  # noqa: S608 -- expiry_sql is a static literal selected above
        "LET $rows = (SELECT id FROM documents WHERE doc_uuid = $doc_uuid LIMIT 1);"
        "IF array::len($rows) > 0 {"
        "  DELETE FROM kv_cache WHERE cache_key = $cache_key;"
        "  INSERT INTO kv_cache {"
        "    cache_key: $cache_key,"
        "    cache_value: $cache_value,"
        f"    expires_at: {expiry_sql} "  # nosec B608
        "  };"
        "};"
        "COMMIT TRANSACTION;"
        "RETURN array::len($rows) > 0;"
    )
    try:
        json_value = json.dumps(value)
        res = surreal_db.run(
            sql,
            {
                "cache_key": key,
                "cache_value": json_value,
                "window_sec": window_sec,
                "doc_uuid": str(doc_uuid),
            },
        )
        surreal_db.check_surreal_error(res)
        # The trailing RETURN carries the fence verdict (the LET binding
        # survives COMMIT — engine-verified): True means the document existed
        # at commit time and the write executed inside the IF block.
        for envelope in reversed(res):
            verdict = envelope.get("result") if isinstance(envelope, dict) else None
            if isinstance(verdict, bool):
                return verdict
        return False
    except Exception as exc:
        logger.debug("[KVCache] Fenced set failed for key %r: %s", key, exc)
        return False


def kv_cache_add(key: str, value: Any, *, ttl_seconds: int | None = None) -> bool:
    """INSERT-if-absent KV write: returns False when an unexpired key already exists.

    Unlike kv_cache_set this never overwrites live entries, so it can serve as a
    cross-worker, cross-instance mutual-exclusion primitive (the unique
    cache_key index makes the check-and-set atomic). Expired rows are reclaimed
    first so a crashed lock holder cannot block the key until the hourly purge.
    """

    from extractor import surreal_db

    expiry_sql = _KV_EXPIRY_SQL if ttl_seconds is not None else "NONE"
    window_sec = max(1, int(ttl_seconds)) if ttl_seconds is not None else 1
    # kv_cache_get treats expires_at <= now as expired; reclaim those rows before
    # the INSERT-only attempt or the unique index rejects the key until purge.
    sql = (
        # NONE sorts below every datetime in SurrealDB, so an unguarded
        # `expires_at <=` would also reclaim permanent (no-TTL) entries —
        # silently voiding mutual exclusion for permanent lock holders.
        "DELETE FROM kv_cache WHERE cache_key = $cache_key AND expires_at IS NOT NONE AND expires_at <= time::now();"  # noqa: S608 -- expiry_sql is a static literal selected above
        "INSERT INTO kv_cache {"
        "  cache_key: $cache_key,"
        "  cache_value: $cache_value,"
        f"  expires_at: {expiry_sql} "  # nosec B608
        "};"
    )
    res = surreal_db.run(
        sql,
        {
            "cache_key": key,
            "cache_value": json.dumps(value),
            "window_sec": window_sec,
        },
    )
    stmts = res if isinstance(res, list) else [res]
    for stmt in stmts:
        if isinstance(stmt, dict) and stmt.get("status") == "ERR":
            detail = str(stmt.get("detail") or stmt.get("information") or "")
            # Unique-index rejection means the key is already held -> contended.
            # SurrealDB phrases index violations as "Database index `<idx>`
            # already contains ..." (record-id conflicts say "already exists").
            if any(w in detail.lower() for w in ("already exists", "already contains", "duplicate", "unique")):
                # Ambiguous-commit ownership: the transport retry underneath
                # re-executes this INSERT when the first attempt may have
                # committed with its response lost. A collision whose stored
                # value equals ours is that replay — the caller already owns
                # the key and treating it as contended self-lockouts the lock
                # holder for the full TTL. Distinct values are genuine
                # contention as before. Correct because lock callers write a
                # per-request unique token as the value.
                existing = surreal_db.first_result(
                    surreal_db.run("SELECT cache_value FROM kv_cache WHERE cache_key = $cache_key;", {"cache_key": key})
                )
                return bool(existing) and str(existing[0].get("cache_value") or "") == json.dumps(value)
            raise RuntimeError(f"SurrealDB kv_cache_add failed: {detail}")
    return True


def kv_cache_delete(key: str) -> None:
    """Delete a single KV entry by exact key."""
    from extractor import surreal_db

    res = surreal_db.run("DELETE FROM kv_cache WHERE cache_key = $cache_key;", {"cache_key": key})
    surreal_db.check_surreal_error(res)


def kv_cache_delete_if_value(key: str, value: Any) -> bool:
    """Delete a KV entry only while its stored value still matches ``value``.

    Ownership-checked release for mutual-exclusion locks: an expired lock row
    can be reclaimed by a newer holder, and an unconditional delete would then
    remove the replacement's lock. Returns True when this call deleted the row.
    """
    from extractor import surreal_db

    rows = surreal_db.first_result(
        surreal_db.run(
            "DELETE FROM kv_cache WHERE cache_key = $cache_key AND cache_value = $cache_value RETURN BEFORE;",
            {"cache_key": key, "cache_value": json.dumps(value)},
        )
    )
    return bool(rows)


def kv_cache_delete_pattern(prefix: str) -> None:
    """Delete all KV entries whose key starts with the given prefix."""
    from extractor import surreal_db

    sql = "DELETE FROM kv_cache WHERE string::starts_with(cache_key, $prefix);"
    res = surreal_db.run(sql, {"prefix": prefix})
    surreal_db.check_surreal_error(res)


def purge_expired_kv_cache() -> int:
    """Delete expired kv_cache rows (e.g. 24h RAG search cache); permanent entries are kept.

    Exception for the document-content prefixes: ocr:/refine: rows written
    before the TTL era carry expires_at=NONE and would otherwise retain full
    document text forever (CodeRabbit round-1 on #577). Content entries are
    redelivery optimizations — never correctness-bearing — so reclaiming a
    no-expiry one costs at worst one re-extraction, while keeping it is a
    permanent GDPR retention leak. Rows written since the TTL era all carry
    expiry and are untouched by the legacy leg."""
    from extractor import surreal_db
    from extractor.surreal import surreal_cache

    reclaimed = surreal_cache.purge_expired_table("kv_cache")
    res = surreal_db.run(
        "DELETE FROM kv_cache WHERE expires_at IS NONE AND (string::starts_with(cache_key, 'ocr:') OR string::starts_with(cache_key, 'refine:'));"
    )
    # The envelope must be inspected here exactly like every other KV write:
    # an unchecked ERR (e.g. a non-string cache_key breaking starts_with)
    # silently retains GDPR-content rows while the sweep reports them
    # reclaimed (audit round 13 S-F6).
    surreal_db.check_surreal_error(res)
    return reclaimed
