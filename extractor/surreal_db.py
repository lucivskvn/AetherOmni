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
KORDA SurrealDB adapter.

Async SurrealDB client (AsyncSurreal) behind async-to-sync boundaries for
thread-safe, high-throughput access.

- Document metadata storage & transactional CRUD
- Vector embeddings & chunk storage with HNSW 768 cosine similarity index
- Distributed atomic sliding-window rate limiting (`rate_limits`)
- Semantic user memories (`user_memories`)
- Offline fallback for unit tests and local development
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import logging
import os
import random
import sys
import threading
import time
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypedDict, cast

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from surrealdb import AsyncSurreal
from surrealdb.connections.async_embedded import AsyncEmbeddedSurrealConnection
from surrealdb.connections.async_http import AsyncHttpSurrealConnection
from surrealdb.connections.async_ws import AsyncWsSurrealConnection

# AsyncSurreal() is a factory returning one of these connection types; annotate
# parameters with the union, not the factory function.
_SurrealConnection = AsyncEmbeddedSurrealConnection | AsyncWsSurrealConnection | AsyncHttpSurrealConnection

from extractor.document_record import DocumentRecord, SystemSettingsRecord
from extractor.request_utils import KEY_CSRF_TRUSTED_ORIGINS
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import (
    CANCEL_REQUESTED,
    CLOUD_TASK_NAME,
    REFINEMENT_COMPLETE,
    document_task_name as document_task_name,
)

if TYPE_CHECKING:
    from extractor.models import SourceDocument, SystemSettings

logger = logging.getLogger(__name__)

# ── SurrealDB adapter facade ───────────────────────────────────────────────────
# surreal_db.py is the stable import surface for SurrealDB access: satellite
# stores live in extractor.surreal.* and are re-exported here so consumers and
# mock.patch("extractor.surreal_db.X") targets stay stable. Offline-mode
# backing stores live in extractor.surreal.surreal_offline_store.
#
# Import-order contract: satellites reach this facade exclusively through
# function-local ``from extractor import surreal_db`` imports. A top-level
# facade import inside extractor/surreal/ is an order-dependent circular
# ImportError — enforced by scripts/checks/check_reliability_contracts.py.
#
# The bottom-of-module re-export block below is the facade's public API:
# every name added there is a public-surface decision (stable for consumers
# and mock.patch targets) — review additions deliberately rather than
# growing the surface silently.


