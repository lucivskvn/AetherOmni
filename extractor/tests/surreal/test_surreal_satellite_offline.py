"""Offline-mode contract tests for the surreal_* satellite write paths.

These exercise the SURREALDB_OFFLINE branches that back local development
and the test suite: owner fencing, idempotent dedup, version supersession,
and anchor enrichment — the behaviors production SurrealQL transactions
mirror but offline dict stores must reproduce exactly.
"""

from __future__ import annotations

from django.test import SimpleTestCase, override_settings

from extractor import surreal_db
from extractor.surreal import surreal_exam, surreal_offline_store


class OfflineSatelliteStoreTests(SimpleTestCase):
    def setUp(self):
        surreal_offline_store.clear_all()

    def tearDown(self):
        self.setUp()

    @override_settings(SURREALDB_OFFLINE=True)
    def test_upsert_source_offline_owner_fencing_and_version(self):
        first = surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="aaa",
            )
        )
        self.assertEqual(first["version"], 1)
        self.assertEqual(first["gcs_status"], "active")

        # Same content re-ingest converges on the existing version.
        retry = surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc v2",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="aaa",
                version=5,
            )
        )
        self.assertEqual(retry["version"], 1)

        # A different owner cannot hijack the record.
        with self.assertRaises(ValueError):
            surreal_db.upsert_source(
                surreal_db.SourceUpsert(
                    source_id="u1:doc",
                    doc_slug="doc",
                    owner_id="u2",
                    title="Hijack",
                    mime_type="application/pdf",
                    gcs_uri="gs://b/evil.pdf",
                    sha256="bbb",
                )
            )

    @override_settings(SURREALDB_OFFLINE=True)
    def test_upsert_source_version_survives_slug_change(self):
        # Caller-influenced Eventarc metadata can reuse one source_id under a
        # new doc_slug; the fresh slug's counter starts empty, so the version
        # must floor above the existing row or anchor ids
        # (source_id:v{ver}:{idx}) would collide with the old slug's anchors.
        base = {
            "source_id": "u1:shared",
            "owner_id": "u1",
            "title": "Doc",
            "mime_type": "application/pdf",
            "sha256": "sha-old",
        }
        first = surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                **base, doc_slug="old", gcs_uri="gs://b/raw/latest/u1/old/a.pdf", gcs_generation=100, version=1
            )
        )
        self.assertEqual(first["version"], 1)
        moved = surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                **{**base, "sha256": "sha-new"},
                doc_slug="new",
                gcs_uri="gs://b/raw/latest/u1/new/a.pdf",
                gcs_generation=200,
                version=1,
            )
        )
        self.assertGreaterEqual(moved["version"], 2)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_upsert_source_ignores_older_gcs_generation(self):
        base = {
            "source_id": "u1:doc",
            "doc_slug": "doc",
            "owner_id": "u1",
            "title": "Doc",
            "mime_type": "application/pdf",
            "gcs_uri": "gs://b/raw/latest/u1/doc/a.pdf",
        }
        surreal_db.upsert_source(surreal_db.SourceUpsert(**base, sha256="sha-v1", gcs_generation=100, version=1))
        current = surreal_db.upsert_source(
            surreal_db.SourceUpsert(**base, sha256="sha-v2", gcs_generation=200, version=2)
        )
        stale = surreal_db.upsert_source(
            surreal_db.SourceUpsert(**base, sha256="sha-stale", gcs_generation=150, version=3)
        )
        self.assertEqual(current["gcs_generation"], 200)
        self.assertEqual(stale["gcs_generation"], 200)
        self.assertEqual(stale["sha256"], "sha-v2")
        self.assertEqual(stale["version"], 2)
        stored = surreal_offline_store.offline_korda_sources["u1:doc"]
        self.assertEqual((stored["gcs_generation"], stored["sha256"], stored["version"]), (200, "sha-v2", 2))

    @override_settings(SURREALDB_OFFLINE=True)
    def test_empty_sha_does_not_collapse_distinct_gcs_generations(self):
        base = {
            "source_id": "u1:doc",
            "doc_slug": "doc",
            "owner_id": "u1",
            "title": "Doc",
            "mime_type": "application/pdf",
            "gcs_uri": "gs://b/raw/latest/u1/doc/a.pdf",
            "sha256": "",
        }
        first = surreal_db.upsert_source(surreal_db.SourceUpsert(**base, gcs_generation=100, version=1))
        second = surreal_db.upsert_source(surreal_db.SourceUpsert(**base, gcs_generation=101, version=2))
        retry = surreal_db.upsert_source(surreal_db.SourceUpsert(**base, gcs_generation=101, version=3))
        self.assertEqual((first["version"], second["version"], retry["version"]), (1, 2, 2))

    @override_settings(SURREALDB_OFFLINE=True)
    def test_shared_doc_slug_sources_allocate_unique_slug_versions(self):
        base = {
            "doc_slug": "shared",
            "owner_id": "u1",
            "title": "Doc",
            "mime_type": "application/pdf",
        }
        first = surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                **base,
                source_id="u1:a",
                gcs_uri="gs://b/raw/latest/u1/shared/a.pdf",
                sha256="sha-a1",
                gcs_generation=100,
                version=1,
            )
        )
        second = surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                **base,
                source_id="u1:b",
                gcs_uri="gs://b/raw/latest/u1/shared/b.pdf",
                sha256="sha-b1",
                gcs_generation=101,
                version=2,
            )
        )
        third = surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                **base,
                source_id="u1:a",
                gcs_uri="gs://b/raw/latest/u1/shared/a2.pdf",
                sha256="sha-a2",
                gcs_generation=102,
                version=2,
            )
        )
        self.assertEqual((first["version"], second["version"], third["version"]), (1, 2, 3))

        retry = surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                **base,
                source_id="u1:b",
                gcs_uri="gs://b/raw/latest/u1/shared/b.pdf",
                sha256="sha-b1",
                gcs_generation=101,
                version=3,
            )
        )
        self.assertEqual(retry["version"], 2)
        self.assertEqual(
            surreal_db.create_anchors_with_provenance(
                surreal_db.AnchorBatchWrite(
                    source_id="u1:b",
                    doc_slug="shared",
                    owner_id="u1",
                    version=2,
                    anchors=[{"quote": "stale slug version"}],
                )
            ),
            0,
        )
        self.assertEqual(
            surreal_db.create_anchors_with_provenance(
                surreal_db.AnchorBatchWrite(
                    source_id="u1:a",
                    doc_slug="shared",
                    owner_id="u1",
                    version=3,
                    anchors=[{"quote": "current slug version"}],
                )
            ),
            1,
        )

    @override_settings(SURREALDB_OFFLINE=True)
    def test_stale_anchor_version_cannot_reactivate_superseded_anchors(self):
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="sha-v1",
                version=1,
            )
        )
        first = surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=1,
                anchors=[{"quote": "old quote"}],
            )
        )
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="sha-v2",
                version=2,
            )
        )
        second = surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=2,
                anchors=[{"quote": "new quote"}],
            )
        )
        self.assertEqual((first, second), (1, 1))
        self.assertEqual(surreal_offline_store.offline_korda_anchors["u1:doc:v1:0"]["status"], "superseded")
        self.assertEqual(surreal_offline_store.offline_korda_anchors["u1:doc:v2:0"]["status"], "active")

        stale = surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=1,
                anchors=[{"quote": "stale retry"}],
            )
        )
        self.assertEqual(stale, 0)
        self.assertEqual(surreal_offline_store.offline_korda_anchors["u1:doc:v1:0"]["status"], "superseded")
        self.assertEqual(surreal_offline_store.offline_korda_anchors["u1:doc:v2:0"]["status"], "active")

    @override_settings(SURREALDB_OFFLINE=True)
    def _seed_source_and_anchors(
        self, source_id="u1:doc", doc_slug="doc", owner_id="u1", sha256="sha-v1", version=1, anchors=None
    ):
        """Shared re-ingest fixture: one source row plus one provenance anchor batch."""
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=owner_id,
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/x.pdf",
                sha256=sha256,
                version=version,
            )
        )
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id=source_id,
                doc_slug=doc_slug,
                owner_id=owner_id,
                version=version,
                anchors=anchors if anchors is not None else [{"quote": "v1 quote"}],
            )
        )

    def _create_verified_crystal(self, crystal_id="c1", owner_id="u1", doc_slug="doc", anchor_ids=None):
        crystal = surreal_db.create_crystal_with_provenance(
            surreal_db.CrystalGrounding(
                crystal_id=crystal_id,
                owner_id=owner_id,
                doc_slug=doc_slug,
                title="T",
                summary="S",
                anchor_ids=anchor_ids if anchor_ids is not None else ["u1:doc:v1:0"],
                status="verified",
            )
        )
        self.assertEqual(crystal["status"], "verified")
        return crystal

    def test_reingest_supersession_downgrades_verified_crystals(self):
        """A verified crystal grounded on v1 anchors must drop to draft when a
        v2 re-ingest supersedes its grounding — the same invariant the deletion
        cascade enforces. Versioned fallback ids leave the v1 row superseded.
        """
        self._seed_source_and_anchors()
        self._create_verified_crystal()

        self._seed_source_and_anchors(sha256="sha-v2", version=2, anchors=[{"quote": "v2 quote"}])
        self.assertEqual(surreal_offline_store.offline_korda_crystals["c1"]["status"], "draft")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_reingest_downgrades_crystal_even_when_anchor_id_survives(self):
        """The sharpest case: a model-supplied anchor id reused verbatim by the
        v2 batch ends the transaction active again — yet the crystal verified
        against the v1 extraction must still downgrade, because verification is
        bound to the superseded extraction rather than to the surviving id.
        """
        self._seed_source_and_anchors(anchors=[{"anchor_id": "anc-shared", "quote": "v1 wording"}])
        self._create_verified_crystal(anchor_ids=["u1:doc:anc-shared"])

        self._seed_source_and_anchors(
            sha256="sha-v2", version=2, anchors=[{"anchor_id": "anc-shared", "quote": "v2 reworded"}]
        )
        # The id round-trips active at v2 — but the crystal must be draft.
        self.assertEqual(surreal_offline_store.offline_korda_anchors["u1:doc:anc-shared"]["status"], "active")
        self.assertEqual(surreal_offline_store.offline_korda_anchors["u1:doc:anc-shared"]["version"], 2)
        self.assertEqual(surreal_offline_store.offline_korda_crystals["c1"]["status"], "draft")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_reingest_leaves_unrelated_and_foreign_crystals_verified(self):
        """Crystals grounded on a different slug — or owned by a different
        user — are outside the re-ingest invalidation scope entirely.
        """
        for slug, sha in (("doc", "sha-v1"), ("other", "sha-o1")):
            self._seed_source_and_anchors(
                source_id=f"u1:{slug}", doc_slug=slug, sha256=sha, anchors=[{"quote": f"{slug} quote"}]
            )
        self._create_verified_crystal(crystal_id="c-other", doc_slug="other", anchor_ids=["u1:other:v1:0"])

        # Re-ingest only the "doc" lineage at v2.
        self._seed_source_and_anchors(sha256="sha-v2", version=2, anchors=[{"quote": "v2 quote"}])
        self.assertEqual(surreal_offline_store.offline_korda_crystals["c-other"]["status"], "verified")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_tombstone_source_offline_owner_fencing(self):
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="aaa",
            )
        )
        self.assertIsNone(surreal_db.tombstone_source("u2", "u1:doc"))
        tombstoned = surreal_db.tombstone_source("u1", "u1:doc")
        self.assertIsNotNone(tombstoned)
        self.assertEqual(tombstoned["gcs_status"], "purged")
        self.assertEqual(tombstoned["gcs_uri"], "")
        # sha256 is preserved for dedup forensics.
        self.assertEqual(tombstoned["sha256"], "aaa")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_tombstone_generation_less_expectation_rejects_generationed_row(self):
        """Offline/live parity pin: a generation-less expectation matches only
        generation-less rows — the live CAS requires gcs_generation NONE in
        that case (NONE = NONE in the engine), so a row carrying a real
        generation must reject the tombstone rather than purge a live object
        reference the online leg provably keeps."""
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="aaa",
                gcs_generation=5,
            )
        )
        # The URI matches exactly but the generation-less expectation must not
        # tombstone a row that stores a real generation.
        self.assertIsNone(
            surreal_db.tombstone_source(
                "u1", "u1:doc", expected_gcs_uri="gs://b/raw/latest/u1/doc/a.pdf", expected_generation=None
            )
        )
        row = surreal_offline_store.offline_korda_sources["u1:doc"]
        self.assertEqual(row.get("gcs_status"), "active")
        self.assertTrue(row.get("gcs_uri"))

    @override_settings(SURREALDB_OFFLINE=True)
    def test_tombstone_generation_less_expectation_matches_generation_less_row(self):
        """Complement parity pin: a generation-less legacy row matches the
        generation-less expectation — live NONE = NONE semantics."""
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:legacy",
                doc_slug="legacy",
                owner_id="u1",
                title="Legacy",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/legacy/a.pdf",
                sha256="aaa",
            )
        )
        self.assertIsNone(surreal_offline_store.offline_korda_sources["u1:legacy"].get("gcs_generation"))
        tombstoned = surreal_db.tombstone_source(
            "u1", "u1:legacy", expected_gcs_uri="gs://b/raw/latest/u1/legacy/a.pdf", expected_generation=None
        )
        self.assertIsNotNone(tombstoned)
        self.assertEqual(tombstoned["gcs_status"], "purged")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_record_attempt_duplicate_attempt_id_rejected_across_sessions(self):
        """Offline/live parity pin: the live leg creates attempt rows at
        type::record('attempt', attempt_id) — the record id is globally unique,
        so a duplicate attempt_id fails the transaction even across sessions
        and the collision catch returns not-created False. The offline store
        must mirror that collision instead of persisting a second row."""
        for item_id in ("item-1", "item-2"):
            surreal_db.save_exam_items(
                "u1",
                [
                    {
                        "item_id": item_id,
                        "topic": "T",
                        "difficulty": "Easy",
                        "item_format": "MCQ",
                        "stem": "Q?",
                        "choices": ["A", "B"],
                        "correct_answer": "A",
                    }
                ],
            )
        first = surreal_db.ExamAttempt(
            attempt_id="att-shared",
            session_id="sess-1",
            item_id="item-1",
            owner_id="u1",
            is_correct=True,
            rating=4,
        )
        self.assertTrue(surreal_db.record_attempt(first))
        # Same attempt_id, different session AND item: the triple dedup does
        # not fire — only the global record-id collision can reject it.
        cross_session = surreal_db.ExamAttempt(
            attempt_id="att-shared",
            session_id="sess-2",
            item_id="item-2",
            owner_id="u1",
            is_correct=False,
            rating=1,
        )
        self.assertFalse(surreal_db.record_attempt(cross_session))
        self.assertEqual(len(surreal_offline_store.offline_korda_attempts), 1)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_tombstone_source_cas_refuses_racing_reactivation(self):
        """Sweep compare-and-swap pin: the sweep probes the object it read; a
        re-upload reactivating the row between read and write allocates a
        strictly newer generation, and the tombstone must not land on it —
        otherwise the purge-tombstone terminality contract permanently blocks
        every recovery path for a live object (CodeRabbit major on #571)."""
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="aaa",
                gcs_generation=5,
            )
        )
        # Generation drift: the row moved past the observed state.
        self.assertIsNone(
            surreal_db.tombstone_source(
                "u1", "u1:doc", expected_gcs_uri="gs://b/raw/latest/u1/doc/a.pdf", expected_generation=4
            )
        )
        row = surreal_offline_store.offline_korda_sources["u1:doc"]
        self.assertEqual(row.get("gcs_status"), "active")
        self.assertTrue(row.get("gcs_uri"))
        # URI drift alone also refuses.
        self.assertIsNone(
            surreal_db.tombstone_source("u1", "u1:doc", expected_gcs_uri="gs://b/other.pdf", expected_generation=5)
        )
        # The exact observed state tombstones.
        tombstoned = surreal_db.tombstone_source(
            "u1", "u1:doc", expected_gcs_uri="gs://b/raw/latest/u1/doc/a.pdf", expected_generation=5
        )
        self.assertIsNotNone(tombstoned)
        self.assertEqual(tombstoned["gcs_status"], "purged")

    def _seed_active_source(self, source_id: str, slug: str = "doc") -> None:
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id=source_id,
                doc_slug=slug,
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri=f"gs://b/raw/latest/u1/{slug}/{source_id}.pdf",
                sha256="aaa",
            )
        )

    @override_settings(SURREALDB_OFFLINE=True)
    def test_reconciliation_scan_orders_never_examined_first(self):
        """Starvation pin: rows without a reconciliation watermark (NONE —
        including everything predating the field) must sort ahead of examined
        rows, or a corpus larger than the scan limit never examines its tail."""
        self._seed_active_source("u1:a", "a")
        self._seed_active_source("u1:b", "b")
        self._seed_active_source("u1:c", "c")
        # Only "u1:c" carries a watermark; a and b are unexamined.
        surreal_db.mark_sources_reconciled(["u1:c"])

        order = [row["source_id"] for row in surreal_db.list_active_gcs_sources(limit=10)]
        self.assertEqual(order[-1], "u1:c")
        self.assertEqual(sorted(order[:2]), ["u1:a", "u1:b"])

    @override_settings(SURREALDB_OFFLINE=True)
    def test_reconciliation_watermark_rotates_examined_rows_to_back(self):
        """Rotation pin: once every row in the window is watermarked, the next
        scan must present a DIFFERENT frontier — the failure mode being pinned
        is the same rows re-probed every sweep while the tail starves."""
        ids = [f"u1:row{i}" for i in range(4)]
        for i, sid in enumerate(ids):
            self._seed_active_source(sid, f"row{i}")

        first_window = [row["source_id"] for row in surreal_db.list_active_gcs_sources(limit=2)]
        self.assertEqual(len(first_window), 2)
        surreal_db.mark_sources_reconciled(first_window)

        second_window = [row["source_id"] for row in surreal_db.list_active_gcs_sources(limit=2)]
        # Strict rotation: no overlap between consecutive windows until the
        # whole corpus has had a turn.
        self.assertFalse(set(first_window) & set(second_window))

        surreal_db.mark_sources_reconciled(second_window)
        third_window = [row["source_id"] for row in surreal_db.list_active_gcs_sources(limit=2)]
        # Full cycle complete: the first rows come back around.
        self.assertEqual(sorted(third_window), sorted(first_window))

    @override_settings(SURREALDB_OFFLINE=True)
    def test_offline_reingest_preserves_reconciliation_watermark(self):
        """Parity pin: the live upsert is an UPSERT ... MERGE whose field list
        never names reconciled_at, so re-ingestion must not reset a row's
        rotation position."""
        self._seed_active_source("u1:doc")
        surreal_db.mark_sources_reconciled(["u1:doc"])
        before = surreal_offline_store.offline_korda_sources["u1:doc"].get("reconciled_at")
        self.assertIsNotNone(before)

        self._seed_active_source("u1:doc")  # same-content re-ingest
        after = surreal_offline_store.offline_korda_sources["u1:doc"].get("reconciled_at")
        self.assertEqual(after, before)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_mark_sources_reconciled_ignores_unknown_and_blank_ids(self):
        """The batch watermark write is best-effort rotation bookkeeping, not
        correctness-bearing: unknown or blank ids must not raise."""
        surreal_db.mark_sources_reconciled([])
        surreal_db.mark_sources_reconciled(["", "u1:missing"])

    @override_settings(SURREALDB_OFFLINE=False)
    def test_mark_sources_reconciled_surfaces_statement_errors(self):
        """run() returns ERR envelopes without raising; an unchecked response
        would let the watermark write fail silently — the exact silent-starvation
        class the field exists to close."""
        from unittest.mock import patch

        with (
            patch("extractor.surreal_db.run", return_value=[{"status": "ERR", "detail": "write conflict"}]),
            self.assertRaises(RuntimeError),
        ):
            surreal_db.mark_sources_reconciled(["u1:a"])

    @override_settings(SURREALDB_OFFLINE=True)
    def test_crystal_grounding_offline_verified_requires_owned_anchor(self):
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/x.pdf",
                sha256="aaa",
            )
        )
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=1,
                anchors=[{"anchor_id": "anc-1", "quote": "verbatim", "page_num": 1}],
            )
        )
        # Foreign owner's anchor must not ground a verified crystal.
        foreign = surreal_db.CrystalGrounding(
            crystal_id="c1",
            owner_id="u1",
            doc_slug="doc",
            title="T",
            summary="S",
            anchor_ids=["u1:doc:anc-1", "anc-missing"],
            status="verified",
        )
        crystal = surreal_db.create_crystal_with_provenance(foreign)
        self.assertEqual(crystal["status"], "verified")
        self.assertEqual(crystal["anchor_ids"], ["u1:doc:anc-1"])

        unanchored = surreal_db.create_crystal_with_provenance(
            surreal_db.CrystalGrounding(
                crystal_id="c2",
                owner_id="u1",
                doc_slug="doc",
                title="T2",
                summary="S2",
                anchor_ids=[],
                status="verified",
            )
        )
        self.assertEqual(unanchored["status"], "draft")

        # Parity with the live completeness rule: a mix of active and
        # superseded owned citations must downgrade to draft — owned-but-stale
        # evidence cannot wear the verified label even when active anchors remain.
        surreal_offline_store.offline_korda_anchors["u1:doc:anc-stale"] = {
            "anchor_id": "u1:doc:anc-stale",
            "owner_id": "u1",
            "doc_slug": "doc",
            "quote": "stale",
            "status": "superseded",
        }
        mixed = surreal_db.create_crystal_with_provenance(
            surreal_db.CrystalGrounding(
                crystal_id="c3",
                owner_id="u1",
                doc_slug="doc",
                title="T3",
                summary="S3",
                anchor_ids=["u1:doc:anc-1", "u1:doc:anc-stale"],
                status="verified",
            )
        )
        self.assertEqual(mixed["status"], "draft")

        with self.assertRaises(ValueError):
            surreal_db.create_crystal_with_provenance(
                surreal_db.CrystalGrounding(
                    crystal_id="c1",
                    owner_id="u2",
                    doc_slug="doc",
                    title="Hijack",
                    summary="Cross-owner crystal id reuse must fail.",
                    anchor_ids=[],
                    status="verified",
                )
            )

    @override_settings(SURREALDB_OFFLINE=True)
    def test_flagless_replay_preserves_stored_embedding_and_marks_debt(self):
        """Round-8 M3: an idempotent replay whose payload omits embedding keys
        must converge onto the stored vector state — never wipe the embedding
        or leave a vectorless anchor unmarked (invisible to the healing sweep)."""
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="sha-v1",
                version=1,
            )
        )
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=1,
                anchors=[{"quote": "embedded quote", "embedding": [0.1, 0.2, 0.3]}],
            )
        )
        stored = surreal_offline_store.offline_korda_anchors["u1:doc:v1:0"]
        self.assertEqual(stored.get("embedding"), [0.1, 0.2, 0.3])
        self.assertFalse(stored.get("embedding_pending"))

        # Flagless replay of the same batch (no embedding keys — the AUD-263
        # idempotent redelivery shape): stored vector state must survive.
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=1,
                anchors=[{"quote": "embedded quote"}],
            )
        )
        replayed = surreal_offline_store.offline_korda_anchors["u1:doc:v1:0"]
        self.assertEqual(replayed.get("embedding"), [0.1, 0.2, 0.3])
        self.assertFalse(replayed.get("embedding_pending"))

    @override_settings(SURREALDB_OFFLINE=True)
    def test_vectorless_anchor_is_marked_pending_for_the_sweep(self):
        """Round-8 M3: an anchor written without any embedding must carry
        embedding_pending=true so the backfill sweep can find it — never the
        manufactured invisible state (embedding NONE + pending false)."""
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="sha-v1",
                version=1,
            )
        )
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=1,
                anchors=[{"quote": "plain quote"}],
            )
        )
        stored = surreal_offline_store.offline_korda_anchors["u1:doc:v1:0"]
        self.assertIsNone(stored.get("embedding"))
        self.assertTrue(stored.get("embedding_pending"))

    @override_settings(SURREALDB_OFFLINE=True)
    def test_inline_embedding_clears_pending_debt(self):
        """A batch carrying a fresh inline embedding writes pending=false —
        the embedding-pass debt marker must never outlive the vector itself."""
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="sha-v1",
                version=1,
            )
        )
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=1,
                anchors=[{"quote": "q", "embedding": [0.9], "embedding_pending": True}],
            )
        )
        stored = surreal_offline_store.offline_korda_anchors["u1:doc:v1:0"]
        self.assertEqual(stored.get("embedding"), [0.9])
        self.assertFalse(stored.get("embedding_pending"))

    @override_settings(SURREALDB_OFFLINE=True)
    def test_changed_quote_drops_prior_vector_and_goes_pending(self):
        """CodeRabbit PRRT_kwDOTRHqtc7H1GcZ: positional anchor ids can map to
        different quotes across overlapping equal-generation deliveries. The
        earlier quote's vector must NOT survive under the later quote's text —
        that manufactures a misaligned embedding the backfill never repairs
        (it selects only embedding = NONE rows). The row must drop the vector
        and go pending so the sweep re-embeds the quote actually stored."""
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/raw/latest/u1/doc/a.pdf",
                sha256="sha-v1",
                version=1,
            )
        )
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=1,
                anchors=[{"quote": "original quote", "embedding": [0.1, 0.2]}],
            )
        )
        # Same positional id, DIFFERENT quote, no new embedding — the toxic shape.
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=1,
                anchors=[{"quote": "revised quote"}],
            )
        )
        replayed = surreal_offline_store.offline_korda_anchors["u1:doc:v1:0"]
        self.assertEqual(replayed.get("quote"), "revised quote")
        self.assertIsNone(replayed.get("embedding"))
        self.assertTrue(replayed.get("embedding_pending"))

    @override_settings(SURREALDB_OFFLINE=True)
    def test_record_attempt_offline_dedup_and_rating_update(self):
        surreal_db.save_exam_items(
            "u1",
            [
                {
                    "item_id": "item-1",
                    "topic": "T",
                    "difficulty": "Easy",
                    "item_format": "MCQ",
                    "stem": "Q?",
                    "choices": ["A", "B"],
                    "correct_answer": "A",
                }
            ],
        )
        attempt = surreal_db.ExamAttempt(
            attempt_id="att-1",
            session_id="sess-1",
            item_id="item-1",
            owner_id="u1",
            is_correct=True,
            rating=4,
        )
        self.assertTrue(surreal_db.record_attempt(attempt))
        # Idempotent: same session+item+owner is a no-op.
        self.assertFalse(surreal_db.record_attempt(attempt))
        self.assertEqual(len(surreal_offline_store.offline_korda_attempts), 1)

        updated = surreal_db.update_attempt_rating(session_id="sess-1", item_id="item-1", owner_id="u1", rating=2)
        self.assertIsNotNone(updated)
        self.assertEqual(updated["rating"], 2)
        self.assertIsNone(
            surreal_db.update_attempt_rating(session_id="sess-1", item_id="item-1", owner_id="u2", rating=1)
        )

    def test_round_half_up_mirrors_engine_tie_semantics(self):
        # SurrealDB math::round is half away from zero (engine-probed on 3.3.5:
        # round(2.5)=3); Python round() is banker's (round(2.5)=2). At exact
        # .5 stability ties the offline mirror must match production scheduling.
        from extractor.surreal.surreal_exam import _round_half_up

        self.assertEqual(_round_half_up(2.5), 3)
        self.assertEqual(_round_half_up(4.5), 5)
        self.assertEqual(_round_half_up(3.5), 4)
        self.assertEqual(_round_half_up(2.4), 2)
        self.assertEqual(_round_half_up(0.5), 1)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_record_attempt_offline_rejects_missing_or_foreign_item(self):
        # Mirror parity with the Surreal leg: $owned_item != NONE gates both
        # the CREATE and the return value, so attempts on absent or
        # foreign-owned items are refused rather than persisted.
        surreal_db.save_exam_items(
            "u1",
            [
                {
                    "item_id": "item-owned",
                    "topic": "T",
                    "difficulty": "Easy",
                    "item_format": "MCQ",
                    "stem": "Q?",
                    "choices": ["A", "B"],
                    "correct_answer": "A",
                }
            ],
        )
        for item_id, owner_id in (("item-missing", "u1"), ("item-owned", "u2")):
            self.assertFalse(
                surreal_db.record_attempt(
                    surreal_db.ExamAttempt(
                        attempt_id=f"att-{item_id}-{owner_id}",
                        session_id="sess-x",
                        item_id=item_id,
                        owner_id=owner_id,
                        is_correct=True,
                        rating=3,
                    )
                )
            )
        self.assertEqual(surreal_offline_store.offline_korda_attempts, [])

    @override_settings(SURREALDB_OFFLINE=True)
    def test_attempt_rating_update_requires_latest_attempt(self):
        surreal_db.save_exam_items(
            "u1",
            [
                {
                    "item_id": "item-1",
                    "topic": "T",
                    "difficulty": "Easy",
                    "item_format": "MCQ",
                    "stem": "Q?",
                    "choices": ["A", "B"],
                    "correct_answer": "A",
                }
            ],
        )
        surreal_db.record_attempt(
            surreal_db.ExamAttempt(
                attempt_id="att-old",
                session_id="sess-old",
                item_id="item-1",
                owner_id="u1",
                is_correct=True,
                rating=4,
            )
        )
        surreal_db.record_attempt(
            surreal_db.ExamAttempt(
                attempt_id="att-new",
                session_id="sess-new",
                item_id="item-1",
                owner_id="u1",
                is_correct=True,
                rating=3,
            )
        )
        self.assertIsNone(
            surreal_db.update_attempt_rating(session_id="sess-old", item_id="item-1", owner_id="u1", rating=1)
        )
        updated = surreal_db.update_attempt_rating(session_id="sess-new", item_id="item-1", owner_id="u1", rating=4)
        assert updated is not None, "latest attempt rating update should succeed"
        self.assertEqual(updated["rating"], 4)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_get_anchors_by_ids_offline_enriches_from_source(self):
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Source Title",
                mime_type="application/pdf",
                gcs_uri="gs://b/x.pdf",
                sha256="aaa",
            )
        )
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=1,
                anchors=[{"anchor_id": "anc-1", "quote": "q", "page_num": 2}],
            )
        )
        anchors = surreal_exam.get_anchors_by_ids("u1", ["u1:doc:anc-1"])
        self.assertIn("u1:doc:anc-1", anchors)
        self.assertEqual(anchors["u1:doc:anc-1"]["source_title"], "Source Title")
        self.assertEqual(anchors["u1:doc:anc-1"]["gcs_uri"], "gs://b/x.pdf")
        # Owner fencing: another tenant sees nothing.
        self.assertEqual(surreal_exam.get_anchors_by_ids("u2", ["u1:doc:anc-1"]), {})

    @override_settings(SURREALDB_OFFLINE=True)
    def test_offline_anchor_search_scopes_doc_slug_before_limiting(self):
        """The doc_slug scope must apply before ranking/limiting, mirroring the
        Surreal leg's WHERE clause — otherwise a global top-N crowds out every
        anchor of the requested document."""
        for slug, quotes in (
            ("doc-a", ["epigraphy epigraphy epigraphy epigraphy"] + ["epigraphy study"] * 11),
            ("doc-b", ["epigraphy inscriptions", "epigraphy analysis"]),
        ):
            surreal_db.upsert_source(
                surreal_db.SourceUpsert(
                    source_id=f"u1:{slug}",
                    doc_slug=slug,
                    owner_id="u1",
                    title=slug,
                    mime_type="application/pdf",
                    gcs_uri=f"gs://b/raw/latest/u1/{slug}/a.pdf",
                    sha256=f"sha-{slug}",
                    version=1,
                )
            )
            surreal_db.create_anchors_with_provenance(
                surreal_db.AnchorBatchWrite(
                    source_id=f"u1:{slug}",
                    doc_slug=slug,
                    owner_id="u1",
                    version=1,
                    anchors=[{"quote": q} for q in quotes],
                )
            )

        # doc-a saturates the global top-12 with higher-scoring matches; the
        # scoped query must still return doc-b's anchors, not an empty list.
        scoped = surreal_db.search_anchors_hybrid("epigraphy", owner_id="u1", limit=12, doc_slug="doc-b")
        self.assertEqual(len(scoped), 2)
        self.assertTrue(all(a["doc_slug"] == "doc-b" for a in scoped))

        unscoped = surreal_db.search_anchors_hybrid("epigraphy", owner_id="u1", limit=12)
        self.assertEqual(len(unscoped), 12)


