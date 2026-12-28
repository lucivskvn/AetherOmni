"""Offline-mode parity tests for the surreal_documents write paths.

The offline ORM legs must reproduce the SurrealQL update legs exactly:
task-identity fencing on every worker-context write shape, and the None
no-write sentinel when a concurrent delete interleaves with the atomic
update/read sequence.
"""

from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase, override_settings

from extractor import surreal_db
from extractor.models import SourceDocument


@override_settings(SURREALDB_OFFLINE=True)
class UpdateDocumentWorkerOfflineTests(TestCase):
    """_update_document_worker_offline re-fetch guard parity (L8a)."""

    def test_refetch_after_update_survives_concurrent_delete(self):
        """A delete landing between the atomic update and the re-read must
        yield the None no-write sentinel — the same guard
        _cas_update_document_offline and claim_document_for_processing
        already carry — not crash the worker with DoesNotExist."""
        doc = SourceDocument.objects.create(
            original_filename="vanishing.pdf",
            file_hash="vanishing-hash",
            status="EXTRACTING",
        )
        # Simulate the delete interleaving: the UPDATE lands (1 row), then the
        # re-read finds the row gone. Patching the manager's get reproduces
        # exactly that race inside a single-threaded test.
        with patch.object(SourceDocument.objects, "get", side_effect=SourceDocument.DoesNotExist):
            result = surreal_db.update_document(str(doc.uuid), {"error_message": "stage blew up"})
        self.assertIsNone(result)


@override_settings(SURREALDB_OFFLINE=True)
class UpdateDocumentOfflineTaskFenceTests(TestCase):
    """select_for_update leg task-identity fence parity (L8b).

    When the payload carries cancel_requested the offline leg takes the
    transaction path; the Surreal leg fences that write on the worker task
    identity unconditionally, so the offline mirror must apply the same
    cloud_task_name/cancel guards whenever a task context is active.
    """

    def _make_doc(self, *, cloud_task_name="task-A", cancel_requested=False):
        return SourceDocument.objects.create(
            original_filename="fenced.pdf",
            file_hash="fenced-hash",
            status="EXTRACTING",
            cloud_task_name=cloud_task_name,
            cancel_requested=cancel_requested,
        )

    def test_matching_identity_write_lands(self):
        doc = self._make_doc()
        token = surreal_db.document_task_name.set("task-A")
        try:
            result = surreal_db.update_document(str(doc.uuid), {"cancel_requested": False, "error_message": "x"})
        finally:
            surreal_db.document_task_name.reset(token)
        self.assertIsNotNone(result)
        doc.refresh_from_db()
        self.assertEqual(doc.error_message, "x")

    def test_mismatched_identity_write_rejected(self):
        """Without the fence mirror this write lands — the discriminating
        failure this pin exists to catch: a superseded worker must not write
        a document now owned by the replacement task."""
        doc = self._make_doc()
        token = surreal_db.document_task_name.set("task-B")
        try:
            result = surreal_db.update_document(str(doc.uuid), {"cancel_requested": False, "error_message": "x"})
        finally:
            surreal_db.document_task_name.reset(token)
        self.assertIsNone(result)
        doc.refresh_from_db()
        self.assertEqual(doc.error_message, "")

    def test_cancelled_row_rejects_worker_write_even_with_matching_identity(self):
        """The cancel half of the fence: cancel_requested rows reject worker
        writes regardless of identity, mirroring cancel_requested != true in
        the Surreal leg's fence fragment."""
        doc = self._make_doc(cancel_requested=True)
        token = surreal_db.document_task_name.set("task-A")
        try:
            result = surreal_db.update_document(str(doc.uuid), {"cancel_requested": False, "error_message": "x"})
        finally:
            surreal_db.document_task_name.reset(token)
        self.assertIsNone(result)
        doc.refresh_from_db()
        # The cancelled marker and the empty error message both survive.
        self.assertTrue(doc.cancel_requested)
        self.assertEqual(doc.error_message, "")

    def test_unfenced_write_lands_without_task_context(self):
        """Non-task callers stay unfenced, as online: with no task identity in
        the context the write applies regardless of the row's owner task."""
        doc = self._make_doc()
        token = surreal_db.document_task_name.set("")
        try:
            result = surreal_db.update_document(str(doc.uuid), {"cancel_requested": False, "error_message": "x"})
        finally:
            surreal_db.document_task_name.reset(token)
        self.assertIsNotNone(result)
        doc.refresh_from_db()
        self.assertEqual(doc.error_message, "x")

    def test_missing_row_returns_none_not_exception(self):
        token = surreal_db.document_task_name.set("task-A")
        try:
            result = surreal_db.update_document("999e4567-e89b-12d3-a456-426614174000", {"cancel_requested": False})
        finally:
            surreal_db.document_task_name.reset(token)
        self.assertIsNone(result)