def coerce_datetime_field(value: Any) -> Any:
    """Coerce an ISO-8601 string or naive datetime to an aware datetime.

    Unlike the ``parse_datetime`` None-sentinel parsers, this returns
    ``value`` unchanged when it is already a datetime, fails to parse, or
    is any other type — the return type is therefore ``Any``. Named
    ``coerce_*`` to keep the passthrough contract distinct from parsers
    that signal failure with ``None``.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        # fromisoformat handles both '2026-08-16T07:33:18Z' and offsets on Python ≥ 3.11
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            logger.warning("[SurrealDB] Could not parse datetime string %r; leaving as-is", value)
    return value


def model_to_dict(doc: SourceDocument | None) -> DocumentRecord:
    """Project an offline ORM ``SourceDocument`` row into a ``DocumentRecord``.

    Returns ``{}`` for ``None``; datetime fields pass through as objects
    because SurrealDB 2.x requires them for datetime-typed schema fields.
    """
    if not doc:
        return {}
    return cast(
        DocumentRecord,
        {
            "id": doc.id,
            "doc_uuid": str(doc.uuid),
            "file": doc.file.name if doc.file else "",
            "original_filename": doc.original_filename,
            "file_hash": doc.file_hash,
            "status": doc.status,
            "error_message": doc.error_message,
            CLOUD_TASK_NAME: doc.cloud_task_name,
            CANCEL_REQUESTED: doc.cancel_requested,
            "uploaded_by_id": str(doc.uploaded_by.id) if doc.uploaded_by else None,
            "is_public": doc.is_public,
            "language": doc.language,
            "author": doc.author,
            "title": doc.title,
            "document_type": doc.document_type,
            "page_count": doc.page_count,
            "raw_markdown": doc.raw_markdown,
            "refined_markdown": doc.refined_markdown,
            "yaml_metadata": doc.yaml_metadata,
            "qa_dataset": doc.qa_dataset,
            REFINEMENT_COMPLETE: doc.refinement_complete,
            "cost_usd": float(doc.cost_usd),
            "semantic_signature": doc.semantic_signature,
            "retry_count": doc.retry_count,
            "pending_operation": doc.pending_operation,
            # Round-16 HARNES-H3: these six ride every online row but were
            # absent offline — citation metadata consumers degraded to
            # "Unknown" regardless of stored values, and any direct-key read
            # crashed offline-only.
            "publisher": doc.publisher,
            "publication_year": doc.publication_year,
            "license_type": doc.license_type,
            "doi": doc.doi,
            "input_tokens": doc.input_tokens,
            "output_tokens": doc.output_tokens,
            # Pass datetime objects directly — SurrealDB 2.x requires Python datetime for
            # datetime-typed schema fields; ISO-8601 strings fail coercion on INSERT.
            "created_at": doc.created_at if doc.created_at else None,
            "updated_at": doc.updated_at if doc.updated_at else None,
            "expires_at": doc.expires_at if doc.expires_at else None,
        },
    )


def settings_to_dict(settings_obj: SystemSettings | SurrealSettings | None) -> SystemSettingsRecord:
    """Project a settings row into ``SystemSettingsRecord``; ``{}`` when absent."""
    if not settings_obj:
        return {}
    return {
        "monthly_budget_usd": float(settings_obj.monthly_budget_usd),
        "selected_model": settings_obj.selected_model,
        "currency": settings_obj.currency,
        # Round-16 HARNES-H6: production SELECT * carries the origins and the
        # record type declares them — the offline projection dropped the key.
        KEY_CSRF_TRUSTED_ORIGINS: getattr(settings_obj, KEY_CSRF_TRUSTED_ORIGINS, "") or "",
    }


_detected_url: str | None = None
# Input snapshots the memoized values were resolved from; a changed
# SURREAL_URL/settings.DEBUG/SURREAL_NS value recomputes instead of serving a
# stale detection (e.g. Django override_settings in tests). When SURREAL_URL is
# empty the result also depends on the local-probe outcome, which is sticky
# until _reset_detected_config() — a probe that failed once is not retried
# while the memoized fallback URL stands.
_detected_url_key: tuple[str, bool] | None = None
_detected_ns: str | None = None
# Namespace detection is once-per-process in the _async_run path: the gate only
# calls _detect_active_namespace while _detected_ns is unset, so this key check
# serves direct callers and tests rather than invalidating live detection.
_detected_ns_key: tuple[str, str, str] | None = None


def _reset_detected_config() -> None:
    """Clear memoized SurrealDB URL/namespace detection.

    Test hook: detection caches its result for unchanged config inputs, so
    suites that change SURREAL_URL/SURREAL_NS between cases may reset it
    explicitly instead of relying on input-keyed invalidation alone.
    """
    global _detected_url, _detected_url_key, _detected_ns, _detected_ns_key
    _detected_url = None
    _detected_url_key = None
    _detected_ns = None
    _detected_ns_key = None


def _probe_local_surreal_urls(local_urls: list[str]) -> str | None:
    import httpx

    for l_url in local_urls:
        try:
            with httpx.Client(timeout=0.5) as client:
                r = client.get(l_url.rstrip("/") + "/health")
                if r.status_code == 200:
                    return l_url
        except Exception as probe_err:
            logger.debug("[SurrealDB] Local probe %s failed: %s", l_url, probe_err)
    return None


def _get_surreal_url() -> str:
    global _detected_url, _detected_url_key
    raw_url = getattr(settings, "SURREAL_URL", None) or os.getenv("SURREAL_URL") or ""
    url_key = (raw_url, bool(getattr(settings, "DEBUG", True)))
    if _detected_url is not None and _detected_url_key == url_key:
        return _detected_url

    url = raw_url
    if not url:
        local_urls = [
            "http://localhost:8001",  # NOSONAR python:S5332 -- Local development SurrealDB endpoint
            "http://surrealdb:8000",  # NOSONAR python:S5332 -- Docker network SurrealDB endpoint
        ]
        detected = _probe_local_surreal_urls(local_urls)

        if detected:
            url = detected
        else:
            logger.warning(
                "[SurrealDB] SURREAL_URL is not set and no local SurrealDB instance was found. "
                "Set the SURREAL_URL environment variable. Defaulting to ws://localhost:8001/rpc "
                "which will fail if SurrealDB is not running locally."
            )
            url = "ws://localhost:8001/rpc"  # NOSONAR python:S5332 -- Local WebSocket dev fallback

    local_ws_scheme = "ws://"  # NOSONAR python:S5332 -- cleartext scheme literal for transport validation only; no socket is opened here. nosemgrep: javascript.lang.security.detect-insecure-websocket.detect-insecure-websocket -- same justification: scheme comparison literal, no connection is made.
    ws_schemes = (local_ws_scheme, "wss://")

    if url.startswith("https://"):
        url = "wss://" + url.removeprefix("https://")
    elif url.startswith("http://"):
        url = local_ws_scheme + url.removeprefix("http://")
    if not url.startswith(ws_schemes):
        raise ValueError("SURREAL_URL must use a ws or wss scheme.")
    if not getattr(settings, "DEBUG", True) and url.startswith(local_ws_scheme):
        raise ValueError("Production SURREAL_URL must use encrypted wss transport.")
    if not url.endswith("/rpc"):
        url = url.rstrip("/") + "/rpc"

    _detected_url_key = url_key
    _detected_url = url
    logger.info("[SurrealDB] Using WebSocket RPC URL: %s", _detected_url)
    return _detected_url


class SurrealAuthCredentials(TypedDict):
    """SurrealDB basic-auth credential pair; values may be unset pre-validation."""

    username: str | None
    password: str | None


def _get_surreal_auth() -> SurrealAuthCredentials:
    user = getattr(settings, "SURREAL_USER", None) or os.getenv("SURREAL_USER")
    password = getattr(settings, "SURREAL_PASS", None) or os.getenv("SURREAL_PASS")

    is_testing = "test" in sys.argv or getattr(settings, "TESTING", False)

    # In production, require secure credentials (unless running in explicit offline mode)
    if not settings.DEBUG and (not user or not password) and not is_offline() and not is_testing:
        logger.warning(
            "[SurrealDB WARNING] Running in production mode with missing SurrealDB credentials. "
            "Set SURREAL_USER and SURREAL_PASS environment variables to secure credentials."
        )

    # Also reject empty credentials in DEBUG mode unless explicitly offline or testing
    if (not user or not password) and not is_offline() and not is_testing:
        raise ImproperlyConfigured(
            "[SurrealDB] SURREAL_USER and SURREAL_PASS cannot be empty. "
            "Set SURREALDB_OFFLINE=True in settings/env if running without a live SurrealDB instance."
        )

    return {
        "username": user,
        "password": password,
    }  # NOSONAR python:S2068 -- Dynamic auth credentials dictionary parameter mapping


def _detect_active_namespace(url: str, db_name: str) -> str:
    global _detected_ns, _detected_ns_key
    env_ns = os.getenv("SURREAL_NS") or getattr(settings, "SURREAL_NS", None)
    ns_key = (url, env_ns or "", db_name)
    if _detected_ns is not None and _detected_ns_key == ns_key:
        return _detected_ns

    # BUG-09: an explicit SURREAL_NS is honored unconditionally; earlier a
    # hardcoded blacklist silently ignored values like "aetheromni"/"korda"
    # and fell back to auto-detection.
    if env_ns:
        _detected_ns = env_ns
        _detected_ns_key = ns_key
        logger.info("[SurrealDB] Using explicitly configured namespace: '%s'", _detected_ns)
        return _detected_ns

    # settings.SURREAL_NS defaults to "korda" even when the env var is unset,
    # so this point is unreachable in every deployment shape — and that is the
    # contract: the namespace is always explicit. The former auto-detection
    # machinery (probe-every-namespace, fall back to "korda" on failure) was
    # dead code whose only reachable-by-misconfiguration outcome was silently
    # binding whichever namespace happened to hold rows first; explicit-config
    # discipline removes that misconfiguration class entirely (audit6 L-2).
    raise ImproperlyConfigured(
        "[SurrealDB] SURREAL_NS is unset in both environment and settings. "
        "Namespace auto-detection was removed: configure the namespace explicitly."
    )


def _get_surreal_ns_db() -> tuple[str, str]:
    global _detected_ns
    ns = _detected_ns or getattr(settings, "SURREAL_NS", os.getenv("SURREAL_NS", "korda"))
    db = getattr(settings, "SURREAL_DB", os.getenv("SURREAL_DB", "extractor"))
    return str(ns or "korda"), str(db or "extractor")


# ── Dedicated RPC event loop & shared connection ──────────────────────────────
# A single long-lived WebSocket connection is owned by a dedicated daemon
# thread running its own event loop. Every synchronous caller submits coroutines
# via run_coroutine_threadsafe, so queries multiplex over ONE TLS session
# instead of paying a full TCP+TLS+WebSocket handshake per query. This removes
# the handshake storm that triggered intermittent TLS alerts against managed
# SurrealDB endpoints and cuts per-query latency dramatically.

_RPC_LOOP: asyncio.AbstractEventLoop | None = None
_RPC_LOOP_THREAD: threading.Thread | None = None
_RPC_LOOP_GUARD = threading.Lock()
_RPC_DB: _SurrealConnection | None = None
_RPC_DB_NS: str | None = None
_RPC_DB_NAME: str | None = None
_RPC_DB_LOCK: asyncio.Lock | None = None
_RPC_DB_LOCK_GUARD = threading.Lock()
_RPC_ADMISSION: threading.BoundedSemaphore | None = None


def _surreal_executor_workers() -> int:
    """Return a bounded RPC executor size suitable for the current deployment."""
    return max(1, getattr(settings, "SURREAL_EXECUTOR_WORKERS", 16))


def _ensure_rpc_loop() -> asyncio.AbstractEventLoop:
    """Lazily start the dedicated SurrealDB RPC event loop thread."""
    global _RPC_LOOP, _RPC_LOOP_THREAD
    loop = _RPC_LOOP
    if loop is not None and loop.is_running():
        return loop
    with _RPC_LOOP_GUARD:
        if _RPC_LOOP is not None and _RPC_LOOP.is_running():
            return _RPC_LOOP
        new_loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _loop_main() -> None:
            asyncio.set_event_loop(new_loop)
            ready.set()
            new_loop.run_forever()

        thread = threading.Thread(target=_loop_main, name="surreal-rpc-loop", daemon=True)
        thread.start()
        if not ready.wait(timeout=10):
            raise RuntimeError("SurrealDB RPC event loop failed to start.")
        _RPC_LOOP = new_loop
        _RPC_LOOP_THREAD = thread
        return new_loop


def _get_rpc_admission() -> threading.BoundedSemaphore:
    """Bound the number of in-flight RPC coroutines to preserve backpressure."""
    global _RPC_ADMISSION
    if _RPC_ADMISSION is None:
        with _RPC_LOOP_GUARD:
            if _RPC_ADMISSION is None:
                _RPC_ADMISSION = threading.BoundedSemaphore(_surreal_executor_workers() * 2)
    return cast(threading.BoundedSemaphore, _RPC_ADMISSION)


def _rpc_db_lock() -> asyncio.Lock:
    """Return the loop-bound lock guarding shared connection setup."""
    global _RPC_DB_LOCK
    if _RPC_DB_LOCK is None:
        with _RPC_DB_LOCK_GUARD:
            if _RPC_DB_LOCK is None:
                _RPC_DB_LOCK = asyncio.Lock()
    return cast(asyncio.Lock, _RPC_DB_LOCK)


def _submit_to_rpc_loop(coro: Coroutine[Any, Any, Any], timeout: float | None = None) -> Any:
    """Schedule a coroutine on the dedicated RPC loop and wait for its result."""
    if threading.current_thread() is _RPC_LOOP_THREAD:
        coro.close()
        raise RuntimeError("SurrealDB RPC cannot be dispatched from the RPC loop thread.")
    loop = _ensure_rpc_loop()
    admission = _get_rpc_admission()
    if not admission.acquire(blocking=False):
        coro.close()
        raise RuntimeError("SurrealDB RPC executor is saturated; retry later.")
    try:
        future = asyncio.run_coroutine_threadsafe(coro, loop)
    except Exception:
        # run_coroutine_threadsafe raises when the loop is stopped or
        # mid-shutdown — without the release the acquired permit leaks
        # permanently, draining the bounded semaphore toward a state where
        # every future call reports saturation (audit round 13 S-F4).
        admission.release()
        coro.close()
        raise
    future.add_done_callback(lambda _f: admission.release())
    if timeout is None:
        timeout = max(1, getattr(settings, "SURREAL_RPC_TIMEOUT_SECONDS", 60))
    try:
        return future.result(timeout=max(1, timeout))
    except concurrent.futures.TimeoutError as exc:
        future.cancel()
        raise RuntimeError("SurrealDB RPC timed out; retry later.") from exc


def _connection_is_open(db: _SurrealConnection) -> bool:
    """Best-effort liveness probe for the shared WebSocket connection."""
    socket = getattr(db, "socket", None)
    if socket is None:
        return False
    try:
        # Public top-level export (websockets.__all__); the liveness probe
        # compares socket.state against State.OPEN and treats non-State
        # values from test doubles as live.
        from websockets import State
    except Exception:
        return True
    state = getattr(socket, "state", None)
    # Non-State values come from test doubles; treat them as live and let the
    # query path trigger a reconnect if the connection is actually dead.
    if not isinstance(state, State):
        return True
    return state is State.OPEN


async def _drop_shared_db() -> None:
    """Close and discard the shared connection; safe to call on the RPC loop."""
    global _RPC_DB, _RPC_DB_NS, _RPC_DB_NAME
    db, _RPC_DB, _RPC_DB_NS, _RPC_DB_NAME = _RPC_DB, None, None, None
    if db is not None:
        try:
            await db.close()
        except Exception as close_err:
            logger.debug("[SurrealDB] Shared connection close failed: %s", close_err)


async def _ensure_shared_db(url: str, auth: SurrealAuthCredentials) -> _SurrealConnection:
    """Return a connected, authenticated shared connection (loop-confined)."""
    global _RPC_DB, _RPC_DB_NS, _RPC_DB_NAME
    async with _rpc_db_lock():
        if _RPC_DB is not None and _connection_is_open(_RPC_DB):
            return _RPC_DB
        await _drop_shared_db()
        db = AsyncSurreal(url)
        try:
            await db.connect(url)
            await db.signin(cast(dict[str, Any], auth))
        except Exception, asyncio.CancelledError:
            # asyncio.CancelledError is a BaseException, not an Exception: a
            # timeout-cancelled RPC future.cancel() landing mid-connect/signin
            # would otherwise skip this cleanup entirely and leak the
            # half-open socket — in exactly the degraded-network conditions
            # where file descriptors are scarcest (audit5 lens-M, L-4).
            try:
                await db.close()
            except Exception as close_err:
                logger.debug("[SurrealDB] Failed connection cleanup after signin/connect error: %s", close_err)
            raise
        _RPC_DB = db
        _RPC_DB_NS = None
        _RPC_DB_NAME = None
        logger.info("[SurrealDB] Shared WebSocket connection established.")
        return db


async def _use_ns_db_if_needed(db: _SurrealConnection, ns: str, db_name: str) -> None:
    """Issue USE only when the session namespace/database actually changes."""
    global _RPC_DB_NS, _RPC_DB_NAME
    if ns == _RPC_DB_NS and db_name == _RPC_DB_NAME:
        return
    await db.use(ns, db_name)
    _RPC_DB_NS = ns
    _RPC_DB_NAME = db_name


class SurrealStatementError(RuntimeError):
    """Deterministic SurrealDB statement/protocol error; retrying cannot succeed.

    Public because the redelivery boundary makes the same judgment the
    transport does: an RPC-level failure derives from the statement and its
    data shape, not the connection, so no re-issue of the identical work can
    succeed. Write contention never surfaces here — the anchor-batch design
    adjudicates contention by post-write state inspection, not exceptions.
    """


def _extract_statement_results(response: Any) -> list[dict[str, Any]]:
    if not isinstance(response, dict):
        return []
    rpc_error = response.get("error")
    if rpc_error is not None:
        raise SurrealStatementError(f"SurrealDB RPC error: {rpc_error}")
    stmts = response.get("result")
    if not isinstance(stmts, list):
        return []
    return [s for s in stmts if isinstance(s, dict)]


async def _async_run(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    url = _get_surreal_url()
    auth = _get_surreal_auth()
    db_name = getattr(settings, "SURREAL_DB", os.getenv("SURREAL_DB", "extractor"))

    global _detected_ns
    # EDGE-04 fix: retry with exponential backoff to handle transient TCP resets,
    # SurrealDB container restarts, and Cloud Run cold-start connection delays.
    _max_attempts = 3
    last_exc: Exception | None = None
    for attempt in range(_max_attempts):
        try:
            if not _detected_ns and "INFO FOR ROOT" not in sql:
                # Detection probes namespaces on a dedicated connection so it
                # cannot mutate the shared session while queries are in flight.
                _detect_active_namespace(url, db_name)
            db = await _ensure_shared_db(url, auth)
            ns, _ = _get_surreal_ns_db()
            await _use_ns_db_if_needed(db, ns, db_name)
            # query_raw returns every per-statement result; db.query()
            # collapses to response["result"][0] and would hide later
            # statements (RETURN values, COMMIT, RELATE rows) — which
            # broke transaction callers that parse statement results.
            return _extract_statement_results(await db.query_raw(sql, params))
        except SurrealStatementError:
            # Semantic/protocol errors are deterministic — retrying the same
            # statement cannot succeed and may double-apply ambiguous commits.
            raise
        except Exception as exc:
            last_exc = exc
            # Drop the shared connection so the next attempt re-establishes a
            # clean session (covers TCP resets, idle timeouts, and token expiry).
            await _drop_shared_db()
            if attempt < _max_attempts - 1:
                wait_secs = 2**attempt  # 1s, 2s
                logger.warning(
                    "[SurrealDB] Query attempt %d/%d failed (%s). Retrying in %ds...",
                    attempt + 1,
                    _max_attempts,
                    exc,
                    wait_secs,
                )
                await asyncio.sleep(wait_secs)
            else:
                logger.exception(
                    "[SurrealDB] event=surrealdb_query_exhausted operation=query attempts=%d sql=%s",
                    _max_attempts,
                    sql[:120],
                )

    raise RuntimeError(f"SurrealDB error after {_max_attempts} attempts: {last_exc}") from last_exc


def run(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Execute SurrealQL and return per-statement result envelopes.

    Error contract: statement-level failures are returned as
    ``{"status": "ERR", "detail": ...}`` entries — ``run`` itself does not
    raise for query errors (transport/connection failures do raise).
    Callers must surface errors via ``check_surreal_error``, ``first_result``,
    ``last_non_null_result``, or ``execute_write_transaction``; reading
    ``result`` payloads without one of those helpers silently swallows
    server-side rejections. Offline mode returns a single OK envelope.
    """

    if is_offline():
        return [{"status": "OK", "result": []}]

    return cast(list[dict[str, Any]], _submit_to_rpc_loop(_async_run(sql, params)))