@override_settings(SURREALDB_OFFLINE=True)
class OfflineOrderingParityTests(SimpleTestCase):
    """Round-16 HARNES-H5: recency/due-ordering parity with the live ORDER BY
    clauses — pre-fix the list legs returned insertion order, so over-limit
    slices served the wrong subset offline."""

    def setUp(self):
        surreal_offline_store.clear_all()

    def test_exam_items_order_due_first_with_never_scheduled_ahead(self):
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        surreal_offline_store.offline_korda_exam_items["exam_item:late"] = {
            "owner_id": "owner-o",
            "difficulty": "easy",
            "marker": "late",
            "fsrs_due_at": now + timedelta(days=5),
        }
        surreal_offline_store.offline_korda_exam_items["exam_item:never"] = {
            "owner_id": "owner-o",
            "difficulty": "easy",
            "marker": "never",
            "fsrs_due_at": None,
        }
        surreal_offline_store.offline_korda_exam_items["exam_item:soon"] = {
            "owner_id": "owner-o",
            "difficulty": "easy",
            "marker": "soon",
            "fsrs_due_at": now - timedelta(days=1),
        }
        rows = surreal_exam.list_exam_items("owner-o", due_only=False, limit=10)
        # Never-scheduled first (most due in both legs), then overdue, then future-due.
        self.assertEqual([r.get("marker") for r in rows], ["never", "soon", "late"])

    def test_crystals_order_updated_at_desc(self):
        from datetime import UTC, datetime, timedelta

        from extractor.surreal import surreal_provenance_crystals

        now = datetime.now(UTC)
        for cid, age in (("crystal:old", timedelta(days=3)), ("crystal:new", timedelta(hours=1))):
            surreal_offline_store.offline_korda_crystals[cid] = {
                "crystal_id": cid,
                "owner_id": "owner-o",
                "status": "draft",
                "anchor_ids": [],
                "updated_at": now - age,
            }
        rows = surreal_provenance_crystals.list_crystals_for_user("owner-o", status="draft", limit=10)
        self.assertEqual([r.get("crystal_id") for r in rows], ["crystal:new", "crystal:old"])