@override_settings(SURREALDB_OFFLINE=True)
class SweepBoundOfflineTests(TestCase):
    """Round-14 OPS-F3 pins: hourly sweeps bounded oldest-first so a backlog
    converges over passes instead of overrunning the Scheduler deadline."""

    def _expired_doc(self, name, hours_ago):
        from django.utils import timezone

        doc = SourceDocument.objects.create(
            original_filename=name,
            file_hash=f"hash-{name}",
            status="COMPLETED",
            expires_at=timezone.now() - timezone.timedelta(hours=hours_ago),
        )
        return doc

    def test_expired_sweep_bounded_and_oldest_first(self):
        from extractor.surreal.surreal_documents import EXPIRED_DOCUMENT_SWEEP_LIMIT

        # Create more rows than the batch ceiling with staggered expiries.
        for i in range(EXPIRED_DOCUMENT_SWEEP_LIMIT + 5):
            self._expired_doc(f"exp-{i}.pdf", hours_ago=100 - i * 0.01)
        rows = surreal_db.list_expired_documents(__import__("django.utils", fromlist=["timezone"]).timezone.now())
        self.assertEqual(len(rows), EXPIRED_DOCUMENT_SWEEP_LIMIT)
        # Oldest expiry first: the leading row must be the longest-expired one.
        expiries = [str(r.get("original_filename") or "") for r in rows]
        self.assertEqual(expiries[0], "exp-0.pdf")

    def test_expired_sweep_sql_shape_carries_bound(self):
        # The SurrealQL leg must carry ORDER BY + LIMIT — a regression to the
        # unbounded form reopens the deadline hazard even if the offline leg
        # stays correct.
        import inspect

        from extractor.surreal import surreal_documents

        source = inspect.getsource(surreal_documents.list_expired_documents)
        self.assertIn("ORDER BY expires_at ASC LIMIT $limit", source)
        stale_source = inspect.getsource(surreal_documents.list_stale_documents)
        self.assertIn("ORDER BY updated_at ASC LIMIT $limit", stale_source)


@override_settings(SURREALDB_OFFLINE=True)
class OfflineProvenanceCascadeTests(TestCase):
    """Round-16 HARNES-H2: offline delete must mirror the live provenance
    cascade — active anchors supersede, citing verified crystals downgrade,
    and source rows tombstone. Pre-fix the offline delete dropped only chunks
    and the ORM row, so deleted content kept serving verbatim quotes in tests
    while production tombstoned it."""

    def _seed_lineage(self, *, sha="deadbeef-hash", owner=""):
        from extractor.surreal import surreal_offline_store

        surreal_offline_store.offline_korda_sources.clear()
        surreal_offline_store.offline_korda_anchors.clear()
        surreal_offline_store.offline_korda_crystals.clear()
        surreal_offline_store.offline_korda_sources["source:1"] = {
            "source_id": "source:1",
            "sha256": sha,
            "owner_id": owner,
            "status": "active",
            "version": 1,
        }
        surreal_offline_store.offline_korda_anchors["anchor:1"] = {
            "anchor_id": "anchor:1",
            "source_id": "source:1",
            "owner_id": owner,
            "status": "active",
            "version": 1,
        }
        surreal_offline_store.offline_korda_crystals["crystal:1"] = {
            "crystal_id": "crystal:1",
            "owner_id": owner,
            "status": "verified",
            "anchor_ids": ["anchor:1"],
        }

    def test_delete_supersedes_anchors_sources_and_downgrades_crystals(self):
        self._seed_lineage(sha="cascade-hash")
        doc = SourceDocument.objects.create(
            original_filename="cascade.pdf",
            file_hash="cascade-hash",
            status="COMPLETED",
        )
        surreal_db.delete_document(str(doc.uuid))
        from extractor.surreal import surreal_offline_store

        self.assertEqual(surreal_offline_store.offline_korda_anchors["anchor:1"]["status"], "superseded")
        self.assertEqual(surreal_offline_store.offline_korda_sources["source:1"]["status"], "superseded")
        self.assertEqual(surreal_offline_store.offline_korda_crystals["crystal:1"]["status"], "draft")

    def test_delete_leaves_foreign_lineage_untouched(self):
        # Owner keying mirrors the live transaction exactly: a same-hash
        # lineage under a different owner is a separate corpus and must not
        # tombstone.
        self._seed_lineage(sha="cascade-hash", owner="owner-x")
        doc = SourceDocument.objects.create(
            original_filename="cascade.pdf",
            file_hash="cascade-hash",
            status="COMPLETED",
        )
        surreal_db.delete_document(str(doc.uuid))
        from extractor.surreal import surreal_offline_store

        self.assertEqual(surreal_offline_store.offline_korda_anchors["anchor:1"]["status"], "active")
        self.assertEqual(surreal_offline_store.offline_korda_crystals["crystal:1"]["status"], "verified")


