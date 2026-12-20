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
    def test_reingest_supersession_downgrades_verified_crystals(self):
        """A verified crystal grounded on v1 anchors must drop to draft when a
        v2 re-ingest supersedes its grounding — the same invariant the deletion
        cascade enforces. Versioned fallback ids leave the v1 row superseded.
        """
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/x.pdf",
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
                anchors=[{"quote": "v1 quote"}],
            )
        )
        crystal = surreal_db.create_crystal_with_provenance(
            surreal_db.CrystalGrounding(
                crystal_id="c1",
                owner_id="u1",
                doc_slug="doc",
                title="T",
                summary="S",
                anchor_ids=["u1:doc:v1:0"],
                status="verified",
            )
        )
        self.assertEqual(crystal["status"], "verified")

        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/x.pdf",
                sha256="sha-v2",
                version=2,
            )
        )
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=2,
                anchors=[{"quote": "v2 quote"}],
            )
        )
        self.assertEqual(surreal_offline_store.offline_korda_crystals["c1"]["status"], "draft")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_reingest_downgrades_crystal_even_when_anchor_id_survives(self):
        """The sharpest case: a model-supplied anchor id reused verbatim by the
        v2 batch ends the transaction active again — yet the crystal verified
        against the v1 extraction must still downgrade, because verification is
        bound to the superseded extraction rather than to the surviving id.
        """
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/x.pdf",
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
                anchors=[{"anchor_id": "anc-shared", "quote": "v1 wording"}],
            )
        )
        crystal = surreal_db.create_crystal_with_provenance(
            surreal_db.CrystalGrounding(
                crystal_id="c1",
                owner_id="u1",
                doc_slug="doc",
                title="T",
                summary="S",
                anchor_ids=["u1:doc:anc-shared"],
                status="verified",
            )
        )
        self.assertEqual(crystal["status"], "verified")

        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/x.pdf",
                sha256="sha-v2",
                version=2,
            )
        )
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=2,
                anchors=[{"anchor_id": "anc-shared", "quote": "v2 reworded"}],
            )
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
            surreal_db.upsert_source(
                surreal_db.SourceUpsert(
                    source_id=f"u1:{slug}",
                    doc_slug=slug,
                    owner_id="u1",
                    title="Doc",
                    mime_type="application/pdf",
                    gcs_uri="gs://b/x.pdf",
                    sha256=sha,
                    version=1,
                )
            )
            surreal_db.create_anchors_with_provenance(
                surreal_db.AnchorBatchWrite(
                    source_id=f"u1:{slug}",
                    doc_slug=slug,
                    owner_id="u1",
                    version=1,
                    anchors=[{"quote": f"{slug} quote"}],
                )
            )
        other_crystal = surreal_db.create_crystal_with_provenance(
            surreal_db.CrystalGrounding(
                crystal_id="c-other",
                owner_id="u1",
                doc_slug="other",
                title="T",
                summary="S",
                anchor_ids=["u1:other:v1:0"],
                status="verified",
            )
        )
        self.assertEqual(other_crystal["status"], "verified")

        # Re-ingest only the "doc" lineage at v2.
        surreal_db.upsert_source(
            surreal_db.SourceUpsert(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                title="Doc",
                mime_type="application/pdf",
                gcs_uri="gs://b/x.pdf",
                sha256="sha-v2",
                version=2,
            )
        )
        surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id="u1:doc",
                doc_slug="doc",
                owner_id="u1",
                version=2,
                anchors=[{"quote": "v2 quote"}],
            )
        )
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