def check_surreal_error(obj: Any) -> None:
    """Raise ``RuntimeError`` when a SurrealDB response envelope carries ``status == "ERR"``.

    Recurses through statement lists; ``None`` for clean envelopes. This is
    the surfacing half of ``run()``'s error contract — call it (or a sibling
    result helper) before reading payloads.
    """
    if isinstance(obj, list):
        for item in obj:
            check_surreal_error(item)
        return
    if isinstance(obj, dict) and obj.get("status") == "ERR":
        detail = obj.get("detail") or obj.get("information") or obj.get("result") or repr(obj)
        raise RuntimeError(f"SurrealDB query failed: {detail}")


_PROVENANCE_OWNER_MISMATCH_MARKER = "belongs to a different owner"


@contextmanager
def permanent_owner_mismatch(message: str) -> Iterator[None]:
    """Translate a SurrealQL THROW owner-guard into the permanent ValueError vocabulary.

    Provenance owner-mismatch ``THROW``s surface as ``RuntimeError`` via
    ``check_surreal_error``. The Eventarc receiver classifies only
    ``ValueError`` as permanent (ack-and-drop); a foreign-owner record can
    never succeed on retry, so the mismatch must be re-raised in that
    vocabulary or poisoned deliveries burn the Cloud Tasks retry budget.
    """
    try:
        yield
    except RuntimeError as exc:
        if _PROVENANCE_OWNER_MISMATCH_MARKER in str(exc):
            raise ValueError(message) from exc
        raise