@override_settings(SURREALDB_OFFLINE=True)
class ModelToDictProjectionParityTests(TestCase):
    """Round-16 HARNES-H3/H6: the offline projections must carry the keys
    every online row carries — absent keys are the DOCLIFE-F1 crash class
    for direct readers and silently degrade citation metadata."""

    def test_document_projection_carries_bibliographic_and_token_fields(self):
        doc = SourceDocument.objects.create(
            original_filename="biblio.pdf",
            file_hash="biblio-hash",
            status="COMPLETED",
            publisher="ACM",
            publication_year="2024",
            license_type="CC-BY",
            doi="10.0000/test",
        )
        projected = surreal_db.model_to_dict(doc)
        for key in ("publisher", "publication_year", "license_type", "doi", "input_tokens", "output_tokens"):
            self.assertIn(key, projected)
        self.assertEqual(projected["publisher"], "ACM")
        self.assertEqual(projected["publication_year"], "2024")
        self.assertEqual(projected["license_type"], "CC-BY")
        self.assertEqual(projected["doi"], "10.0000/test")

    def test_settings_projection_carries_csrf_trusted_origins(self):
        from extractor.models import SystemSettings

        settings_obj = SystemSettings.objects.create(monthly_budget_usd=5)
        projected = surreal_db.settings_to_dict(settings_obj)
        self.assertIn("csrf_trusted_origins", projected)

    def test_offline_statuses_order_is_total_under_timestamp_ties(self):
        # Round-17 DASHPOLL-F6: the probe-window prefix invariant depends on a
        # total ordering. Two documents sharing a created_at must serialize
        # deterministically — production orders created_at DESC, id DESC, so
        # the offline path must match or a boundary tie can diverge between
        # the limited probe and the unbounded read.
        from django.utils import timezone as tz

        stamp = tz.now()
        first = SourceDocument.objects.create(
            original_filename="tie-a.txt", file_hash="tie-hash-a", status="COMPLETED", created_at=stamp
        )
        second = SourceDocument.objects.create(
            original_filename="tie-b.txt", file_hash="tie-hash-b", status="COMPLETED", created_at=stamp
        )
        from extractor.surreal import surreal_documents

        # Force bit-identical stored timestamps — auto_now_add resolution can
        # otherwise separate the two creates, letting the test pass without
        # ever exercising the tiebreaker (CodeRabbit on #629).
        SourceDocument.objects.filter(pk__in=[first.pk, second.pk]).update(created_at=stamp)

        rows = surreal_documents.list_document_statuses(user_id=None, limit=None)
        positions = {row["id"]: idx for idx, row in enumerate(rows)}
        self.assertIn(first.pk, positions)
        self.assertIn(second.pk, positions)
        # The exact descending-ID contract: the later-created (higher-id) row
        # must precede the earlier one under a timestamp tie — removal of the
        # -id tiebreaker fails this assertion, not just repeatability.
        self.assertLess(positions[second.pk], positions[first.pk])
        # Totality: repeated reads must produce the identical sequence — the
        # invariant the window contract actually consumes.
        rows_again = surreal_documents.list_document_statuses(user_id=None, limit=None)
        self.assertEqual([r["id"] for r in rows], [r["id"] for r in rows_again])
