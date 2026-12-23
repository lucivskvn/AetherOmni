"""Live SurrealDB contract tests for production SurrealQL branches.

These tests exercise the real WebSocket RPC path against an ephemeral
in-memory SurrealDB instance, covering tenant fencing, transactions, and
conditional updates that the offline in-memory mirror cannot verify.

Opt-in: set ``SURREAL_LIVE_TEST=1`` and ensure the ``surreal`` CLI is on
PATH. The suite starts its own throwaway server on a random localhost port
and applies ``schema.surql``; it never touches a remote database.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess  # nosec B404
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
from django.test import SimpleTestCase, override_settings

from extractor import surreal_db as sdb
from extractor.surreal import surreal_exam

ROOT = Path(__file__).resolve().parents[3]
SCHEMA_PATH = ROOT / "schema.surql"
LIVE_TEST_ENABLED = os.getenv("SURREAL_LIVE_TEST") == "1" and shutil.which("surreal") is not None


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(http_url: str, proc: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"surreal start exited early with code {proc.returncode}")
        try:
            if httpx.get(f"{http_url}/health", timeout=1.0).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError("Timed out waiting for ephemeral SurrealDB to become healthy")


def _run_conflict_tolerant(sql: str, params: dict | None = None, attempts: int = 6):
    """sdb.run + check with retry on the transient write-conflict vocabulary.

    Parallel gate batches share the host's ephemeral-port space, and the
    memory backend's commit-time conflicts ("write conflict, retry the
    transaction") are the engine's explicit retryability signal — production
    callers absorb them through execute_write_transaction, and pins must use
    the same vocabulary or they flake on load, not on semantics. Permanent
    failures (coercion, guards) are NOT the transient shape and still raise
    on the first attempt."""
    import time as _time

    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            res = sdb.run(sql, params)
            sdb.check_surreal_error(res)
            return res
        except RuntimeError as exc:
            if not sdb.is_transient_write_conflict(exc):
                raise
            last_exc = exc
            _time.sleep(0.05 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


@unittest.skipUnless(LIVE_TEST_ENABLED, "Set SURREAL_LIVE_TEST=1 with the surreal CLI on PATH")
class SurrealLiveContractTests(SimpleTestCase):
    """Contract tests against a real SurrealDB engine (memory backend)."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        # Parallel `run_checks.sh` invocations across worktrees each start an
        # ephemeral server. `_free_port` is inherently TOCTOU — the probe
        # releases the port before surreal rebinds it — and Linux ephemeral
        # allocation readily rehands a just-freed port, so two suites can
        # collide on one port. When that happens the loser's health probe is
        # answered by the winner's server, and fixed namespace/database names
        # would make both suites share one memory instance: concurrent writes
        # from the foreign suite then surface here as "query was not executed
        # due to a failed transaction". Two defenses: a unique namespace per
        # run keeps data isolated even under port confusion, and an
        # early-exit retry picks a fresh port when the bind was lost.
        cls._ns = f"korda_{uuid.uuid4().hex[:12]}"
        cls._db = f"extractor_{uuid.uuid4().hex[:12]}"
        cls._proc = None
        cls._port = 0
        cls._http_url = ""
        start_error: Exception | None = None
        for _attempt in range(5):
            candidate_port = _free_port()
            candidate_url = f"http://127.0.0.1:{candidate_port}"
            proc = subprocess.Popen(  # nosec B603
                [
                    "surreal",
                    "start",
                    "--log",
                    "error",
                    "--bind",
                    f"127.0.0.1:{candidate_port}",
                    "--user",
                    "root",
                    "--pass",
                    "root",
                    "memory",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                _wait_for_health(candidate_url, proc)
            except RuntimeError as exc:
                start_error = exc
                proc.kill()
                continue
            if proc.poll() is not None:
                # Health was answered by a foreign suite's server while our
                # own process lost the bind race — retry on a fresh port
                # rather than borrowing a server we do not control.
                start_error = RuntimeError("ephemeral server lost the port bind race")
                continue
            cls._proc = proc
            cls._port = candidate_port
            cls._http_url = candidate_url
            break
        if cls._proc is None:
            raise RuntimeError(f"could not start ephemeral SurrealDB after 5 attempts: {start_error}")
        # surreal import requires `OPTION IMPORT;` (v3); apply the schema via
        # the /sql endpoint instead so DEFINE EVENT/FIELD side effects run.
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        response = httpx.post(
            f"{cls._http_url}/sql",
            content=schema_sql,
            headers={"surreal-ns": cls._ns, "surreal-db": cls._db},
            auth=("root", "root"),
            timeout=60.0,
        )
        response.raise_for_status()
        cls._settings_override = override_settings(
            SURREALDB_OFFLINE=False,
            SURREAL_URL=f"ws://127.0.0.1:{cls._port}",
            SURREAL_USER="root",
            SURREAL_PASS="root",
            SURREAL_NS=cls._ns,
            SURREAL_DB=cls._db,
            DEBUG=True,
        )
        cls._settings_override.enable()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._settings_override.disable()
        sdb._shutdown_rpc_loop()
        cls._proc.terminate()
        try:
            cls._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls._proc.kill()
        super().tearDownClass()

    def setUp(self) -> None:
        sdb._reset_detected_config()
        self.owner_a = f"owner-a-{uuid.uuid4().hex[:8]}"
        self.owner_b = f"owner-b-{uuid.uuid4().hex[:8]}"

    # ── helpers ──────────────────────────────────────────────────────────

    # Provenance tables write deterministic record ids in production
    # (type::record("anchor", anchor_id) etc.); grounded_in/anchored_in edges
    # resolve only against those ids, so fixtures must match or edges point at
    # phantom records.
    _DETERMINISTIC_ID_KEYS = {"source": "source_id", "anchor": "anchor_id", "crystal": "crystal_id"}

    def _insert(self, table: str, fields: dict) -> None:
        assignments = ", ".join(f"{k}: ${k}" for k in fields)
        id_key = self._DETERMINISTIC_ID_KEYS.get(table)
        target = f'type::record("{table}", ${id_key})' if id_key and id_key in fields else table
        sql = f"CREATE {target} CONTENT {{ {assignments} }};"
        sdb.check_surreal_error(sdb.run(sql, fields))

    def _create_source(self, source_id: str, owner_id: str) -> None:
        self._insert(
            "source",
            {
                "source_id": source_id,
                "doc_slug": f"doc-{source_id}",
                "owner_id": owner_id,
                "sha256": f"sha-{source_id}",
            },
        )

    def _create_anchor(self, anchor_id: str, source_id: str, owner_id: str) -> None:
        self._insert(
            "anchor",
            {
                "anchor_id": anchor_id,
                "source_id": source_id,
                "doc_slug": f"doc-{source_id}",
                "owner_id": owner_id,
                "quote": f"verbatim quote for {anchor_id}",
            },
        )

    def _delete_anchor(self, anchor_id: str) -> None:
        """Best-effort fixture cleanup for the shared live database — sweep-
        eligible residue must never leak into sibling tests regardless of
        where the pin body fails."""
        sdb.run("DELETE anchor WHERE anchor_id = $a;", {"a": anchor_id})

    # ── tests ────────────────────────────────────────────────────────────

    def test_rate_limit_atomic_denies_after_quota(self) -> None:
        key = f"rl-{uuid.uuid4().hex}"
        self.assertTrue(sdb.consume_rate_limit_slot_atomic(key, max_requests=2, window_seconds=60))
        self.assertTrue(sdb.consume_rate_limit_slot_atomic(key, max_requests=2, window_seconds=60))
        self.assertFalse(sdb.consume_rate_limit_slot_atomic(key, max_requests=2, window_seconds=60))

    def test_rate_limit_ambiguous_commit_replay_never_double_counts(self) -> None:
        """Transport retries re-execute a committed transaction when the
        response is lost — without request-id dedupe, one logical request
        consumes a slot per retry, so users hit quota at half the configured
        rate during flaky-transport windows. A same-rid re-execution must
        decide identically without re-incrementing."""
        from unittest.mock import patch as _patch

        key = f"rl-replay-{uuid.uuid4().hex}"
        fixed = uuid.uuid4().hex

        class _FixedUUID:
            def __init__(self, hexval):
                self.hex = hexval

        with _patch("extractor.surreal.surreal_rate_limit.uuid.uuid4", return_value=_FixedUUID(fixed)):
            # First execution: commits the insert/increment.
            self.assertTrue(sdb.consume_rate_limit_slot_atomic(key, max_requests=2, window_seconds=60))
            # Same-rid replay (the ambiguous-commit case): allow again, no double-count.
            self.assertTrue(sdb.consume_rate_limit_slot_atomic(key, max_requests=2, window_seconds=60))

        rows = sdb.first_result(sdb.run("SELECT request_count FROM rate_limits WHERE key = $k;", {"k": key}))
        self.assertEqual(rows[0]["request_count"], 1, "same-rid replay must not re-increment")
        # A genuinely new request (fresh rid) consumes the second slot normally.
        self.assertTrue(sdb.consume_rate_limit_slot_atomic(key, max_requests=2, window_seconds=60))
        rows = sdb.first_result(sdb.run("SELECT request_count FROM rate_limits WHERE key = $k;", {"k": key}))
        self.assertEqual(rows[0]["request_count"], 2)
        # And quota still denies at the cap.
        self.assertFalse(sdb.consume_rate_limit_slot_atomic(key, max_requests=2, window_seconds=60))

    def test_upsert_source_rejects_cross_owner_write(self) -> None:
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug="doc-1",
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/doc.pdf",
                sha256="abc123",
            )
        )
        with self.assertRaises(RuntimeError):
            sdb.upsert_source(
                sdb.SourceUpsert(
                    source_id=source_id,
                    doc_slug="doc-1",
                    owner_id=self.owner_b,
                    title="Hijack",
                    mime_type="application/pdf",
                    gcs_uri="gs://bucket/evil.pdf",
                    sha256="def456",
                )
            )

    def test_tombstone_source_owner_fencing(self) -> None:
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        self._create_source(source_id, self.owner_a)
        self.assertFalse(sdb.tombstone_source(self.owner_b, source_id))
        self.assertTrue(sdb.tombstone_source(self.owner_a, source_id))
        rows = sdb.first_result(
            sdb.run("SELECT gcs_status, gcs_uri FROM source WHERE source_id = $sid;", {"sid": source_id})
        )
        self.assertEqual(rows[0]["gcs_status"], "purged")
        self.assertEqual(rows[0]["gcs_uri"], "")

    def test_tombstone_source_cas_refuses_racing_reactivation(self) -> None:
        """Sweep compare-and-swap pin (live SQL leg): the sweep probes the object
        state it read; a re-upload reactivating the row between read and write
        allocates a strictly newer generation, and the tombstone must not land on
        it — otherwise purge-tombstone terminality permanently blocks recovery of
        a live object (CodeRabbit major on #571)."""
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/live.pdf",
                sha256="sha-cas",
                gcs_generation=100,
            )
        )
        uri = "gs://bucket/live.pdf"
        # Stale observed generation: the row has moved past what the sweep read.
        self.assertFalse(sdb.tombstone_source(self.owner_a, source_id, expected_gcs_uri=uri, expected_generation=99))
        row = sdb.first_result(
            sdb.run("SELECT gcs_status, gcs_uri FROM source WHERE source_id = $s;", {"s": source_id})
        )
        self.assertEqual(row[0]["gcs_status"], "active")
        self.assertEqual(row[0]["gcs_uri"], uri)
        # URI drift alone also refuses.
        self.assertFalse(
            sdb.tombstone_source(
                self.owner_a, source_id, expected_gcs_uri="gs://bucket/other.pdf", expected_generation=100
            )
        )
        # The exact observed state tombstones.
        self.assertTrue(sdb.tombstone_source(self.owner_a, source_id, expected_gcs_uri=uri, expected_generation=100))
        row = sdb.first_result(sdb.run("SELECT gcs_status FROM source WHERE source_id = $s;", {"s": source_id}))
        self.assertEqual(row[0]["gcs_status"], "purged")

    def _insert_active_gcs_source(self, source_id: str) -> None:
        self._insert(
            "source",
            {
                "source_id": source_id,
                "doc_slug": f"doc-{source_id}",
                "owner_id": self.owner_a,
                "sha256": f"sha-{source_id}",
                "gcs_uri": f"gs://bucket/{source_id}.pdf",
            },
        )

    def test_reconciliation_scan_orders_never_examined_first_live(self) -> None:
        """Starvation pin (live SQL leg): ORDER BY reconciled_at ASC must sort
        NONE watermarks — rows never examined, including everything predating
        the field — ahead of examined rows, or a corpus larger than the scan
        limit never examines its tail."""
        tag = uuid.uuid4().hex[:8]
        examined, unexamined = f"src-examined-{tag}", f"src-unexamined-{tag}"
        self._insert_active_gcs_source(examined)
        self._insert_active_gcs_source(unexamined)
        sdb.mark_sources_reconciled([examined])

        rows = sdb.first_result(
            sdb.run(
                "SELECT source_id FROM source WHERE source_id IN $ids ORDER BY reconciled_at ASC;",
                {"ids": [examined, unexamined]},
            )
        )
        self.assertEqual([r["source_id"] for r in rows], [unexamined, examined])
        # And the scan itself presents the unexamined row ahead of the examined one.
        scan = [
            r["source_id"] for r in sdb.list_active_gcs_sources(limit=500) if r["source_id"] in (examined, unexamined)
        ]
        self.assertEqual(scan, [unexamined, examined])

    def test_reconciliation_watermark_rotation_live(self) -> None:
        """Rotation pin (live SQL leg): batch-advancing the watermark on the
        scanned window must rotate those rows behind never-examined ones — the
        failure mode being pinned is the same frontier re-probed every sweep."""
        tag = uuid.uuid4().hex[:8]
        ids = [f"src-rot{i}-{tag}" for i in range(3)]
        for sid in ids:
            self._insert_active_gcs_source(sid)

        sdb.mark_sources_reconciled([ids[0], ids[1]])
        scan = [r["source_id"] for r in sdb.list_active_gcs_sources(limit=500) if r["source_id"] in ids]
        self.assertEqual(scan[0], ids[2])
        self.assertEqual(sorted(scan[1:]), sorted(ids[:2]))

        # The watermark value round-trips as a datetime on the row.
        rows = sdb.first_result(sdb.run("SELECT reconciled_at FROM source WHERE source_id = $s;", {"s": ids[0]}))
        self.assertIsNotNone(rows[0].get("reconciled_at"))

    def test_upsert_preserves_reconciliation_watermark_live(self) -> None:
        """Parity pin (live SQL leg): the ingest UPSERT ... MERGE field list
        never names reconciled_at, so re-ingestion must not reset the row's
        rotation position."""
        source_id = f"src-wm-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        uri = "gs://bucket/wm.pdf"
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri=uri,
                sha256="sha-wm",
                gcs_generation=7,
            )
        )
        sdb.mark_sources_reconciled([source_id])
        before = sdb.first_result(sdb.run("SELECT reconciled_at FROM source WHERE source_id = $s;", {"s": source_id}))[
            0
        ]["reconciled_at"]
        self.assertIsNotNone(before)

        # Same-generation replay — the ingest write path must not clear it.
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri=uri,
                sha256="sha-wm",
                gcs_generation=7,
            )
        )
        after = sdb.first_result(sdb.run("SELECT reconciled_at FROM source WHERE source_id = $s;", {"s": source_id}))[
            0
        ]["reconciled_at"]
        self.assertEqual(after, before)

    def test_upsert_source_ignores_older_gcs_generation(self) -> None:
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        base = {
            "source_id": source_id,
            "doc_slug": doc_slug,
            "owner_id": self.owner_a,
            "title": "Doc",
            "mime_type": "application/pdf",
            "gcs_uri": "gs://bucket/doc.pdf",
        }
        sdb.upsert_source(sdb.SourceUpsert(**base, sha256="sha-v1", gcs_generation=100, version=1))
        sdb.upsert_source(sdb.SourceUpsert(**base, sha256="sha-v2", gcs_generation=200, version=2))
        stale = sdb.upsert_source(sdb.SourceUpsert(**base, sha256="sha-stale", gcs_generation=150, version=3))
        self.assertEqual(stale["gcs_generation"], 200)
        self.assertEqual(stale["sha256"], "sha-v2")
        self.assertEqual(stale["version"], 2)
        rows = sdb.first_result(
            sdb.run("SELECT gcs_generation, sha256, version FROM source WHERE source_id = $sid;", {"sid": source_id})
        )
        self.assertEqual((rows[0]["gcs_generation"], rows[0]["sha256"], rows[0]["version"]), (200, "sha-v2", 2))

    def test_concurrent_generation_upserts_converge_without_transaction_failures(self) -> None:
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        slug = f"doc-{uuid.uuid4().hex[:8]}"

        def write_generation(generation: int):
            return sdb.upsert_source(
                sdb.SourceUpsert(
                    source_id=source_id,
                    doc_slug=slug,
                    owner_id=self.owner_a,
                    title="Doc",
                    mime_type="application/pdf",
                    gcs_uri="gs://bucket/doc.pdf",
                    sha256="",
                    gcs_generation=generation,
                    version=1,
                )
            )

        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(write_generation, range(100, 110)))
        saved = sdb.get_source(source_id)
        assert saved is not None
        self.assertEqual(saved["gcs_generation"], 109)
        self.assertGreaterEqual(saved["version"], 1)
        self.assertLessEqual(saved["version"], 10)

    def test_shared_doc_slug_source_ids_allocate_unique_versions(self) -> None:
        slug = f"doc-{uuid.uuid4().hex[:8]}"

        def upsert(source_id: str, generation: int, sha256: str, version: int):
            return sdb.upsert_source(
                sdb.SourceUpsert(
                    source_id=source_id,
                    doc_slug=slug,
                    owner_id=self.owner_a,
                    title="Doc",
                    mime_type="application/pdf",
                    gcs_uri=f"gs://bucket/{source_id}.pdf",
                    sha256=sha256,
                    gcs_generation=generation,
                    version=version,
                )
            )

        first = upsert(f"{self.owner_a}:a", 100, "sha-a1", 1)
        second = upsert(f"{self.owner_a}:b", 101, "sha-b1", 2)
        third = upsert(f"{self.owner_a}:a", 102, "sha-a2", 2)
        self.assertEqual((first["version"], second["version"], third["version"]), (1, 2, 3))

        retry = upsert(f"{self.owner_a}:b", 101, "sha-b1", 3)
        self.assertEqual(retry["version"], 2)
        self.assertEqual(
            sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=f"{self.owner_a}:b",
                    doc_slug=slug,
                    owner_id=self.owner_a,
                    version=2,
                    anchors=[{"quote": "stale slug version"}],
                )
            ),
            0,
        )
        self.assertEqual(
            sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=f"{self.owner_a}:a",
                    doc_slug=slug,
                    owner_id=self.owner_a,
                    version=3,
                    anchors=[{"quote": "current slug version"}],
                )
            ),
            1,
        )

    def test_version_counter_survives_source_moving_to_another_slug(self) -> None:
        """The writer's acceptance predicate compares against the monotonic
        source_version counter — which must NOT regress when a sibling source
        moves to a different slug, even though max(source.version) at the old
        slug does. Adjudicating rejections off the row-max reconstruction
        instead of this counter re-classifies permanent rejections as
        transient and retries paid extraction until subscription expiry
        (CodeRabbit review thread on #481)."""
        slug_s = f"doc-{uuid.uuid4().hex[:8]}"
        slug_t = f"doc-{uuid.uuid4().hex[:8]}"

        def upsert(source_id: str, slug: str, generation: int, sha256: str, version: int):
            return sdb.upsert_source(
                sdb.SourceUpsert(
                    source_id=source_id,
                    doc_slug=slug,
                    owner_id=self.owner_a,
                    title="Doc",
                    mime_type="application/pdf",
                    gcs_uri=f"gs://bucket/{source_id}.pdf",
                    sha256=sha256,
                    gcs_generation=generation,
                    version=version,
                )
            )

        a = upsert(f"{self.owner_a}:mv-a", slug_s, 100, "sha-a1", 1)
        b = upsert(f"{self.owner_a}:mv-b", slug_s, 101, "sha-b1", 2)
        self.assertEqual((a["version"], b["version"]), (1, 2))
        self.assertEqual(sdb.get_source_version_counter(self.owner_a, slug_s), 2)

        # Move B to a different slug: the old slug's row-max regresses to 1,
        # but the writer counter must retain 2 — a v1 replay is permanent.
        upsert(f"{self.owner_a}:mv-b", slug_t, 102, "sha-b2", 3)
        self.assertEqual(
            sdb.get_source_version_counter(self.owner_a, slug_s),
            2,
            "counter regressed when the sibling moved slugs — adjudication would loop",
        )
        # The reconstruction this replaces really does diverge: pin the contrast.
        self.assertEqual(sdb.get_next_source_version(self.owner_a, slug_s), 2)
        # get_next is max+1 == 2 here, which a persisted_v1 equality check would
        # misread as 'counter unmoved'; the authoritative counter says moved.

    def test_concurrent_shared_doc_slug_sources_allocate_unique_versions(self) -> None:
        slug = f"doc-{uuid.uuid4().hex[:8]}"

        def write_source(index: int):
            return sdb.upsert_source(
                sdb.SourceUpsert(
                    source_id=f"{self.owner_a}:src-{index}",
                    doc_slug=slug,
                    owner_id=self.owner_a,
                    title="Doc",
                    mime_type="application/pdf",
                    gcs_uri=f"gs://bucket/{index}.pdf",
                    sha256=f"sha-{index}",
                    gcs_generation=100 + index,
                    version=1,
                )
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(write_source, range(4)))
        versions = sorted(int(row["version"]) for row in results)
        self.assertEqual(versions, [1, 2, 3, 4])

    def test_empty_sha_does_not_collapse_distinct_gcs_generations(self) -> None:
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        base = {
            "source_id": source_id,
            "doc_slug": f"doc-{uuid.uuid4().hex[:8]}",
            "owner_id": self.owner_a,
            "title": "Doc",
            "mime_type": "application/pdf",
            "gcs_uri": "gs://bucket/doc.pdf",
            "sha256": "",
        }
        first = sdb.upsert_source(sdb.SourceUpsert(**base, gcs_generation=100, version=1))
        second = sdb.upsert_source(sdb.SourceUpsert(**base, gcs_generation=101, version=2))
        retry = sdb.upsert_source(sdb.SourceUpsert(**base, gcs_generation=101, version=3))
        self.assertEqual((first["version"], second["version"], retry["version"]), (1, 2, 2))

    def test_concurrent_same_version_anchor_retries_converge_idempotently(self) -> None:
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/doc.pdf",
                sha256="abc123",
                version=1,
            )
        )
        anchors = [{"quote": "same retried quote"}]

        def write_batch(_index: int) -> int:
            return sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=source_id,
                    doc_slug=doc_slug,
                    owner_id=self.owner_a,
                    version=1,
                    anchors=anchors,
                )
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(write_batch, range(6)))
        self.assertEqual(results, [1] * 6)
        rows = sdb.first_result(
            sdb.run(
                "SELECT anchor_id FROM anchor WHERE owner_id = $owner_id AND doc_slug = $doc_slug AND status = 'active';",
                {"owner_id": self.owner_a, "doc_slug": doc_slug},
            )
        )
        self.assertEqual(len(rows), 1)

    def test_concurrent_mixed_anchor_versions_converge_to_current_source(self) -> None:
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        base: dict[str, Any] = {
            "source_id": source_id,
            "doc_slug": doc_slug,
            "owner_id": self.owner_a,
            "title": "Doc",
            "mime_type": "application/pdf",
            "gcs_uri": "gs://bucket/doc.pdf",
        }
        sdb.upsert_source(sdb.SourceUpsert(**base, sha256="sha-v1", version=1))
        self.assertEqual(
            sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=source_id,
                    doc_slug=doc_slug,
                    owner_id=self.owner_a,
                    version=1,
                    anchors=[{"anchor_id": "initial", "quote": "initial quote"}],
                )
            ),
            1,
        )
        sdb.upsert_source(sdb.SourceUpsert(**base, sha256="sha-v2", version=2))

        def write_batch(item: tuple[int, int]) -> int:
            version, index = item
            return sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=source_id,
                    doc_slug=doc_slug,
                    owner_id=self.owner_a,
                    version=version,
                    anchors=[{"anchor_id": f"mixed-{version}-{index}", "quote": f"quote {version}-{index}"}],
                )
            )

        tasks = [(1, 0), (2, 0), (1, 1), (2, 1), (2, 2), (1, 2)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(write_batch, tasks))

        self.assertEqual(results, [0, 1, 0, 1, 1, 0])
        rows = sdb.first_result(
            sdb.run(
                "SELECT version, status FROM anchor WHERE owner_id = $owner_id AND doc_slug = $doc_slug;",
                {"owner_id": self.owner_a, "doc_slug": doc_slug},
            )
        )
        statuses = [(row["version"], row["status"]) for row in rows]
        self.assertEqual(len(rows), 4)
        self.assertEqual(statuses.count((1, "superseded")), 1)
        self.assertEqual(statuses.count((1, "active")), 0)
        self.assertEqual(statuses.count((2, "active")), 3)

    def test_stale_anchor_version_cannot_reactivate_superseded_anchors(self) -> None:
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/doc.pdf",
                sha256="abc123",
            )
        )
        self.assertEqual(
            sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=source_id,
                    doc_slug=doc_slug,
                    owner_id=self.owner_a,
                    version=1,
                    anchors=[{"quote": "old quote"}],
                )
            ),
            1,
        )
        initial_anchor_rows = sdb.first_result(
            sdb.run(
                "SELECT anchor_id, created_at FROM anchor WHERE owner_id = $owner_id AND doc_slug = $doc_slug;",
                {"owner_id": self.owner_a, "doc_slug": doc_slug},
            )
        )
        initial_source_rows = sdb.first_result(
            sdb.run("SELECT created_at FROM source WHERE source_id = $sid;", {"sid": source_id})
        )
        self.assertEqual(
            sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=source_id,
                    doc_slug=doc_slug,
                    owner_id=self.owner_a,
                    version=1,
                    anchors=[{"quote": "old quote"}],
                )
            ),
            1,
        )
        retry_anchor_rows = sdb.first_result(
            sdb.run(
                "SELECT anchor_id, created_at FROM anchor WHERE owner_id = $owner_id AND doc_slug = $doc_slug;",
                {"owner_id": self.owner_a, "doc_slug": doc_slug},
            )
        )
        self.assertEqual(retry_anchor_rows, initial_anchor_rows)
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/doc.pdf",
                sha256="def456",
                version=2,
            )
        )
        updated_source_rows = sdb.first_result(
            sdb.run("SELECT created_at FROM source WHERE source_id = $sid;", {"sid": source_id})
        )
        self.assertEqual(updated_source_rows, initial_source_rows)
        self.assertEqual(
            sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=source_id,
                    doc_slug=doc_slug,
                    owner_id=self.owner_a,
                    version=2,
                    anchors=[{"quote": "new quote"}],
                )
            ),
            1,
        )
        self.assertEqual(
            sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=source_id,
                    doc_slug=doc_slug,
                    owner_id=self.owner_a,
                    version=1,
                    anchors=[{"quote": "stale retry"}],
                )
            ),
            0,
        )
        rows = sdb.first_result(
            sdb.run(
                "SELECT version, status FROM anchor WHERE owner_id = $owner_id AND doc_slug = $doc_slug ORDER BY version ASC;",
                {"owner_id": self.owner_a, "doc_slug": doc_slug},
            )
        )
        self.assertEqual([(row["version"], row["status"]) for row in rows], [(1, "superseded"), (2, "active")])

    def test_reingest_supersession_downgrades_verified_crystal_despite_surviving_anchor_id(self) -> None:
        """End-to-end through real SurrealQL: a v2 re-ingest must downgrade
        verified crystals grounded on the v1 extraction — mirroring the
        deletion cascade's invariant — even when the new batch reuses the same
        model-supplied anchor id and that row ends the transaction active at
        v2. Verification is bound to the superseded extraction, not the id."""
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        resolved_anchor = f"{source_id}:anc-shared"
        crystal_id = f"cry-{uuid.uuid4().hex[:8]}"
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/doc.pdf",
                sha256="sha-v1",
                version=1,
            )
        )
        self.assertEqual(
            sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=source_id,
                    doc_slug=doc_slug,
                    owner_id=self.owner_a,
                    version=1,
                    anchors=[{"anchor_id": "anc-shared", "quote": "v1 wording"}],
                )
            ),
            1,
        )
        crystal = sdb.create_crystal_with_provenance(
            sdb.CrystalGrounding(
                crystal_id=crystal_id,
                owner_id=self.owner_a,
                doc_slug=doc_slug,
                title="Grounded",
                summary="Cites the v1 anchor",
                anchor_ids=[resolved_anchor],
                status="verified",
            )
        )
        self.assertEqual(crystal["status"], "verified")

        # Re-ingest at v2: the batch reuses the same model-supplied anchor id,
        # so the row flips back to active inside the very transaction that must
        # downgrade the crystal.
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/doc.pdf",
                sha256="sha-v2",
                version=2,
            )
        )
        self.assertEqual(
            sdb.create_anchors_with_provenance(
                sdb.AnchorBatchWrite(
                    source_id=source_id,
                    doc_slug=doc_slug,
                    owner_id=self.owner_a,
                    version=2,
                    anchors=[{"anchor_id": "anc-shared", "quote": "v2 reworded"}],
                )
            ),
            1,
        )
        anchor_rows = sdb.first_result(
            sdb.run("SELECT version, status FROM anchor WHERE anchor_id = $aid;", {"aid": resolved_anchor})
        )
        self.assertEqual([(row["version"], row["status"]) for row in anchor_rows], [(2, "active")])
        crystal_rows = sdb.first_result(
            sdb.run("SELECT status FROM crystal WHERE crystal_id = $cid;", {"cid": crystal_id})
        )
        self.assertEqual(crystal_rows[0]["status"], "draft")
        # The sharpest evidence for why the downgrade is load-bearing: because
        # the anchor id survived into v2, the evidence join still resolves it as
        # ACTIVE — the join alone cannot express that the extraction the crystal
        # was verified against is gone. Only the status downgrade carries the
        # invariant, keeping the crystal out of verified-only consumers.
        enriched = sdb.list_crystals_with_anchors(self.owner_a, status="draft")
        mine = [c for c in enriched if c.get("crystal_id") == crystal_id]
        self.assertEqual(len(mine), 1)
        self.assertEqual(len(mine[0].get("anchors") or []), 1)
        self.assertEqual(mine[0]["anchors"][0].get("version"), 2)
        self.assertEqual(mine[0].get("superseded_anchor_count"), 0)
        verified_listing = sdb.list_crystals_for_user(self.owner_a, status="verified")
        self.assertNotIn(crystal_id, [str(c.get("crystal_id") or "") for c in verified_listing])

    def test_crystal_provenance_verified_requires_owned_anchor(self) -> None:
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        owned_anchor = f"anc-{uuid.uuid4().hex[:8]}"
        foreign_anchor = f"anc-{uuid.uuid4().hex[:8]}"
        self._create_source(source_id, self.owner_a)
        second_owned_anchor = f"anc-{uuid.uuid4().hex[:8]}"
        self._create_anchor(owned_anchor, source_id, self.owner_a)
        self._create_anchor(second_owned_anchor, source_id, self.owner_a)
        self._create_anchor(foreign_anchor, source_id, self.owner_b)

        # Verified status with no owned anchors must degrade to draft.
        draft_crystal = sdb.create_crystal_with_provenance(
            sdb.CrystalGrounding(
                crystal_id=f"cry-{uuid.uuid4().hex[:8]}",
                owner_id=self.owner_a,
                doc_slug="doc-1",
                title="Unanchored",
                summary="No anchors",
                anchor_ids=[],
                status="verified",
            )
        )
        self.assertEqual(draft_crystal["status"], "draft")
        self.assertEqual(draft_crystal.get("anchor_ids"), [])

        # Owned + foreign anchors: only the owned one may be linked.
        crystal_id = f"cry-{uuid.uuid4().hex[:8]}"
        crystal = sdb.create_crystal_with_provenance(
            sdb.CrystalGrounding(
                crystal_id=crystal_id,
                owner_id=self.owner_a,
                doc_slug="doc-1",
                title="Anchored",
                summary="Has anchors",
                anchor_ids=[owned_anchor, foreign_anchor],
                status="verified",
            )
        )
        self.assertEqual(crystal["status"], "verified")
        self.assertEqual(crystal.get("anchor_ids"), [owned_anchor])
        edges = sdb.first_result(
            sdb.run(
                "SELECT out AS target FROM grounded_in WHERE in = type::record('crystal', $cid);",
                {"cid": crystal_id},
            )
        )
        linked_ids = [
            (raw.split("⟨")[-1].rstrip("⟩") if "⟨" in (raw := str(e["target"])) else raw.rsplit(":", 1)[-1])
            for e in edges
        ]
        self.assertEqual(linked_ids, [owned_anchor])

        # An owned citation that has gone superseded is stale evidence: partial
        # active grounding must not wear the verified label (A4), while the
        # foreign-anchor filtering above stays silent by contract. Cite BOTH
        # owned anchors and supersede only one — with one active anchor
        # remaining, the zero-active rule alone would pass this crystal as
        # verified; only the completeness comparison catches the partial gap.
        sdb.run(
            "UPDATE anchor SET status = 'superseded' WHERE anchor_id = $aid;",
            {"aid": owned_anchor},
        )
        stale_crystal = sdb.create_crystal_with_provenance(
            sdb.CrystalGrounding(
                crystal_id=f"cry-{uuid.uuid4().hex[:8]}",
                owner_id=self.owner_a,
                doc_slug="doc-1",
                title="Stale grounding",
                summary="Cites a superseded anchor alongside an active one",
                anchor_ids=[owned_anchor, second_owned_anchor],
                status="verified",
            )
        )
        self.assertEqual(stale_crystal["status"], "draft")
        # And the control: the same pair while both are active verifies cleanly.
        sdb.run(
            "UPDATE anchor SET status = 'active' WHERE anchor_id = $aid;",
            {"aid": owned_anchor},
        )
        complete_crystal = sdb.create_crystal_with_provenance(
            sdb.CrystalGrounding(
                crystal_id=f"cry-{uuid.uuid4().hex[:8]}",
                owner_id=self.owner_a,
                doc_slug="doc-1",
                title="Complete grounding",
                summary="Cites two active owned anchors",
                anchor_ids=[owned_anchor, second_owned_anchor],
                status="verified",
            )
        )
        self.assertEqual(complete_crystal["status"], "verified")

        crystal_before_retry = sdb.first_result(
            sdb.run("SELECT created_at FROM crystal WHERE crystal_id = $cid;", {"cid": crystal_id})
        )
        retried_crystal = sdb.create_crystal_with_provenance(
            sdb.CrystalGrounding(
                crystal_id=crystal_id,
                owner_id=self.owner_a,
                doc_slug="doc-1",
                title="Anchored",
                summary="Has anchors after retry",
                anchor_ids=[owned_anchor, foreign_anchor],
                status="verified",
            )
        )
        self.assertEqual(retried_crystal["status"], "verified")
        crystal_after_retry = sdb.first_result(
            sdb.run("SELECT created_at FROM crystal WHERE crystal_id = $cid;", {"cid": crystal_id})
        )
        self.assertEqual(crystal_after_retry, crystal_before_retry)
        retry_edges = sdb.first_result(
            sdb.run(
                "SELECT out AS target FROM grounded_in WHERE in = type::record('crystal', $cid);",
                {"cid": crystal_id},
            )
        )
        self.assertEqual(len(retry_edges), 1)

        with self.assertRaises(RuntimeError):
            sdb.create_crystal_with_provenance(
                sdb.CrystalGrounding(
                    crystal_id=crystal_id,
                    owner_id=self.owner_b,
                    doc_slug="doc-1",
                    title="Hijack",
                    summary="Cross-owner crystal id reuse must fail.",
                    anchor_ids=[],
                    status="verified",
                )
            )
        owner_rows = sdb.first_result(
            sdb.run("SELECT owner_id, status FROM crystal WHERE crystal_id = $cid;", {"cid": crystal_id})
        )
        self.assertEqual(owner_rows[0]["owner_id"], self.owner_a)
        self.assertEqual(owner_rows[0]["status"], "verified")

    def test_purge_tombstone_suppresses_equal_generation_upsert(self) -> None:
        """OA-2 regression pin (live SQL leg): once a source is purge-tombstoned,
        an equal-or-older generation upsert must return the tombstone unchanged —
        no reactivation, no version allocation — because GCS generations never
        recur and the delivery can never be evidence of a live object. Only a
        strictly newer generation may reactivate."""
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        sha = f"sha-{uuid.uuid4().hex[:12]}"

        def make_upsert(generation: int) -> sdb.SourceUpsert:
            return sdb.SourceUpsert(
                source_id=source_id,
                doc_slug="doc-purge",
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/purge.pdf",
                sha256=sha,
                gcs_generation=generation,
            )

        sdb.upsert_source(make_upsert(100))
        seeded = sdb.first_result(sdb.run("SELECT version FROM source WHERE source_id = $s;", {"s": source_id}))
        version_at_seed = seeded[0]["version"]

        # The reconciliation sweep tombstones the purged source.
        sdb.tombstone_source(self.owner_a, source_id)
        tombstoned = sdb.first_result(
            sdb.run("SELECT gcs_status, gcs_uri, version, status FROM source WHERE source_id = $s;", {"s": source_id})
        )
        self.assertEqual(tombstoned[0]["gcs_status"], "purged")

        # Equal-generation racing upsert: the tombstone must win.
        saved = sdb.upsert_source(make_upsert(100))
        self.assertEqual(saved.get("gcs_status"), "purged")
        after = sdb.first_result(
            sdb.run("SELECT gcs_status, gcs_uri, version, status FROM source WHERE source_id = $s;", {"s": source_id})
        )
        self.assertEqual(after[0]["gcs_status"], "purged", "equal-generation upsert reactivated the purge tombstone")
        self.assertEqual(after[0]["gcs_uri"], "", "racing upsert restored the purged object URI")
        self.assertEqual(after[0]["version"], version_at_seed, "racing upsert allocated a fresh version")

        # Strictly newer generation reactivates — the non-destructive escape hatch.
        sdb.upsert_source(make_upsert(101))
        reactivated = sdb.first_result(
            sdb.run("SELECT gcs_status, version FROM source WHERE source_id = $s;", {"s": source_id})
        )
        self.assertEqual(reactivated[0]["gcs_status"], "active")
        self.assertGreater(reactivated[0]["version"], version_at_seed)

    def test_anchor_batch_rejected_over_purge_tombstone(self) -> None:
        """OA-2 W2 pin: a purge tombstone keeps status='active' and holds its
        version, so without the gcs_status gate predicate a batch racing the
        purge would write fresh active anchors over a dead object."""
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        sha = f"sha-{uuid.uuid4().hex[:12]}"
        upsert = sdb.SourceUpsert(
            source_id=source_id,
            doc_slug="doc-pgate",
            owner_id=self.owner_a,
            title="Doc",
            mime_type="application/pdf",
            gcs_uri="gs://bucket/pgate.pdf",
            sha256=sha,
            gcs_generation=100,
        )
        sdb.upsert_source(upsert)
        row = sdb.first_result(sdb.run("SELECT version FROM source WHERE source_id = $s;", {"s": source_id}))
        ver = row[0]["version"]

        def batch() -> sdb.AnchorBatchWrite:
            return sdb.AnchorBatchWrite(
                source_id=source_id,
                doc_slug="doc-pgate",
                owner_id=self.owner_a,
                version=ver,
                anchors=[{"quote": "evidence"}],
            )

        # Baseline: a batch for the active source is accepted.
        accepted = sdb.create_anchors_with_provenance(batch())
        self.assertEqual(accepted, 1)
        sdb.run("DELETE FROM anchor WHERE source_id = $s;", {"s": source_id})

        # After the purge tombstone, the same batch must be rejected.
        sdb.tombstone_source(self.owner_a, source_id)
        rejected = sdb.create_anchors_with_provenance(batch())
        self.assertEqual(rejected, 0, "anchor batch wrote active evidence over a purge tombstone")

    def test_equal_generation_replay_preserves_deletion_tombstone(self) -> None:
        """CodeRabbit major (valid): an Eventarc redelivery that finishes
        extraction before deletion but upserts afterward must not resurrect
        the deletion tombstone — the row stays superseded and the version is
        not reused for active evidence."""
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        sha = f"sha-{uuid.uuid4().hex[:12]}"

        def make_upsert(generation: int) -> sdb.SourceUpsert:
            return sdb.SourceUpsert(
                source_id=source_id,
                doc_slug="doc-tomb",
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/tomb.pdf",
                sha256=sha,
                gcs_generation=generation,
            )

        sdb.upsert_source(make_upsert(100))

        # Deletion tombstones the lineage.
        tomb_doc_uuid = f"doc-{uuid.uuid4().hex[:8]}"
        self._insert(
            "documents",
            {
                "doc_uuid": tomb_doc_uuid,
                "uploaded_by_id": self.owner_a,
                "file": f"uploads/{tomb_doc_uuid}.pdf",
                "original_filename": "tomb.pdf",
                "file_hash": sha,
                "status": "COMPLETED",
            },
        )
        sdb.delete_document(tomb_doc_uuid)
        tombstoned = sdb.first_result(
            sdb.run("SELECT status, version FROM source WHERE source_id = $s;", {"s": source_id})
        )
        self.assertEqual(tombstoned[0]["status"], "superseded")
        version_at_delete = tombstoned[0]["version"]

        # Equal-generation replay: the tombstone must win.
        sdb.upsert_source(make_upsert(100))
        after_replay = sdb.first_result(
            sdb.run("SELECT status, version FROM source WHERE source_id = $s;", {"s": source_id})
        )
        self.assertEqual(after_replay[0]["status"], "superseded")
        self.assertEqual(after_replay[0]["version"], version_at_delete)

        # A genuinely newer generation reactivates with a fresh version.
        sdb.upsert_source(make_upsert(101))
        after_new = sdb.first_result(
            sdb.run("SELECT status, version FROM source WHERE source_id = $s;", {"s": source_id})
        )
        self.assertEqual(after_new[0]["status"], "active")
        self.assertGreater(after_new[0]["version"], version_at_delete)

    def test_document_deletion_cascades_to_provenance_rows(self) -> None:
        """A1: deleting a document must supersede its lineage anchors and the
        source row, and downgrade verified crystals whose grounding went
        incomplete — while never touching another tenant's identical-content
        lineage."""
        shared_sha = f"sha-{uuid.uuid4().hex[:12]}"
        doc_uuid = f"doc-{uuid.uuid4().hex[:8]}"
        src_a = f"src-{uuid.uuid4().hex[:8]}"
        src_b = f"src-{uuid.uuid4().hex[:8]}"
        anc_a = f"anc-{uuid.uuid4().hex[:8]}"
        anc_b = f"anc-{uuid.uuid4().hex[:8]}"

        # Owner A lineage with a document row keyed by the same content hash.
        self._insert(
            "source",
            {"source_id": src_a, "doc_slug": f"doc-{src_a}", "owner_id": self.owner_a, "sha256": shared_sha},
        )
        self._insert(
            "anchor",
            {
                "anchor_id": anc_a,
                "source_id": src_a,
                "doc_slug": f"doc-{src_a}",
                "owner_id": self.owner_a,
                "quote": "cascade quote A",
            },
        )
        # Owner B lineage for identical bytes — tenant isolation control.
        self._insert(
            "source",
            {"source_id": src_b, "doc_slug": f"doc-{src_b}", "owner_id": self.owner_b, "sha256": shared_sha},
        )
        self._insert(
            "anchor",
            {
                "anchor_id": anc_b,
                "source_id": src_b,
                "doc_slug": f"doc-{src_b}",
                "owner_id": self.owner_b,
                "quote": "cascade quote B",
            },
        )
        crystal = sdb.create_crystal_with_provenance(
            sdb.CrystalGrounding(
                crystal_id=f"cry-{uuid.uuid4().hex[:8]}",
                owner_id=self.owner_a,
                doc_slug=f"doc-{src_a}",
                title="Cascade target",
                summary="Grounded in the lineage being deleted",
                anchor_ids=[anc_a],
                status="verified",
            )
        )
        self.assertEqual(crystal["status"], "verified")

        self._insert(
            "documents",
            {
                "doc_uuid": doc_uuid,
                "uploaded_by_id": self.owner_a,
                "file": f"uploads/{doc_uuid}.pdf",
                "original_filename": "cascade.pdf",
                "file_hash": shared_sha,
                "status": "COMPLETED",
                "document_type": "PDF",
            },
        )

        sdb.delete_document(doc_uuid)

        anchor_a_rows = sdb.first_result(sdb.run("SELECT status FROM anchor WHERE anchor_id = $aid;", {"aid": anc_a}))
        self.assertEqual(anchor_a_rows[0]["status"], "superseded")
        source_a_rows = sdb.first_result(sdb.run("SELECT status FROM source WHERE source_id = $sid;", {"sid": src_a}))
        self.assertEqual(source_a_rows[0]["status"], "superseded")
        crystal_rows = sdb.first_result(
            sdb.run("SELECT status FROM crystal WHERE crystal_id = $cid;", {"cid": crystal["crystal_id"]})
        )
        self.assertEqual(crystal_rows[0]["status"], "draft")

        # Tenant isolation: identical bytes under another owner are untouched.
        anchor_b_rows = sdb.first_result(sdb.run("SELECT status FROM anchor WHERE anchor_id = $aid;", {"aid": anc_b}))
        self.assertEqual(anchor_b_rows[0]["status"], "active")
        source_b_rows = sdb.first_result(sdb.run("SELECT status FROM source WHERE source_id = $sid;", {"sid": src_b}))
        self.assertEqual(source_b_rows[0]["status"], "active")

    def test_document_deletion_cascade_is_noop_without_file_hash(self) -> None:
        """A hashless document row must never widen the join to other lineages."""
        doc_uuid = f"doc-{uuid.uuid4().hex[:8]}"
        src_a = f"src-{uuid.uuid4().hex[:8]}"
        anc_a = f"anc-{uuid.uuid4().hex[:8]}"
        self._insert(
            "source",
            {"source_id": src_a, "doc_slug": f"doc-{src_a}", "owner_id": self.owner_a, "sha256": ""},
        )
        self._insert(
            "anchor",
            {
                "anchor_id": anc_a,
                "source_id": src_a,
                "doc_slug": f"doc-{src_a}",
                "owner_id": self.owner_a,
                "quote": "hashless guard quote",
            },
        )
        self._insert(
            "documents",
            {
                "doc_uuid": doc_uuid,
                "uploaded_by_id": self.owner_a,
                "file": f"uploads/{doc_uuid}.pdf",
                "original_filename": "hashless.pdf",
                "file_hash": "",
                "status": "COMPLETED",
                "document_type": "PDF",
            },
        )

        sdb.delete_document(doc_uuid)

        anchor_rows = sdb.first_result(sdb.run("SELECT status FROM anchor WHERE anchor_id = $aid;", {"aid": anc_a}))
        self.assertEqual(anchor_rows[0]["status"], "active")

    def test_memory_backfill_live_adopts_stale_vector_and_reembeds(self) -> None:
        """Live-engine pin for the memory rotation lane: a row stamped by a
        retired model must be adopted (vector cleared, pending marked) and then
        re-embedded with the marker cleared — all through real SurrealQL
        against the widened option<array<float>> schema. A same-pass fresh
        UPSERT of the same deterministic row must clear the marker rather than
        leave it stale."""
        import hashlib as _hl
        from unittest.mock import patch as _patch

        from extractor.tasks import tasks_maintenance

        mem_key = _hl.sha256(b"user-live\x00adopt me").hexdigest()
        # Stale-generation row: has a vector, stamped by a retired model, and
        # no embedding_pending field at all (pre-marker-era shape).
        sdb.check_surreal_error(
            sdb.run(
                "CREATE type::record('user_memories', $k) CONTENT { "
                "user_id: 'user-live', memory_text: 'adopt me', embedding: $emb, "
                "embedding_model: 'retired-model', category: 'general', confidence: 1.0, "
                "created_at: time::now(), last_accessed_at: time::now(), "
                "expires_at: time::now() + 30d };",
                {"k": mem_key, "emb": [0.2] * 768},
            )
        )

        with (
            _patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.3] * 768),
            _patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
        ):
            count = tasks_maintenance.backfill_pending_memory_embeddings()

        self.assertEqual(count, 1)
        # Record ids never compare equal to plain strings in SurrealQL — the
        # lookup must go through type::record, exactly like the write path.
        rows = sdb.first_result(
            sdb.run(
                "SELECT embedding, embedding_model, embedding_pending FROM user_memories"
                " WHERE id = type::record('user_memories', $k);",
                {"k": mem_key},
            )
        )
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["embedding_pending"])
        self.assertNotEqual(rows[0]["embedding_model"], "retired-model")
        self.assertTrue(rows[0]["embedding_model"])
        self.assertIsNotNone(rows[0].get("embedding"))
        self.assertEqual(len(rows[0]["embedding"]), 768)

    def test_memory_upsert_live_clears_stale_pending_marker(self) -> None:
        """Re-stating an adoption-cleared memory hits the same deterministic
        record id: the UPSERT must write the fresh vector AND clear the marker
        atomically — a stale true on a vector-bearing row is permanent drift."""
        import hashlib as _hl

        from extractor.surreal import surreal_memory

        mem_key = _hl.sha256(b"user-live\x00restated memory").hexdigest()
        sdb.check_surreal_error(
            sdb.run(
                "CREATE type::record('user_memories', $k) CONTENT { "
                "user_id: 'user-live', memory_text: 'restated memory', embedding: NONE, "
                "embedding_model: '', embedding_pending: true, category: 'general', confidence: 1.0, "
                "created_at: time::now(), last_accessed_at: time::now(), "
                "expires_at: time::now() + 30d };",
                {"k": mem_key},
            )
        )

        surreal_memory.add_user_memory("user-live", "restated memory", [0.4] * 768)

        rows = sdb.first_result(
            sdb.run(
                "SELECT embedding, embedding_pending FROM user_memories WHERE id = type::record('user_memories', $k);",
                {"k": mem_key},
            )
        )
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["embedding_pending"])
        self.assertIsNotNone(rows[0].get("embedding"))
        self.assertEqual(len(rows[0]["embedding"]), 768)

    def test_backfill_sweep_live_clears_dead_rows_and_embeds_valid(self) -> None:
        """Live-engine pin for the sweep: dead (whitespace-quote) rows must be
        resolved without an embedding write, valid rows must embed and clear —
        the deterministic created_at ordering would otherwise starve the batch."""
        from unittest.mock import patch as _patch

        from extractor.tasks import tasks_maintenance

        dead_id = f"anc-dead-{uuid.uuid4().hex[:8]}"
        valid_id = f"anc-ok-{uuid.uuid4().hex[:8]}"
        for anchor_id, quote in ((dead_id, "   "), (valid_id, "genuine fact")):
            self._insert(
                "anchor",
                {
                    "anchor_id": anchor_id,
                    "source_id": f"src-{uuid.uuid4().hex[:6]}",
                    "owner_id": self.owner_a,
                    "doc_slug": f"doc-{uuid.uuid4().hex[:6]}",
                    "quote": quote,
                    "status": "active",
                    "embedding_pending": True,
                },
            )

        with (
            _patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
            _patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
        ):
            count = tasks_maintenance.backfill_pending_anchor_embeddings()

        rows = {
            r["anchor_id"]: r
            for r in sdb.first_result(
                sdb.run(
                    "SELECT anchor_id, embedding_pending, embedding FROM anchor WHERE anchor_id IN [$d, $v];",
                    {"d": dead_id, "v": valid_id},
                )
            )
        }
        self.assertFalse(rows[dead_id]["embedding_pending"])
        self.assertIsNone(rows[dead_id].get("embedding"))
        self.assertFalse(rows[valid_id]["embedding_pending"])
        self.assertIsNotNone(rows[valid_id].get("embedding"))
        self.assertEqual(count, 1)

    def test_backfill_sweep_live_adopts_pre_marker_rows(self) -> None:
        """Legacy rows written before the pending marker existed carry no
        embedding_pending field at all (schemafull defaults materialize at
        write time only) — the `= true` batch scan cannot see them. The sweep
        must adopt them into the marker universe or they stay vector-invisible
        forever despite the hourly healing cadence."""
        from unittest.mock import patch as _patch

        from extractor.tasks import tasks_maintenance

        legacy_id = f"anc-legacy-{uuid.uuid4().hex[:8]}"
        # Reproduce the exact production timeline: the field type rejects
        # NONE writes, so the only honest legacy shape comes from creating
        # the row while the field definition does not exist, then re-adding
        # the definition — which never retro-materializes (engine-probed).
        try:
            sdb.check_surreal_error(sdb.run("REMOVE FIELD embedding_pending ON anchor;"))
            sdb.check_surreal_error(
                sdb.run(
                    "CREATE anchor CONTENT $c;",
                    {
                        "c": {
                            "anchor_id": legacy_id,
                            "source_id": f"src-leg-{uuid.uuid4().hex[:6]}",
                            "owner_id": self.owner_a,
                            "doc_slug": f"doc-leg-{uuid.uuid4().hex[:6]}",
                            "quote": "legacy fact",
                            "status": "active",
                        }
                    },
                )
            )
        finally:
            sdb.run("DEFINE FIELD IF NOT EXISTS embedding_pending ON anchor TYPE bool DEFAULT false;")
        pre = sdb.first_result(sdb.run("SELECT embedding_pending FROM anchor WHERE anchor_id = $a;", {"a": legacy_id}))
        # Absent and NONE are one value in SurrealDB — reads surface the key
        # with a null value either way; the behavioral distinction is proven
        # by the adoption match below (engine-probed: '= NONE' never matches
        # the materialized default false).
        self.assertIsNone(pre[0].get("embedding_pending"))

        with (
            _patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
            _patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
        ):
            count = tasks_maintenance.backfill_pending_anchor_embeddings()

        rows = sdb.first_result(
            sdb.run(
                "SELECT anchor_id, embedding_pending, embedding FROM anchor WHERE anchor_id = $a;", {"a": legacy_id}
            )
        )
        self.assertFalse(rows[0]["embedding_pending"])
        self.assertIsNotNone(rows[0].get("embedding"))
        self.assertGreaterEqual(count, 1)

    def test_legacy_unstamped_row_survives_non_stamping_writes(self) -> None:
        """Production-incident regression pin (2026-12-20): embedding_model was
        first deployed as `TYPE string` — but SurrealDB validates the final row
        state on EVERY write, an absent field reads as NONE, and NONE is not a
        string, so any write not touching embedding_model (the cross-model
        adoption UPDATE, the pending-marker write, status flips) failed
        coercion on every pre-stamp row fleet-wide. Rows created under the full
        schema never reproduce this because CREATE materializes the "" default
        — the honest legacy shape requires creating the row while the field
        definition does not exist. Pin: a truly field-absent row must survive
        non-stamping writes under the shipped schema (option<string>)."""
        legacy_id = f"anc-nostamp-{uuid.uuid4().hex[:8]}"

        def adoption_write() -> None:
            # The exact production failing write shape: cross-model adoption —
            # clears the vector and marks pending without stamping the model.
            # One closure shared by the must-fail and must-succeed halves so
            # the shapes can never drift apart. Conflict-tolerant because the
            # pin discriminates coercion, not concurrency — the coercion
            # failure is permanent and surfaces through the retries.
            _run_conflict_tolerant(
                "UPDATE anchor SET embedding = NONE, embedding_pending = true"
                " WHERE status = 'active' AND embedding != NONE"
                " AND embedding_model != $current_model AND anchor_id = $a;",
                {"current_model": "gemini-embedding-001", "a": legacy_id},
            )

        try:
            _run_conflict_tolerant("REMOVE FIELD embedding_model ON anchor;")
            sdb.check_surreal_error(
                sdb.run(
                    "CREATE anchor CONTENT $c;",
                    {
                        "c": {
                            "anchor_id": legacy_id,
                            "source_id": f"src-ns-{uuid.uuid4().hex[:6]}",
                            "owner_id": self.owner_a,
                            "doc_slug": f"doc-ns-{uuid.uuid4().hex[:6]}",
                            "quote": "unstamped legacy fact",
                            "status": "active",
                            "embedding": [0.1] * 768,
                        }
                    },
                )
            )
            self.addCleanup(self._delete_anchor, legacy_id)
            # Recreate the deployed non-option definition — the exact fleet
            # state the shipped statement must heal. Under it the non-stamping
            # write must fail coercion on the honestly field-absent row,
            # byte-for-byte the production incident. The restoration in
            # finally then re-applies the shipped statement into a slot the
            # bad definition still occupies: `DEFINE FIELD IF NOT EXISTS`
            # would no-op there and the post-heal write below would keep
            # failing, so the pin discriminates the OVERWRITE axis as well as
            # the option-type axis.
            _run_conflict_tolerant('DEFINE FIELD OVERWRITE embedding_model ON anchor TYPE string DEFAULT "";')
            with self.assertRaises(RuntimeError):
                adoption_write()
        finally:
            # Restore the definition by re-applying the exact statement the
            # shipped schema.surql declares — the pin thereby validates the
            # PRODUCTION definition's behavior on legacy rows: a regression to
            # non-option `TYPE string` in the schema file makes the write below
            # fail coercion exactly as it did in production.
            schema_sql = SCHEMA_PATH.read_text()
            stmt = next(
                line
                for line in schema_sql.splitlines()
                if line.startswith("DEFINE FIELD") and "embedding_model" in line and " ON anchor " in line
            )
            sdb.check_surreal_error(sdb.run(stmt))
        pre = sdb.first_result(sdb.run("SELECT embedding_model FROM anchor WHERE anchor_id = $a;", {"a": legacy_id}))
        self.assertIsNone(pre[0].get("embedding_model"), "row must be honestly field-absent for this pin")

        # Post-heal: the identical write shape that failed coercion under
        # the deployed non-option definition must now succeed.
        adoption_write()
        rows = sdb.first_result(
            sdb.run(
                "SELECT embedding, embedding_pending, embedding_model FROM anchor WHERE anchor_id = $a;",
                {"a": legacy_id},
            )
        )
        self.assertIsNone(rows[0].get("embedding"))
        self.assertTrue(rows[0]["embedding_pending"])

    def test_legacy_pre_marker_row_survives_supersede_write(self) -> None:
        """Latent-defect regression pin: embedding_pending entered the schema
        one day after the first production anchors were written, so honestly
        field-absent rows exist in fleets and backups. Under non-option
        `TYPE bool` every write not assigning the marker — above all the
        supersede event's status flip — failed coercion on them, and because
        DEFINE EVENT executes in-transaction, the failure aborts the triggering
        CREATE: re-ingesting a document whose prior anchors are legacy-shaped
        is blocked outright. Pin: a truly embedding_pending-absent row must
        survive the supersede write shape under the shipped schema."""
        legacy_id = f"anc-premarker-{uuid.uuid4().hex[:8]}"

        def supersede_write() -> None:
            # The supersede event's write shape — a status flip assigning
            # neither marker nor model stamp, shared by both halves so the
            # shapes can never drift apart.
            sdb.check_surreal_error(
                sdb.run("UPDATE anchor SET status = 'superseded' WHERE anchor_id = $a;", {"a": legacy_id})
            )

        try:
            sdb.check_surreal_error(sdb.run("REMOVE FIELD embedding_pending ON anchor;"))
            sdb.check_surreal_error(
                sdb.run(
                    "CREATE anchor CONTENT $c;",
                    {
                        "c": {
                            "anchor_id": legacy_id,
                            "source_id": f"src-pm-{uuid.uuid4().hex[:6]}",
                            "owner_id": self.owner_a,
                            "doc_slug": f"doc-pm-{uuid.uuid4().hex[:6]}",
                            "quote": "pre-marker legacy fact",
                            "status": "active",
                            "embedding": [0.1] * 768,
                            "embedding_model": "gemini-embedding-001",
                        }
                    },
                )
            )
            self.addCleanup(self._delete_anchor, legacy_id)
            # Recreate the deployed non-option definition — the exact fleet
            # state the shipped statement must heal — and assert the supersede
            # write fails coercion under it. The restoration in finally must
            # replace the occupied bad definition: an `IF NOT EXISTS`
            # regression would no-op and the post-heal write would keep
            # failing, so the pin discriminates both axes.
            sdb.check_surreal_error(
                sdb.run("DEFINE FIELD OVERWRITE embedding_pending ON anchor TYPE bool DEFAULT false;")
            )
            with self.assertRaises(RuntimeError):
                supersede_write()
        finally:
            schema_sql = SCHEMA_PATH.read_text()
            stmt = next(
                line
                for line in schema_sql.splitlines()
                if line.startswith("DEFINE FIELD") and "embedding_pending" in line and " ON anchor " in line
            )
            sdb.check_surreal_error(sdb.run(stmt))
        pre = sdb.first_result(sdb.run("SELECT embedding_pending FROM anchor WHERE anchor_id = $a;", {"a": legacy_id}))
        self.assertIsNone(pre[0].get("embedding_pending"), "row must be honestly field-absent for this pin")

        # Post-heal: the identical supersede shape that failed coercion under
        # the deployed non-option definition must now succeed.
        supersede_write()
        rows = sdb.first_result(sdb.run("SELECT status FROM anchor WHERE anchor_id = $a;", {"a": legacy_id}))
        self.assertEqual(rows[0]["status"], "superseded")

    def test_chunk_embed_backfill_live_repairs_sentinel_and_fences_cas(self) -> None:
        """P2-5 live pin: a NULL-sentinel chunk on a quiescent document is
        re-embedded in place with the current model stamp; the embedding=NONE
        compare-and-swap must no-op on the second pass so a concurrent
        recreation can never be overwritten by stale sweep output."""
        from unittest.mock import patch as _patch

        from extractor.tasks import tasks_maintenance

        doc_uuid = str(uuid.uuid4())
        self._insert(
            "documents",
            {
                "doc_uuid": doc_uuid,
                "uploaded_by_id": self.owner_a,
                "file": f"uploads/{doc_uuid}.pdf",
                "original_filename": "sweep.pdf",
                "file_hash": uuid.uuid4().hex,
                "status": "COMPLETED",
                "pending_operation": "",
            },
        )
        sdb.run(
            "CREATE chunks SET doc_uuid = $d, chunk_index = 0, content = 'sentinel content',"
            " token_count = 3, embedding = NONE, embedding_model = '';",
            {"d": doc_uuid},
        )
        sdb.run(
            "CREATE chunks SET doc_uuid = $d, chunk_index = 1, content = '',"
            " token_count = 0, embedding = NONE, embedding_model = '';",
            {"d": doc_uuid},
        )

        with (
            _patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
            _patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
        ):
            count = tasks_maintenance.backfill_null_chunk_embeddings()

        self.assertEqual(count, 1)
        rows = sdb.first_result(
            sdb.run(
                "SELECT chunk_index, embedding, embedding_model FROM chunks WHERE doc_uuid = $d ORDER BY chunk_index ASC;",
                {"d": doc_uuid},
            )
        )
        self.assertIsNotNone(rows[0].get("embedding"))
        self.assertNotEqual(rows[0].get("embedding_model"), "")
        # Empty-content rows are never selected — no starvation, no wasted spend.
        self.assertIsNone(rows[1].get("embedding"))

        # Second pass: nothing left to repair — the CAS leaves no retry churn.
        with (
            _patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
            _patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
        ):
            count2 = tasks_maintenance.backfill_null_chunk_embeddings()
        self.assertEqual(count2, 0)

        # Active-pipeline fence: a re-embed marker must skip the document.
        sdb.run(
            "UPDATE documents SET pending_operation = 'reembed' WHERE doc_uuid = $d;",
            {"d": doc_uuid},
        )
        sdb.run(
            "CREATE chunks SET doc_uuid = $d, chunk_index = 2, content = 'racy content',"
            " token_count = 2, embedding = NONE, embedding_model = '';",
            {"d": doc_uuid},
        )
        with (
            _patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.2] * 768) as embed_mock,
            _patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
        ):
            count3 = tasks_maintenance.backfill_null_chunk_embeddings()
        self.assertEqual(count3, 0)
        embed_mock.assert_not_called()

    def test_attempt_create_increments_fsrs_reps_once_and_rating_update_does_not(self) -> None:
        item_id = f"item-{uuid.uuid4().hex[:8]}"
        session_id = f"sess-{uuid.uuid4().hex[:8]}"
        self._insert(
            "exam_item",
            {
                "item_id": item_id,
                "owner_id": self.owner_a,
                "stem": "2+2?",
                "correct_answer": "4",
            },
        )
        self.assertTrue(
            sdb.record_attempt(
                sdb.ExamAttempt(
                    attempt_id=f"att-{uuid.uuid4().hex[:8]}",
                    session_id=session_id,
                    item_id=item_id,
                    owner_id=self.owner_a,
                    is_correct=True,
                    rating=3,
                )
            )
        )
        rows = sdb.first_result(sdb.run("SELECT fsrs_reps FROM exam_item WHERE item_id = $iid;", {"iid": item_id}))
        self.assertEqual(rows[0]["fsrs_reps"], 1)
        self.assertTrue(
            sdb.update_attempt_rating(session_id=session_id, item_id=item_id, owner_id=self.owner_a, rating=4)
        )
        rows = sdb.first_result(sdb.run("SELECT fsrs_reps FROM exam_item WHERE item_id = $iid;", {"iid": item_id}))
        self.assertEqual(rows[0]["fsrs_reps"], 1)

    def test_legacy_attempt_update_replay_does_not_compound_stability(self) -> None:
        """Attempts written without pre_* baselines (legacy rows, seeds, direct
        imports) must be no-ops on UPDATE replay: the fallback read of the
        item's already-rescheduled state would compound stability each time."""
        item_id = f"item-{uuid.uuid4().hex[:8]}"
        session_id = f"sess-{uuid.uuid4().hex[:8]}"
        self._insert(
            "exam_item",
            {
                "item_id": item_id,
                "owner_id": self.owner_a,
                "stem": "2+2?",
                "correct_answer": "4",
                "fsrs_stability": 7.5,
                "fsrs_difficulty": 4.0,
            },
        )
        # Legacy-shaped attempt: no pre_stability / pre_difficulty fields.
        self._insert(
            "attempt",
            {
                "attempt_id": f"att-{uuid.uuid4().hex[:8]}",
                "session_id": session_id,
                "item_id": item_id,
                "owner_id": self.owner_a,
                "is_correct": True,
                "rating": 3,
            },
        )
        before = sdb.first_result(
            sdb.run("SELECT fsrs_stability, fsrs_difficulty FROM exam_item WHERE item_id = $iid;", {"iid": item_id})
        )[0]
        self.assertTrue(
            sdb.update_attempt_rating(session_id=session_id, item_id=item_id, owner_id=self.owner_a, rating=4)
        )
        after = sdb.first_result(
            sdb.run("SELECT fsrs_stability, fsrs_difficulty FROM exam_item WHERE item_id = $iid;", {"iid": item_id})
        )[0]
        self.assertEqual(before["fsrs_stability"], after["fsrs_stability"])
        self.assertEqual(before["fsrs_difficulty"], after["fsrs_difficulty"])

    def test_update_attempt_rating_owner_fencing(self) -> None:
        item_id = f"item-{uuid.uuid4().hex[:8]}"
        session_id = f"sess-{uuid.uuid4().hex[:8]}"
        attempt_id = f"att-{uuid.uuid4().hex[:8]}"
        self._insert(
            "exam_item",
            {
                "item_id": item_id,
                "owner_id": self.owner_a,
                "stem": "2+2?",
                "correct_answer": "4",
            },
        )
        self._insert(
            "attempt",
            {
                "attempt_id": attempt_id,
                "session_id": session_id,
                "item_id": item_id,
                "owner_id": self.owner_a,
                "is_correct": True,
                "rating": 3,
            },
        )
        self.assertFalse(
            sdb.update_attempt_rating(session_id=session_id, item_id=item_id, owner_id=self.owner_b, rating=4)
        )
        self.assertTrue(
            sdb.update_attempt_rating(session_id=session_id, item_id=item_id, owner_id=self.owner_a, rating=4)
        )
        rows = sdb.first_result(sdb.run("SELECT rating FROM attempt WHERE attempt_id = $aid;", {"aid": attempt_id}))
        self.assertEqual(rows[0]["rating"], 4)

    def test_attempt_rating_update_requires_latest_attempt(self) -> None:
        item_id = f"item-{uuid.uuid4().hex[:8]}"
        old_session = f"sess-old-{uuid.uuid4().hex[:8]}"
        new_session = f"sess-new-{uuid.uuid4().hex[:8]}"
        self._insert(
            "exam_item",
            {
                "item_id": item_id,
                "owner_id": self.owner_a,
                "stem": "2+2?",
                "correct_answer": "4",
            },
        )
        for session_id, rating in ((old_session, 4), (new_session, 3)):
            self.assertTrue(
                sdb.record_attempt(
                    sdb.ExamAttempt(
                        attempt_id=f"att-{uuid.uuid4().hex[:8]}",
                        session_id=session_id,
                        item_id=item_id,
                        owner_id=self.owner_a,
                        is_correct=True,
                        rating=rating,
                    )
                )
            )
        before = sdb.first_result(
            sdb.run("SELECT fsrs_stability, fsrs_reps FROM exam_item WHERE item_id = $iid;", {"iid": item_id})
        )[0]
        self.assertIsNone(
            sdb.update_attempt_rating(session_id=old_session, item_id=item_id, owner_id=self.owner_a, rating=1)
        )
        after_failed = sdb.first_result(
            sdb.run("SELECT fsrs_stability, fsrs_reps FROM exam_item WHERE item_id = $iid;", {"iid": item_id})
        )[0]
        self.assertEqual(after_failed, before)
        updated = sdb.update_attempt_rating(session_id=new_session, item_id=item_id, owner_id=self.owner_a, rating=4)
        assert updated is not None, "latest attempt rating update should succeed"
        self.assertEqual(updated["rating"], 4)
        rows = sdb.first_result(sdb.run("SELECT fsrs_reps FROM exam_item WHERE item_id = $iid;", {"iid": item_id}))
        self.assertEqual(rows[0]["fsrs_reps"], 2)

    def test_get_anchors_by_ids_tenant_isolation(self) -> None:
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        anchor_id = f"anc-{uuid.uuid4().hex[:8]}"
        self._create_source(source_id, self.owner_a)
        self._create_anchor(anchor_id, source_id, self.owner_a)
        self.assertEqual(surreal_exam.get_anchors_by_ids(self.owner_b, [anchor_id]), {})
        result = surreal_exam.get_anchors_by_ids(self.owner_a, [anchor_id])
        self.assertIn(anchor_id, result)
        self.assertEqual(result[anchor_id]["gcs_status"], "active")

    def test_path_keyed_refcounts_group_by_storage_path(self) -> None:
        """Dedup refcounting keys on `file` (the storage path), not file_hash:
        rows sharing a path pin the blob for each other while same-hash rows
        at other paths must not. The application can no longer create
        path-sharing rows itself — the P2-6 dedupe index rejects the
        same-owner same-hash clones that were the only producer — but the
        refcount invariant remains defensive depth against rows restored or
        repaired by operator surgery, so this fixture synthesises sharing
        with distinct hashes. other_tenant is genuinely foreign-owned: the
        index correctly permits same-hash rows across owners."""
        shared_path = f"uploads/{uuid.uuid4().hex[:8]}/shared.pdf"
        other_path = f"uploads/{uuid.uuid4().hex[:8]}/other.pdf"
        third_path = f"uploads/{uuid.uuid4().hex[:8]}/third.pdf"
        clone_a, clone_b, other_tenant, unrelated = (str(uuid.uuid4()) for _ in range(4))

        for doc_uuid, path, file_hash, owner in (
            (clone_a, shared_path, "hash-a", self.owner_a),
            (clone_b, shared_path, "hash-b", self.owner_a),
            (other_tenant, other_path, "hash-a", self.owner_b),
            (unrelated, third_path, "hash-c", self.owner_a),
        ):
            sdb.create_document(
                {
                    "doc_uuid": doc_uuid,
                    "file": path,
                    "file_hash": file_hash,
                    "original_filename": f"{doc_uuid}.pdf",
                    "status": "COMPLETED",
                    "uploaded_by_id": owner,
                }
            )

        counts = sdb.count_documents_by_file_path([shared_path, other_path, third_path])
        self.assertEqual(counts.get(shared_path), 2)
        self.assertEqual(counts.get(other_path), 1)
        self.assertEqual(counts.get(third_path), 1)

        # Excluding one clone leaves exactly its same-path sibling counted;
        # the same-hash doc at a different path is invisible to the refcount.
        self.assertEqual(sdb.count_documents_with_path_excluding(shared_path, clone_a), 1)
        self.assertEqual(sdb.count_documents_with_path_excluding(other_path, other_tenant), 0)

    # ── NONE-ordering expiry semantics ───────────────────────────────────
    # SurrealDB sorts NONE below every datetime, so a bare `expires_at <=`
    # comparison matches rows that carry no expiry at all. These tests pin
    # the engine behavior the purge paths depend on; the Django offline leg
    # excludes NULLs natively and cannot catch a regression here.

    def _create_doc(self, doc_uuid: str, *, expires_at: str | None, status: str = "COMPLETED") -> None:
        from extractor.document_record import DocumentWritePayload

        payload: DocumentWritePayload = {
            "doc_uuid": doc_uuid,
            "file": f"uploads/{doc_uuid}.pdf",
            "file_hash": f"hash-{doc_uuid}",
            "original_filename": f"{doc_uuid}.pdf",
            "status": status,
            "uploaded_by_id": self.owner_a,
        }
        if expires_at is not None:
            payload["expires_at"] = expires_at
        sdb.create_document(payload)

    def test_list_expired_documents_never_matches_none_expiry_rows(self) -> None:
        """In-flight/FAILED documents carry no expires_at until stage-3
        completion; the hourly retention sweep must never select them."""
        from datetime import UTC, datetime, timedelta

        from extractor.utils import format_datetime

        no_expiry = str(uuid.uuid4())
        expired = str(uuid.uuid4())
        future = str(uuid.uuid4())
        past = format_datetime(datetime.now(UTC) - timedelta(hours=1))
        ahead = format_datetime(datetime.now(UTC) + timedelta(days=30))
        self._create_doc(no_expiry, expires_at=None, status="PENDING")
        self._create_doc(expired, expires_at=past)
        self._create_doc(future, expires_at=ahead)

        rows = sdb.list_expired_documents(datetime.now(UTC))
        matched = {str(row.get("doc_uuid")) for row in rows}
        self.assertIn(expired, matched)
        self.assertNotIn(no_expiry, matched)
        self.assertNotIn(future, matched)

    def test_purge_expired_table_retains_permanent_kv_entries(self) -> None:
        """kv_cache rows with no expires_at are permanent by design (the OCR
        and refinement caches rely on it); the hourly purge must keep them."""
        from extractor.surreal import surreal_cache

        suffix = uuid.uuid4().hex[:8]
        permanent_key = f"perm-{suffix}"
        expired_key = f"exp-{suffix}"
        sdb.kv_cache_set(permanent_key, {"v": 1})
        sdb.kv_cache_set(expired_key, {"v": 2}, ttl_seconds=1)
        expired_ago = "UPDATE kv_cache SET expires_at = time::now() - 1h WHERE cache_key = $cache_key;"
        sdb.check_surreal_error(sdb.run(expired_ago, {"cache_key": expired_key}))

        purged = surreal_cache.purge_expired_table("kv_cache")
        self.assertGreaterEqual(purged, 1)
        self.assertEqual(sdb.kv_cache_get(permanent_key), {"v": 1})
        self.assertIsNone(sdb.kv_cache_get(expired_key))

    def test_fenced_cache_write_suppressed_after_document_deletion(self) -> None:
        """Round-2 on #577 (T4): the content-cache write must be existence-
        fenced atomically — a pipeline completing after its document's
        deletion commits must not resurrect the erased full text under the
        content key for the TTL window."""
        suffix = uuid.uuid4().hex[:8]
        live_doc = str(uuid.uuid4())
        gone_doc = str(uuid.uuid4())
        self._create_doc(live_doc, expires_at=None)
        # gone_doc deliberately never created: the fence must suppress the
        # write exactly as it does for a row deletion already committed.
        live_key = f"ocr:owner-fence-{suffix}:h1"
        gone_key = f"ocr:owner-fence-{suffix}:h2"

        wrote_live = sdb.kv_cache_set_if_document_exists(live_key, {"raw_markdown": "text"}, live_doc, ttl_seconds=60)
        wrote_gone = sdb.kv_cache_set_if_document_exists(gone_key, {"raw_markdown": "text"}, gone_doc, ttl_seconds=60)

        self.assertTrue(wrote_live)
        self.assertFalse(wrote_gone)
        self.assertEqual(sdb.kv_cache_get(live_key), {"raw_markdown": "text"})
        self.assertIsNone(sdb.kv_cache_get(gone_key))

    def test_delete_document_post_commit_repurge_erases_interleaved_write(self) -> None:
        """Round-2 on #577 (T4 second layer): a content-cache write that
        committed BEFORE the delete transaction but AFTER the pre-purge must
        be erased by the post-commit re-purge. The seed must land between the
        two purges — seeding before the delete starts would be erased by the
        pre-purge itself and the pin could not discriminate the post-purge
        (CodeRabbit round-3 on #577)."""
        from unittest.mock import patch

        doc_uuid = str(uuid.uuid4())
        self._create_doc(doc_uuid, expires_at=None)
        # The key inputs mirror the deletion cascade: owner scope and hash.
        content_key = f"ocr:{self.owner_a}:hash-{doc_uuid}"

        real_transaction = sdb.execute_write_transaction
        interleaved = {"done": False}

        def insert_after_prepurge(sql, params):
            # Seed strictly at the deletion transaction: the pre-purge has run
            # by then, so the write reproduces the exact interleaving the
            # post-purge exists to close. Discriminating on the DELETE shape
            # matters because cost-flush bookkeeping can share the primitive
            # earlier in the flow — seeding there would be erased by the
            # pre-purge itself and the pin would be vacuous again.
            if "DELETE FROM documents" in sql and not interleaved["done"]:
                sdb.kv_cache_set(content_key, {"raw_markdown": "resurrect-me-not"}, ttl_seconds=3600)
                interleaved["done"] = True
            return real_transaction(sql, params)

        with patch.object(sdb, "execute_write_transaction", side_effect=insert_after_prepurge):
            sdb.delete_document(doc_uuid)

        self.assertTrue(interleaved["done"], "interleaving seed never landed — pin is vacuous")
        self.assertIsNone(
            sdb.kv_cache_get(content_key),
            "content key survived deletion — resurrection window open",
        )

    def test_monthly_ledger_retry_reapplication_never_double_counts(self) -> None:
        # Ambiguous-commit transport retries re-send identical params: the
        # per-event deterministic record id must make the retry UPSERT-collide
        # rather than duplicate budget spend.
        from unittest.mock import patch

        from extractor.surreal import surreal_audit

        fixed = uuid.uuid4().hex
        with patch("extractor.surreal.surreal_audit.uuid.uuid4") as mock_uuid:
            mock_uuid.return_value.hex = fixed
            surreal_audit.monthly_spend_ledger_add(2026, 6, cost_usd=1.25, input_tokens=10, output_tokens=5)
            surreal_audit.monthly_spend_ledger_add(2026, 6, cost_usd=1.25, input_tokens=10, output_tokens=5)
        rows = sdb.first_result(
            sdb.run(
                "SELECT * FROM monthly_spend_ledger WHERE year = $y AND month = $m;",
                {"y": 2026, "m": 6},
            )
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(float(rows[0]["cost_usd"]), 1.25)

    def test_list_audit_logs_cursor_pagination_covers_table_without_loss(self) -> None:
        """Transport-level pin for the deepening scan's cursor primitive
        (AUD-313 root cause): cursor-keyed pages must be non-increasing in
        timestamp order and jointly cover every row — including a collision
        group of rows sharing one timestamp straddling the page boundary.
        Strict keyset semantics mean neither overlap nor loss: each row must
        appear exactly once across the full walk."""
        import json as json_mod

        from extractor.surreal import surreal_audit

        suffix = uuid.uuid4().hex[:8]
        owner = f"cursor-owner-{suffix}"
        # Nonzero nanosecond digits are load-bearing (T12-CR1): the client
        # CBOR decode truncates to microseconds, so a cursor round-tripped
        # through the decoded datetime would silently drop unseen rows in
        # the collision group. Whole-second fixtures cannot detect that.
        boundary = "2026-12-20T12:00:02.123456789Z"
        specs = [
            ("2026-12-20T12:00:04.000000000Z", "r6"),
            ("2026-12-20T12:00:03.000000000Z", "r5"),
            (boundary, "r4"),
            (boundary, "r3"),
            (boundary, "r2"),
            ("2026-12-20T12:00:01.000000000Z", "r1"),
            ("2026-12-20T12:00:00.000000000Z", "r0"),
        ]
        for row_ts, marker in specs:
            sdb.check_surreal_error(
                sdb.run(
                    "CREATE audit_logs SET action = 'UPLOAD', user_id = $uid, doc_uuid = NONE,"
                    " metadata = $meta, ip_address = '', timestamp = <datetime> $ts;",
                    {"uid": owner, "meta": json_mod.dumps({"details": marker}), "ts": row_ts},
                )
            )

        page_size = 3
        seen_ids: list = []
        cursor_nano: int | None = None
        cursor_id = None
        pages = 0
        while pages < 10:
            page = surreal_audit.list_audit_logs(
                user_id=owner, limit=page_size, cursor_nano=cursor_nano, cursor_id=cursor_id
            )
            if not page:
                break
            pages += 1
            seen_ids.extend(str(row["id"]) for row in page)
            cursor_nano = page[-1]["ts_nano"]
            cursor_id = page[-1]["id"]
        self.assertEqual(len(seen_ids), len(specs))
        self.assertEqual(len(set(seen_ids)), len(specs))
        self.assertLessEqual(pages, 5)

    def test_purge_expired_rag_cache_reaps_expired_rows(self) -> None:
        """The reap path must still delete genuinely expired rows — the NONE
        guard retains permanent entries without over-retaining expired ones.
        (Null-expiry rag rows are schema-impossible under `TYPE datetime`, so
        only the expired-row arm is constructible against the live engine.)"""
        from extractor.surreal import surreal_cache

        suffix = uuid.uuid4().hex[:8]
        stale_q = f"rag-stale-{suffix}"
        live_q = f"rag-live-{suffix}"
        embedding = [0.0] * 768
        for query in (stale_q, live_q):
            sdb.upsert_rag_cache(
                user_id=self.owner_a,
                query_text=query,
                query_embedding=embedding,
                answer_text="x",
                sources=[],
            )
        sdb.check_surreal_error(
            sdb.run("UPDATE rag_cache SET expires_at = time::now() - 1h WHERE query_text = $q;", {"q": stale_q})
        )

        surreal_cache.purge_expired_rag_cache()
        remaining = {
            row.get("query_text")
            for row in (
                sdb.first_result(sdb.run("SELECT query_text FROM rag_cache WHERE user_id = $u;", {"u": self.owner_a}))
                or []
            )
        }
        self.assertNotIn(stale_q, remaining)
        self.assertIn(live_q, remaining)

    def _create_identity_doc(self, doc_uuid: str, status: str = "FAILED") -> None:
        from extractor.document_record import DocumentWritePayload

        payload: DocumentWritePayload = {
            "doc_uuid": doc_uuid,
            "file": f"uploads/{doc_uuid}.pdf",
            "file_hash": f"hash-{doc_uuid}",
            "original_filename": f"{doc_uuid}.pdf",
            "status": status,
            "uploaded_by_id": self.owner_a,
        }
        sdb.create_document(payload)

    def test_cas_identity_fence_rejects_rotated_row(self) -> None:
        """P2-3 engine proof: the rotation CAS must apply exactly while the
        row still carries the observed identity — after a concurrent rotation
        the same write must match zero rows so the losing producer never
        double-dispatches the pipeline."""
        from extractor.models import DocumentStatus

        doc_uuid = str(uuid.uuid4())
        self._create_identity_doc(doc_uuid)
        # Seed an observed identity, as a prior dispatch would have left it.
        self.assertTrue(sdb.persist_document_task_identity(doc_uuid, "tasks/identity-a"))

        winner = sdb.update_document_cas(
            doc_uuid,
            {"status": DocumentStatus.PENDING, "cloud_task_name": "tasks/identity-b"},
            allowed_statuses=[DocumentStatus.FAILED],
            allowed_cloud_task_names=["tasks/identity-a"],
        )
        self.assertIsNotNone(winner, "first rotation must apply while the observed identity matches")

        loser = sdb.update_document_cas(
            doc_uuid,
            {"status": DocumentStatus.PENDING, "cloud_task_name": "tasks/identity-c"},
            allowed_statuses=[DocumentStatus.FAILED, DocumentStatus.PENDING],
            allowed_cloud_task_names=["tasks/identity-a"],
        )
        self.assertIsNone(loser, "the loser's fence observed identity-a but the row now carries identity-b")
        row = sdb.get_document(doc_uuid)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row.get("cloud_task_name"), "tasks/identity-b")

    def test_cas_identity_fence_blank_matches_legacy_none_rows(self) -> None:
        """Rows predating identity enforcement carry NONE rather than ''; a
        producer that observed them as blank must still be able to rotate —
        the legacy carve-out keeps them requeueable."""
        from extractor.models import DocumentStatus

        doc_uuid = str(uuid.uuid4())
        self._create_identity_doc(doc_uuid)
        row = sdb.get_document(doc_uuid)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertIn(row.get("cloud_task_name"), (None, ""), "fresh row sanity check: no identity assigned yet")

        rotated = sdb.update_document_cas(
            doc_uuid,
            {"status": DocumentStatus.PENDING, "cloud_task_name": "tasks/minted"},
            allowed_statuses=[DocumentStatus.FAILED],
            allowed_cloud_task_names=[""],
        )
        self.assertIsNotNone(rotated, "blank fence must match a legacy NONE/missing identity")
        after = sdb.get_document(doc_uuid)
        assert after is not None
        self.assertEqual(after.get("cloud_task_name"), "tasks/minted")

    def test_persist_task_identity_never_clobbers_foreign_owner(self) -> None:
        """The fenced persist writes only into blank-or-same rows: a document
        already owned by a different live identity rejects the write instead
        of rotating backwards and re-opening the orphaned-claim window."""
        doc_uuid = str(uuid.uuid4())
        self._create_identity_doc(doc_uuid)

        self.assertTrue(sdb.persist_document_task_identity(doc_uuid, "tasks/first"), "blank row accepts the stamp")
        self.assertTrue(
            sdb.persist_document_task_identity(doc_uuid, "tasks/first"), "same-value rewrite is idempotently fine"
        )
        self.assertFalse(
            sdb.persist_document_task_identity(doc_uuid, "tasks/foreign"),
            "a different non-empty identity owns the row — the write must refuse",
        )
        surviving = sdb.get_document(doc_uuid)
        assert surviving is not None
        self.assertEqual(
            surviving.get("cloud_task_name"),
            "tasks/first",
            "the owning identity survives the refused clobber attempt",
        )

    def test_requeue_rotation_is_one_atomic_mutation(self) -> None:
        """End-to-end against the engine: the requeue flips status and rotates
        the identity in a single CAS, so no interleaving can observe PENDING
        with the stale identity a superseded delivery would still match."""
        from extractor.documents import document_lifecycle

        doc_uuid = str(uuid.uuid4())
        self._create_identity_doc(doc_uuid)
        self.assertTrue(sdb.persist_document_task_identity(doc_uuid, "tasks/superseded"))
        raw = sdb.get_document(doc_uuid)
        assert raw is not None

        outcome = document_lifecycle.requeue_document_for_reprocessing(
            doc_uuid, raw, retry_count=1, is_restart=False, new_cloud_task_name="tasks/replacement"
        )
        self.assertIsNotNone(outcome)
        row = sdb.get_document(doc_uuid)
        assert row is not None
        self.assertEqual(row.get("status"), "PENDING")
        self.assertEqual(row.get("cloud_task_name"), "tasks/replacement")
        self.assertEqual(row.get("retry_count"), 2)

        # The superseded delivery's claim fence must now miss: the row no
        # longer carries its identity, so it can never claim the document the
        # replacement task owns.
        sdb.document_task_name.set("tasks/superseded")
        try:
            self.assertIsNone(sdb.claim_document_for_processing(doc_uuid))
        finally:
            sdb.document_task_name.set("")

    # ── P2-6: upload dedupe index (composite computed key) ──────────────

    @staticmethod
    def _hash_rows(file_hash: str) -> list:
        return sdb.first_result(sdb.run("SELECT id FROM documents WHERE file_hash = $h;", {"h": file_hash}))

    def _insert_upload_doc(self, doc_uuid: str, file_hash: str, owner_id: str) -> None:
        from extractor.document_record import DocumentWritePayload

        payload: DocumentWritePayload = {
            "doc_uuid": doc_uuid,
            "file": f"uploads/{doc_uuid}.pdf",
            "file_hash": file_hash,
            "original_filename": f"{doc_uuid}.pdf",
            "status": "PENDING",
            "uploaded_by_id": owner_id,
        }
        sdb.create_document(payload)

    def test_dedupe_index_rejects_second_same_owner_same_hash_insert(self) -> None:
        """P2-6 engine proof: the composite dedupe key collides exactly when
        owner and bytes match, and the violation carries the index name the
        upload view's race-resolution catch path matches on — renaming the
        index without updating the view must fail this pin."""
        file_hash = f"hash-{uuid.uuid4().hex[:12]}"
        self._insert_upload_doc(str(uuid.uuid4()), file_hash, self.owner_a)
        with self.assertRaises(RuntimeError) as ctx:
            self._insert_upload_doc(str(uuid.uuid4()), file_hash, self.owner_a)
        self.assertIn("idx_documents_dedupe", str(ctx.exception))

    def test_dedupe_index_allows_cross_owner_same_hash(self) -> None:
        """Distinct owners may hold identical bytes independently — the key
        embeds the owner so cross-tenant inserts must never collide."""
        file_hash = f"hash-{uuid.uuid4().hex[:12]}"
        self._insert_upload_doc(str(uuid.uuid4()), file_hash, self.owner_a)
        self._insert_upload_doc(str(uuid.uuid4()), file_hash, self.owner_b)
        rows = self._hash_rows(file_hash)
        self.assertEqual(len(rows), 2)

    def test_dedupe_index_never_collides_ownerless_rows(self) -> None:
        """Empty-owner rows fall back to the unique doc_uuid key, preserving
        the actor-less namespace's no-dedupe semantics — two degraded-session
        users uploading identical bytes must never block each other."""
        file_hash = f"hash-{uuid.uuid4().hex[:12]}"
        self._insert_upload_doc(str(uuid.uuid4()), file_hash, "")
        self._insert_upload_doc(str(uuid.uuid4()), file_hash, "")
        rows = self._hash_rows(file_hash)
        self.assertEqual(len(rows), 2)

    def test_concurrent_same_owner_inserts_converge_to_exactly_one_row(self) -> None:
        """The race closure itself: N concurrent same-owner same-bytes inserts
        produce exactly one committed row and N-1 violations — no executor
        interleaving may double-commit the duplicate the pre-check missed."""
        file_hash = f"hash-{uuid.uuid4().hex[:12]}"

        def insert_one(_: int) -> str:
            try:
                self._insert_upload_doc(str(uuid.uuid4()), file_hash, self.owner_a)
                return "ok"
            except RuntimeError as exc:
                if "idx_documents_dedupe" in str(exc):
                    return "conflict"
                raise

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(insert_one, range(6)))
        self.assertEqual(outcomes.count("ok"), 1)
        self.assertEqual(outcomes.count("conflict"), 5)
        rows = self._hash_rows(file_hash)
        self.assertEqual(len(rows), 1)

    def test_create_document_same_uuid_replay_converges_idempotently(self) -> None:
        """Round-8 H1 engine proof: the deterministic-record UPSERT makes a
        transport-retried ambiguous commit replay converge — same doc_uuid
        re-write succeeds instead of raising the dedupe violation the upload
        view used to misclassify as a race loss (which destroyed the blob)."""
        file_hash = f"hash-{uuid.uuid4().hex[:12]}"
        doc_uuid = str(uuid.uuid4())
        self._insert_upload_doc(doc_uuid, file_hash, self.owner_a)
        # The replay must not raise — same content, same record id.
        self._insert_upload_doc(doc_uuid, file_hash, self.owner_a)
        rows = self._hash_rows(file_hash)
        self.assertEqual(len(rows), 1)

    def test_anchor_batch_accepted_for_source_missing_counter_row(self) -> None:
        """Round-8 M4: a legacy/restored source whose source_version counter
        row is absent must still accept its anchor batch — the counter is
        seeded at the source's active version instead of rejecting every
        batch forever into a poison-delivery loop."""
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/doc.pdf",
                sha256="abc123",
                version=1,
            )
        )
        # Simulate the legacy/restored shape: counter row gone. Verified —
        # a conflict-lost DELETE would leave the counter in place and the
        # recovery assertions below would never exercise recovery (CodeRabbit
        # PRRT_kwDOTRHqtc7H7Ojd).
        _run_conflict_tolerant(
            "DELETE source_version WHERE owner_id = $owner_id AND doc_slug = $doc_slug;",
            {"owner_id": self.owner_a, "doc_slug": doc_slug},
        )
        self.assertEqual(sdb.get_source_version_counter(self.owner_a, doc_slug), 0)
        accepted = sdb.create_anchors_with_provenance(
            sdb.AnchorBatchWrite(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                version=1,
                anchors=[{"quote": "counterless source quote"}],
            )
        )
        self.assertEqual(accepted, 1)
        # The seed must land at the source's active version so future upserts
        # allocate monotonically above it.
        counter = sdb.first_result(
            sdb.run(
                "SELECT version FROM source_version WHERE owner_id = $owner_id AND doc_slug = $doc_slug;",
                {"owner_id": self.owner_a, "doc_slug": doc_slug},
            )
        )
        self.assertEqual(counter[0]["version"], 1)

    def test_flagless_anchor_replay_preserves_embedding_live(self) -> None:
        """Round-8 M3 engine proof: an idempotent replay omitting embedding
        keys converges onto the stored vector state instead of manufacturing
        the sweep-invisible (embedding NONE, pending false) anchor."""
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/doc.pdf",
                sha256="abc123",
                version=1,
            )
        )
        # 768 dims: idx_anchor_hnsw declares DIMENSION 768 and the engine
        # rejects the whole transaction on any other length.
        vector = [0.1] * 768
        sdb.create_anchors_with_provenance(
            sdb.AnchorBatchWrite(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                version=1,
                anchors=[{"quote": "embedded live quote", "embedding": vector}],
            )
        )
        sdb.create_anchors_with_provenance(
            sdb.AnchorBatchWrite(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                version=1,
                anchors=[{"quote": "embedded live quote"}],
            )
        )
        rows = sdb.first_result(
            sdb.run(
                "SELECT embedding, embedding_pending FROM anchor WHERE owner_id = $owner_id AND doc_slug = $doc_slug;",
                {"owner_id": self.owner_a, "doc_slug": doc_slug},
            )
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(list(rows[0]["embedding"] or []), vector)
        self.assertFalse(rows[0]["embedding_pending"])

    def test_vectorless_anchor_marked_pending_live(self) -> None:
        """Round-8 M3 engine proof, debt direction: an anchor written without
        any embedding carries embedding_pending=true so the healing sweep can
        find it — the write boundary must never manufacture pending=false."""
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/doc.pdf",
                sha256="abc123",
                version=1,
            )
        )
        sdb.create_anchors_with_provenance(
            sdb.AnchorBatchWrite(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                version=1,
                anchors=[{"quote": "vectorless live quote"}],
            )
        )
        rows = sdb.first_result(
            sdb.run(
                "SELECT embedding, embedding_pending FROM anchor WHERE owner_id = $owner_id AND doc_slug = $doc_slug;",
                {"owner_id": self.owner_a, "doc_slug": doc_slug},
            )
        )
        self.assertEqual(len(rows), 1)
        self.assertIn(rows[0].get("embedding"), (None, []))
        self.assertTrue(rows[0]["embedding_pending"])

    def test_changed_quote_drops_preserved_vector_live(self) -> None:
        """CodeRabbit PRRT_kwDOTRHqtc7H1GcZ engine proof: a same-positional-id
        replay carrying a DIFFERENT quote must not inherit the earlier quote's
        vector — that manufactures a misaligned embedding invisible to the
        backfill sweep. The row drops the vector and goes pending."""
        source_id = f"src-{uuid.uuid4().hex[:8]}"
        doc_slug = f"doc-{uuid.uuid4().hex[:8]}"
        sdb.upsert_source(
            sdb.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://bucket/doc.pdf",
                sha256="abc123",
                version=1,
            )
        )
        vector = [0.1] * 768
        sdb.create_anchors_with_provenance(
            sdb.AnchorBatchWrite(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                version=1,
                anchors=[{"quote": "original live quote", "embedding": vector}],
            )
        )
        sdb.create_anchors_with_provenance(
            sdb.AnchorBatchWrite(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=self.owner_a,
                version=1,
                anchors=[{"quote": "revised live quote"}],
            )
        )
        rows = sdb.first_result(
            sdb.run(
                "SELECT quote, embedding, embedding_pending FROM anchor WHERE owner_id = $owner_id AND doc_slug = $doc_slug;",
                {"owner_id": self.owner_a, "doc_slug": doc_slug},
            )
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["quote"], "revised live quote")
        self.assertIn(rows[0].get("embedding"), (None, []))
        self.assertTrue(rows[0]["embedding_pending"])

    def test_cost_flush_watermark_dedupes_transport_replay_live(self) -> None:
        """CodeRabbit PRRT_kwDOTRHqtc7H1Gcr engine proof: the flush increment
        is retried by surreal_db.run on transport failure, and a committed-
        then-replayed increment must not double-apply. Same (run, seq) no-ops;
        a newer seq or fresh run applies exactly once."""
        from decimal import Decimal as D

        from extractor.tasks.tasks_pipeline import _flush_incremental_cost

        doc_uuid = uuid.uuid4().hex
        sdb.create_document(
            {
                "doc_uuid": doc_uuid,
                "uploaded_by_id": self.owner_a,
                "original_filename": "flush.pdf",
                "file_hash": f"fh-{uuid.uuid4().hex[:8]}",
                "status": "REFINING",
                "file": "gs://bucket/flush.pdf",
            }
        )

        def cost() -> float:
            rows = sdb.first_result(sdb.run("SELECT cost_usd FROM documents WHERE doc_uuid = $u;", {"u": doc_uuid}))
            return float(rows[0]["cost_usd"] or 0.0)

        run_nonce = uuid.uuid4().hex
        self.assertTrue(_flush_incremental_cost(doc_uuid, D("0.25"), run_nonce, 1))
        self.assertAlmostEqual(cost(), 0.25)
        # Transport-replay shape: identical parameters must not double-apply.
        self.assertTrue(_flush_incremental_cost(doc_uuid, D("0.25"), run_nonce, 1))
        self.assertAlmostEqual(cost(), 0.25)
        # Next chunk in the same execution applies.
        self.assertTrue(_flush_incremental_cost(doc_uuid, D("0.10"), run_nonce, 2))
        self.assertAlmostEqual(cost(), 0.35)
        # A redelivered execution carries a fresh nonce — its spend counts even
        # at the same ordinal position, or the previous attempt's watermark
        # would silently swallow genuinely-new provider cost.
        rerun_nonce = uuid.uuid4().hex
        self.assertTrue(_flush_incremental_cost(doc_uuid, D("0.25"), rerun_nonce, 1))
        self.assertAlmostEqual(cost(), 0.60)

    def test_flush_distinguishes_replay_from_deleted_document_live(self) -> None:
        """Round-9 C-F2 engine proof at the flush layer: a zero-row UPDATE is
        ambiguous between watermark replay (committed — True) and deletion
        vacuum (nothing committed — False). Both directions must be answered
        correctly or mid-pipeline deletion silently evaporates provider spend."""
        from decimal import Decimal as D

        from extractor.tasks.tasks_pipeline import _flush_incremental_cost

        doc_uuid = uuid.uuid4().hex
        sdb.create_document(
            {
                "doc_uuid": doc_uuid,
                "uploaded_by_id": self.owner_a,
                "original_filename": "flushdel.pdf",
                "file_hash": f"fh-{uuid.uuid4().hex[:8]}",
                "status": "REFINING",
                "file": "gs://bucket/flushdel.pdf",
            }
        )
        run_nonce = uuid.uuid4().hex
        self.assertTrue(_flush_incremental_cost(doc_uuid, D("0.10"), run_nonce, 1))
        # Replay of the SAME (run, seq): the row exists, the watermark matched —
        # already committed, so True without double-applying.
        self.assertTrue(_flush_incremental_cost(doc_uuid, D("0.10"), run_nonce, 1))
        rows = sdb.first_result(sdb.run("SELECT cost_usd FROM documents WHERE doc_uuid = $u;", {"u": doc_uuid}))
        self.assertAlmostEqual(float(rows[0]["cost_usd"]), 0.10, places=8)
        # Deleted document: nothing can commit anywhere — the flush must answer
        # False so the pipeline records the spend as uncommitted rather than
        # evaporating it as a phantom success.
        self.assertFalse(_flush_incremental_cost(uuid.uuid4().hex, D("0.10"), run_nonce, 2))

    def test_document_deletion_erases_content_cache_live(self) -> None:
        """Round-9 R9-2 / lens C-F1 engine proof: deleting a document must erase
        its ocr:/refine: kv entries — they carry the document's full text, and
        retention past deletion defeats erasure and resurrects content into
        same-bytes re-uploads."""
        from extractor import surreal_db as sdb_mod
        from extractor.surreal.surreal_documents import delete_document_with_mirror

        doc_uuid = uuid.uuid4().hex
        file_hash = f"fh-{uuid.uuid4().hex[:10]}"
        sdb.create_document(
            {
                "doc_uuid": doc_uuid,
                "uploaded_by_id": self.owner_a,
                "original_filename": "erase.pdf",
                "file_hash": file_hash,
                "status": "COMPLETED",
                "file": "gs://bucket/erase.pdf",
            }
        )
        for prefix in ("ocr", "refine"):
            sdb_mod.kv_cache_set(
                f"{prefix}:{self.owner_a}:{file_hash}", {"raw_markdown": "full document text"}, ttl_seconds=86400
            )
        doc = sdb.get_document(doc_uuid)
        delete_document_with_mirror(doc_uuid, doc)
        for prefix in ("ocr", "refine"):
            self.assertIsNone(
                sdb_mod.kv_cache_get(f"{prefix}:{self.owner_a}:{file_hash}"),
                f"{prefix} content cache survived deletion",
            )

    def test_deletion_aborts_retryably_when_content_erasure_fails(self) -> None:
        """Round-1 on #577 (Fy) engine proof: a content-erasure failure must
        abort the deletion BEFORE any destructive write — the document row
        survives with its key inputs, so the user retry can recompute the
        erasure keys. The pre-fix ordering erased after the commit and
        swallowed failures, leaving unerased text behind a successful delete."""
        from unittest.mock import patch

        from extractor import surreal_db as sdb_mod
        from extractor.surreal.surreal_documents import delete_document_with_mirror

        doc_uuid = uuid.uuid4().hex
        file_hash = f"fh-{uuid.uuid4().hex[:10]}"
        sdb.create_document(
            {
                "doc_uuid": doc_uuid,
                "uploaded_by_id": self.owner_a,
                "original_filename": "abort.pdf",
                "file_hash": file_hash,
                "status": "COMPLETED",
                "file": "gs://bucket/abort.pdf",
            }
        )
        doc = sdb.get_document(doc_uuid)
        with (
            patch.object(sdb_mod, "kv_cache_delete", side_effect=RuntimeError("backend sick")),
            self.assertRaises(RuntimeError),
        ):
            delete_document_with_mirror(doc_uuid, doc)
        # The destructive transaction never ran: the row survives for retry.
        self.assertIsNotNone(sdb.get_document(doc_uuid))

    def test_legacy_noexpiry_content_rows_reclaimed_live(self) -> None:
        """Round-1 on #577 (Fy) engine proof: ocr:/refine: rows predating the
        TTL era carry expires_at=NONE — the periodic sweep must reclaim them
        (document text cannot be retained forever) while operational no-expiry
        rows (rate-limit counters, reference pricing) survive."""
        from extractor import surreal_db as sdb_mod
        from extractor.surreal.surreal_kv import purge_expired_kv_cache

        suffix = uuid.uuid4().hex[:8]
        legacy_ocr = f"ocr:owner-x:legacy-{suffix}"
        legacy_refine = f"refine:owner-x:legacy-{suffix}"
        operational = f"ratelimit:bucket-{suffix}"
        for key in (legacy_ocr, legacy_refine, operational):
            sdb_mod.kv_cache_set(key, {"v": 1})  # no ttl — the pre-TTL shape
        purge_expired_kv_cache()
        self.assertIsNone(sdb_mod.kv_cache_get(legacy_ocr), "legacy ocr row survived the sweep")
        self.assertIsNone(sdb_mod.kv_cache_get(legacy_refine), "legacy refine row survived the sweep")
        self.assertEqual(sdb_mod.kv_cache_get(operational), {"v": 1}, "operational no-expiry row was reclaimed")

    def test_purge_all_erases_content_prefixes_preserves_operational_live(self) -> None:
        """Round-9 R9-2 engine proof: Reset Memory must erase ocr:/refine:
        content rows while operational kv rows (rate limits, reference data)
        survive — the preserve-justification covers only those."""
        from extractor import surreal_db as sdb_mod
        from extractor.surreal.surreal_purge import purge_all

        sdb.create_document(
            {
                "doc_uuid": uuid.uuid4().hex,
                "uploaded_by_id": self.owner_a,
                "original_filename": "purge.pdf",
                "file_hash": f"fh-{uuid.uuid4().hex[:8]}",
                "status": "COMPLETED",
                "file": "gs://bucket/purge.pdf",
            }
        )
        fhash = f"fh-{uuid.uuid4().hex[:8]}"
        sdb_mod.kv_cache_set(f"ocr:{self.owner_a}:{fhash}", {"raw_markdown": "secret text"}, ttl_seconds=86400)
        sdb_mod.kv_cache_set(f"refine:{self.owner_a}:{fhash}", {"refined_markdown": "secret text"}, ttl_seconds=86400)
        sdb_mod.kv_cache_set("usd_exchange_rates", {"EUR": 0.9}, ttl_seconds=86400)
        purge_all()
        self.assertIsNone(sdb_mod.kv_cache_get(f"ocr:{self.owner_a}:{fhash}"))
        self.assertIsNone(sdb_mod.kv_cache_get(f"refine:{self.owner_a}:{fhash}"))
        self.assertIsNotNone(sdb_mod.kv_cache_get("usd_exchange_rates"), "operational reference data must survive")

    def test_flush_fenced_out_for_superseded_execution_live(self) -> None:
        """CodeRabbit PRRT_kwDOTRHqtc7H7OjZ engine proof: a cancelled
        execution's late flush must not commit into a document a replacement
        delivery owns — the replacement's baseline-diff recovery is exact only
        while foreign increments cannot land after its baseline snapshot."""
        from decimal import Decimal as D

        from extractor.task_state import document_task_name
        from extractor.tasks.tasks_pipeline import _flush_incremental_cost

        doc_uuid = uuid.uuid4().hex
        sdb.create_document(
            {
                "doc_uuid": doc_uuid,
                "uploaded_by_id": self.owner_a,
                "original_filename": "fence.pdf",
                "file_hash": f"fh-{uuid.uuid4().hex[:8]}",
                "status": "REFINING",
                "file": "gs://bucket/fence.pdf",
                "cloud_task_name": "task-replacement-B",
            }
        )
        run_nonce = uuid.uuid4().hex
        # The superseded execution A flushes with ITS stale identity: fenced
        # out — nothing commits, the helper answers False, cost unmoved.
        token = document_task_name.set("task-cancelled-A")
        try:
            self.assertFalse(_flush_incremental_cost(doc_uuid, D("0.25"), run_nonce, 1))
        finally:
            document_task_name.reset(token)
        rows = sdb.first_result(sdb.run("SELECT cost_usd FROM documents WHERE doc_uuid = $u;", {"u": doc_uuid}))
        self.assertAlmostEqual(float(rows[0]["cost_usd"]), 0.0, places=8)
        # The owning delivery flushes with the matching identity: commits.
        token = document_task_name.set("task-replacement-B")
        try:
            self.assertTrue(_flush_incremental_cost(doc_uuid, D("0.10"), run_nonce, 2))
        finally:
            document_task_name.reset(token)
        rows = sdb.first_result(sdb.run("SELECT cost_usd FROM documents WHERE doc_uuid = $u;", {"u": doc_uuid}))
        self.assertAlmostEqual(float(rows[0]["cost_usd"]), 0.10, places=8)

    def test_counter_recovery_seeds_slug_wide_ceiling_live(self) -> None:
        """CodeRabbit PRRT_kwDOTRHqtc7H57D8 engine proof: sources A/v1 and B/v2
        share a slug with the counter row absent. Seeding from the batch's own
        version would strand the latest source — the recovery must derive the
        slug-wide evidence ceiling so stale evidence rejects and current accepts."""
        slug = f"slug-{uuid.uuid4().hex[:8]}"
        src_a = f"srcA-{uuid.uuid4().hex[:8]}"
        src_b = f"srcB-{uuid.uuid4().hex[:8]}"
        for src, ver in ((src_a, 1), (src_b, 2)):
            sdb.upsert_source(
                sdb.SourceUpsert(
                    source_id=src,
                    doc_slug=slug,
                    owner_id=self.owner_a,
                    title="Doc",
                    mime_type="application/pdf",
                    gcs_uri=f"gs://bucket/{src}.pdf",
                    sha256=f"sha-{src}",
                    version=ver,
                )
            )
        # Simulate the legacy/restored shape: counter row absent entirely.
        # Conflict-tolerant and verified — a write-conflict ERR envelope does
        # not raise through bare sdb.run, and a surviving counter would let
        # the assertions below pass without exercising recovery at all
        # (CodeRabbit PRRT_kwDOTRHqtc7H7Ojd).
        _run_conflict_tolerant(
            "DELETE source_version WHERE owner_id = $owner_id AND doc_slug = $doc_slug;",
            {"owner_id": self.owner_a, "doc_slug": slug},
        )
        # Counter versions are >= 1, so 0 is the absent shape — the helper
        # reserves None for indeterminate reads.
        self.assertEqual(
            sdb.get_source_version_counter(self.owner_a, slug),
            0,
            "counter must be absent or the recovery path is never exercised",
        )
        # Stale evidence: A/v1's batch must NOT seed the counter to 1 — that
        # would permanently strand B/v2 behind it.
        written_a = sdb.create_anchors_with_provenance(
            sdb.AnchorBatchWrite(
                source_id=src_a,
                doc_slug=slug,
                owner_id=self.owner_a,
                version=1,
                anchors=[{"quote": "stale evidence"}],
            )
        )
        self.assertEqual(written_a, 0)
        # The latest source's batch converges: the seeded ceiling admits it.
        written_b = sdb.create_anchors_with_provenance(
            sdb.AnchorBatchWrite(
                source_id=src_b,
                doc_slug=slug,
                owner_id=self.owner_a,
                version=2,
                anchors=[{"quote": "current evidence"}],
            )
        )
        self.assertEqual(written_b, 1)

    def test_flush_recovery_diff_counts_exact_committed_totals_live(self) -> None:
        """CodeRabbit PRRT_kwDOTRHqtc7H57EA engine proof, hole scenario: seq 1
        lost pre-commit, seq 2 committed. Ordinal reasoning would claim both;
        the baseline diff must count exactly what committed — no more, no less."""
        from decimal import Decimal as D

        from extractor.tasks.tasks_pipeline import _apply_flush_recovery, _flush_incremental_cost, _read_committed_cost

        doc_uuid = uuid.uuid4().hex
        sdb.create_document(
            {
                "doc_uuid": doc_uuid,
                "uploaded_by_id": self.owner_a,
                "original_filename": "flush3.pdf",
                "file_hash": f"fh-{uuid.uuid4().hex[:8]}",
                "status": "REFINING",
                "file": "gs://bucket/flush3.pdf",
            }
        )
        run_nonce = uuid.uuid4().hex
        baseline = _read_committed_cost(doc_uuid)
        self.assertEqual(baseline, D("0"))
        # The hole: attempt seq 1 (0.25) "fails pre-commit" — never written —
        # while seq 2 (0.10) commits. Attempts bookkeeping records both.
        attempts = {1: D("0.25"), 2: D("0.10")}
        self.assertTrue(_flush_incremental_cost(doc_uuid, D("0.10"), run_nonce, 2))
        # Helper-confirmed tally is 0.10; the diff must agree exactly — ordinal
        # watermark reasoning would have overcounted 0.35 and erased 0.25 of spend.
        recovered = _apply_flush_recovery(doc_uuid, baseline, attempts, D("0.10"))
        self.assertEqual(recovered, D("0.10"))
        # Ambiguous-commit shape: helper reported False for a flush that DID
        # commit — the diff recovers it where the helper tally alone would
        # double-count it at the boundary.
        self.assertTrue(_flush_incremental_cost(doc_uuid, D("0.25"), run_nonce, 3))
        attempts[3] = D("0.25")
        recovered = _apply_flush_recovery(doc_uuid, baseline, attempts, D("0.10"))
        self.assertEqual(recovered, D("0.35"))


if __name__ == "__main__":
    unittest.main()