def is_transient_write_conflict(exc: Exception) -> bool:
    """True for SurrealDB retryable snapshot/write-conflict error shapes.

    The engine emits two distinct vocabularies for the same transient class:
    statement-time invalidation surfaces as "query was not executed due to a
    failed transaction", while the commit-time write-write conflict surfaces
    as "Transaction conflict: Write conflict, retry the transaction" — the
    latter carries no "failed transaction" substring, so a matcher keyed on
    the first shape alone never retries commit-time conflicts and silently
    defeats every conflict-driven design built on this helper (audit6 T-1).
    Both shapes are the engine's explicit retryability signal.
    """
    msg = str(exc).lower()
    return "failed transaction" in msg or "write conflict" in msg


def execute_write_transaction(sql: str, params: dict[str, Any], attempts: int = 5) -> list[dict[str, Any]]:
    """Run an idempotent write transaction, retrying snapshot commit conflicts."""
    for attempt in range(attempts):
        res = run(sql, params)
        try:
            check_surreal_error(res)
            return res
        except RuntimeError as exc:
            conflict = is_transient_write_conflict(exc)
            if not conflict or attempt == attempts - 1:
                raise
            # Full jitter decorrelates contending writers: fixed exponential
            # backoff retries every competitor on the same schedule, so writers
            # that collided once keep colliding until the attempt budget exhausts.
            time.sleep(random.uniform(0, 0.01 * 2**attempt))  # nosec B311 # noqa: S311 -- non-cryptographic retry-timing decorrelation
    raise RuntimeError("unreachable write transaction retry state")


def _result_payload(item: Any) -> Any:
    return item.get("result") if isinstance(item, dict) and "result" in item else item


def _as_result_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if val is not None:
        return [val]
    return []


def first_result(results: Any) -> list[dict[str, Any]]:
    """Extract the first statement's row payload from a ``run()`` response.

    Raises ``RuntimeError`` via ``check_surreal_error`` on ERR envelopes.
    Precondition: pass only row-returning statements — scalar payloads can
    yield non-dict elements even though the annotation promises dict rows.
    """
    if not results:
        return []
    check_surreal_error(results)
    if isinstance(results, list):
        if isinstance(results[0], dict) and "result" in results[0]:
            return _as_result_list(_result_payload(results[0]))
        return results
    if isinstance(results, dict):
        return _as_result_list(_result_payload(results))
    return []


def last_non_null_result(results: Any) -> Any:
    """Return the final non-None statement result from a multi-statement SurrealDB transaction."""
    if not results:
        return None
    if isinstance(results, dict):
        check_surreal_error(results)
        return results.get("result") if "result" in results else results
    if not isinstance(results, list):
        return None
    check_surreal_error(results)
    for item in reversed(results):
        val = item.get("result") if isinstance(item, dict) and "result" in item else item
        if val is not None:
            return val
    return None


async def _async_check_health() -> bool:
    # A bare WebSocket handshake proves nothing the app depends on: wrong
    # credentials, a missing namespace/database, or an engine that accepts
    # sockets while rejecting statements all report "healthy" while every real
    # query fails. The probe must exercise the same signin/USE/query path the
    # RPC lanes use — including namespace detection, which is itself
    # credential-dependent (audit round 13 S-F2).
    try:
        url = _get_surreal_url()
        auth = _get_surreal_auth()
        db_name = getattr(settings, "SURREAL_DB", os.getenv("SURREAL_DB", "extractor"))
        global _detected_ns
        if not _detected_ns:
            _detect_active_namespace(url, db_name)
        db = await _ensure_shared_db(url, auth)
        ns, _ = _get_surreal_ns_db()
        await _use_ns_db_if_needed(db, ns, db_name)
        await db.query_raw("RETURN 1;")
        logger.debug("[SurrealDB] Health check query successful.")
        return True
    except Exception as e:
        logger.exception("[SurrealDB] WebSocket health check failed: %s", e)
        return False


async def _close_shared_db_on_loop() -> None:
    await _drop_shared_db()


def _shutdown_rpc_loop() -> None:
    """Best-effort orderly shutdown of the shared connection and RPC loop."""
    loop = _RPC_LOOP
    if loop is None or not loop.is_running():
        return
    try:
        asyncio.run_coroutine_threadsafe(_close_shared_db_on_loop(), loop).result(timeout=5)
    except Exception as shutdown_err:
        logger.debug("[SurrealDB] RPC loop shutdown warning: %s", shutdown_err)
    try:
        loop.call_soon_threadsafe(loop.stop)
    except Exception as stop_err:
        logger.debug("[SurrealDB] RPC loop stop warning: %s", stop_err)


atexit.register(_shutdown_rpc_loop)


def check_health() -> bool:
    """Return whether SurrealDB answers a health probe; never raises.

    ``False`` in offline mode or on any transport/timeout failure — callers
    treat ``False`` as backend-unavailable, not as an exception path.
    """

    if is_offline():
        return False

    try:
        return bool(_submit_to_rpc_loop(_async_check_health(), timeout=15))
    except Exception as health_err:
        logger.exception("[SurrealDB] Health check dispatch failed: %s", health_err)
        return False


from extractor.surreal.surreal_audit import (  # noqa: F401
    MonthlyBudgetEvaluation,
    insert_audit_log_row,
    list_audit_logs,
    monthly_budget_evaluation,
    monthly_spend_ledger_add,
    monthly_spend_ledger_total,
    monthly_spend_snapshot,
)
from extractor.surreal.surreal_cache import (  # noqa: F401
    delete_rag_cache_for_document,
    invalidate_document_rag_caches,
    purge_all_rag_cache,
    purge_expired_rag_cache,
    search_rag_cache_hnsw,
    upsert_rag_cache,
)
from extractor.surreal.surreal_chunks import (  # noqa: F401
    clone_chunks,
    count_documents_chunks,
    delete_chunks,
    find_chunk_embedding,
    find_chunk_embeddings_batch,
    get_document_all_chunks,
    get_document_chunks,
    recreate_chunks,
    search_chunks_bm25,
    search_chunks_hnsw,
)
from extractor.surreal.surreal_documents import (  # noqa: F401
    claim_document_for_processing,
    claim_document_for_reembedding,
    count_documents_by_file_path,
    count_documents_with_path_excluding,
    create_document,
    delete_document,
    delete_document_with_mirror,
    get_document,
    get_document_aggregates,
    get_document_by_hash,
    get_documents,
    list_completed_document_uuids,
    list_document_statuses,
    list_document_uuids,
    list_documents,
    list_expired_documents,
    list_stale_documents,
    offline_document_lookup_kwargs,
    persist_document_task_identity,
    retry_sqlite_lock,
    touch_document,
    update_document,
    update_document_cas,
    update_document_lifecycle_if_status,
)
from extractor.surreal.surreal_exam import (  # noqa: F401
    FIELD_DISTRACTOR_RATIONALES,
    SUPPORTED_DIFFICULTIES,
    ExamAttempt,
    GeneratedExamItemRaw,
    attempt_session_exists,
    get_exam_items_by_ids,
    get_exam_items_with_anchor_map,
    get_session_attempt,
    list_exam_items,
    record_attempt,
    save_exam_items,
    update_attempt_rating,
)
from extractor.surreal.surreal_kv import (  # noqa: F401
    RAG_SEARCH_CACHE_PREFIX,
    kv_cache_add,
    kv_cache_delete,
    kv_cache_delete_if_value,
    kv_cache_delete_pattern,
    kv_cache_get,
    kv_cache_set,
    kv_cache_set_if_document_exists,
    purge_expired_kv_cache,
)
from extractor.surreal.surreal_memory import (  # noqa: F401
    add_user_memory,
    count_user_memories,
    purge_expired_user_memories,
    search_user_memories,
)
from extractor.surreal.surreal_provenance_anchors import (  # noqa: F401
    AnchorBatchWrite,
    anchors_exist_for_version,
    create_anchors_with_provenance,
    search_anchors_hybrid,
)
from extractor.surreal.surreal_provenance_crystals import (  # noqa: F401
    CrystalGrounding,
    create_crystal_with_provenance,
    list_crystals_for_user,
    list_crystals_with_anchors,
)
from extractor.surreal.surreal_provenance_sources import (  # noqa: F401
    SourceUpsert,
    get_next_source_version,
    get_source,
    get_source_version_counter,
    get_source_version_state,
    list_active_gcs_sources,
    mark_sources_reconciled,
    tombstone_source,
    upsert_source,
    upsert_source_version_state,
)
from extractor.surreal.surreal_purge import purge_all  # noqa: F401
from extractor.surreal.surreal_rate_limit import (  # noqa: F401
    consume_rate_limit_slot_atomic,
    consume_rate_limit_slot_pair_atomic,
    purge_expired_rate_limits,
)
from extractor.surreal.surreal_settings import (  # noqa: F401
    SurrealSettings,
    get_or_create_system_settings_record,
    save_system_settings,
)
