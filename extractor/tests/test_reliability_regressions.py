"""Regression coverage for cancellation, durable delivery, and complete UI snapshots."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

from django.contrib.auth.models import User
from django.db import OperationalError, close_old_connections
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from google.api_core.exceptions import NotFound

import extractor.tasks.cloud_tasks as cloud_tasks
import extractor.tasks.task_handlers as task_handlers
from extractor import surreal_db
from extractor.models import SourceDocument
from extractor.surreal import surreal_documents
from extractor.tasks.stage_results import Stage1Result
from extractor.views import (
    DocumentRAGSearchView,
    SFTDatasetPreviewView,
)
from extractor.views.view_upload import _find_existing_doc_by_hash


@override_settings(SURREALDB_OFFLINE=True)
class OfflineAtomicWriteTests(TransactionTestCase):
    def _separate_connection(self, operation):
        def run():
            close_old_connections()
            try:
                return operation()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(run).result()

    def test_worker_update_skips_cancelled_row_from_separate_connection(self):
        doc = SourceDocument.objects.create(
            original_filename="cancelled.txt", status="EXTRACTING", cloud_task_name="task-1"
        )
        SourceDocument.objects.filter(pk=doc.pk).update(cancel_requested=True)

        # ContextVars do not cross threads, so the worker task identity must be
        # set inside the connection that performs the fenced write.
        def fenced_update():
            token = surreal_db.document_task_name.set("task-1")
            try:
                return surreal_db.update_document(str(doc.uuid), {"status": "REFINING"})
            finally:
                surreal_db.document_task_name.reset(token)

        result = self._separate_connection(fenced_update)

        self.assertIsNone(result)
        doc.refresh_from_db()
        self.assertEqual(doc.status, "EXTRACTING")

    def test_unresolvable_owner_id_keeps_existing_owner_on_both_paths(self):
        owner = User.objects.create_user(username="doc-owner", password="unused")
        doc = SourceDocument.objects.create(original_filename="owned.txt", status="READY", uploaded_by=owner)

        # Bulk .update() path: an unresolvable truthy owner id must omit the
        # key (keep-on-miss) rather than clear uploaded_by to NULL.
        result = surreal_db.update_document(str(doc.uuid), {"uploaded_by_id": 999999, "status": "READY"})
        self.assertIsNotNone(result)
        doc.refresh_from_db()
        self.assertEqual(doc.uploaded_by_id, owner.id)

        # Cancel-requested instance path resolves the same input to keep-old.
        surreal_db.update_document(str(doc.uuid), {"uploaded_by_id": 999999, "cancel_requested": True})
        doc.refresh_from_db()
        self.assertEqual(doc.uploaded_by_id, owner.id)
        self.assertTrue(doc.cancel_requested)

    def test_processing_claim_clears_reembed_marker(self):
        # Mirrors the Surreal leg: claiming for full extraction atomically
        # clears pending_operation, so a crashed-then-completed document cannot
        # later satisfy list_stale_documents' reembed leg and re-spend work.
        doc = SourceDocument.objects.create(
            original_filename="reembed-then-full.txt", status="PENDING", pending_operation="reembed"
        )

        claimed = surreal_db.claim_document_for_processing(str(doc.uuid))

        self.assertIsNotNone(claimed)
        doc.refresh_from_db()
        self.assertEqual(doc.status, "EXTRACTING")
        self.assertEqual(doc.pending_operation, "")

    def test_update_document_rejects_malformed_expires_at(self):
        # Mirrors the Surreal leg's <datetime> cast: malformed input must fail
        # the write — silently coercing to NULL would strip the GDPR expiry
        # while the caller believes it was applied.
        from datetime import UTC, datetime

        doc = SourceDocument.objects.create(original_filename="expiry.txt", status="READY")
        valid = datetime(2030, 1, 1, tzinfo=UTC)
        result = surreal_db.update_document(str(doc.uuid), {"expires_at": valid})
        self.assertIsNotNone(result)
        doc.refresh_from_db()
        self.assertEqual(doc.expires_at, valid)

        with self.assertRaises(ValueError):
            surreal_db.update_document(str(doc.uuid), {"expires_at": "not-a-date-at-all"})
        doc.refresh_from_db()
        self.assertEqual(doc.expires_at, valid)

    def test_stage1_update_skips_cancelled_row_from_separate_connection(self):
        from extractor import tasks

        doc = SourceDocument.objects.create(original_filename="cancelled.txt", status="EXTRACTING")
        SourceDocument.objects.filter(pk=doc.pk).update(cancel_requested=True)
        stage1_result = Stage1Result(
            raw_markdown="content",
            doc_type="TEXT",
            page_count=1,
            cost_usd=Decimal("0"),
            input_tokens=1,
            output_tokens=2,
        )

        _, saved = self._separate_connection(
            lambda: tasks.tasks_entry._save_stage1_offline(str(doc.uuid), {}, stage1_result)
        )

        self.assertFalse(saved)
        doc.refresh_from_db()
        self.assertEqual(doc.raw_markdown, "")

    def test_sqlite_lock_retry_is_bounded(self):
        operation = MagicMock(side_effect=[OperationalError("database is locked"), "saved"])
        with patch("time.sleep") as sleep:
            self.assertEqual(surreal_documents.retry_sqlite_lock(operation), "saved")
        self.assertEqual(operation.call_count, 2)
        sleep.assert_called_once_with(0.05)


class DashboardReliabilityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(username="reliability-admin", password="test-password")
        self.client.force_login(self.user)

    def test_status_snapshot_includes_documents_beyond_previous_limit(self):
        SourceDocument.objects.bulk_create(
            [SourceDocument(original_filename=f"document-{i}.txt", uploaded_by=self.user) for i in range(102)]
        )
        response = self.client.get("/api/documents/status/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["documents_complete"])
        self.assertEqual(len(data["documents"]), 102)
        # R9-4: the poll ids cover every rendered row — the old 50-row cap
        # silently excluded rows 51+ from ever triggering their render reload.
        self.assertEqual(len(data["dashboard_document_ids"]), 102)
        self.assertEqual(data["stats"]["total_docs_count"], 102)

    def test_dashboard_flags_incomplete_spend_when_ledger_read_fails(self):
        from extractor.views import view_dashboard

        request = RequestFactory().get("/dashboard/")
        request.user = self.user
        request.session = {}
        agg = {
            "total_cost": Decimal("0"),
            "total_in": 0,
            "total_out": 0,
            "total_pages": 0,
            "status_counts": {},
            "monthly_cost": Decimal("0"),
        }
        with (
            patch("extractor.views.view_dashboard.is_offline", return_value=False),
            patch("extractor.views.view_dashboard.get_unbounded_doc_aggregates", return_value=agg),
            patch(
                "extractor.models.MonthlySpendLog.total_for_month_detail",
                return_value=(Decimal("0"), False),
            ),
            patch("extractor.surreal_db.list_document_statuses", return_value=[]),
            patch(
                "extractor.surreal_db.monthly_budget_evaluation",
                return_value=SimpleNamespace(live_spent=Decimal("0"), deleted_spent=Decimal("0"), cap=Decimal("10.0")),
            ),
        ):
            stats = view_dashboard._get_dashboard_stats(request)
        self.assertTrue(stats["spend_read_incomplete"])

    def test_dashboard_includes_ledger_amount_from_single_read(self):
        """The ledger amount and its completeness must come from one read:
        a failed ``total_for_month`` leg can no longer be masked by a
        succeeding probe whose amount was discarded."""
        from extractor.views import view_dashboard

        request = RequestFactory().get("/dashboard/")
        request.user = self.user
        request.session = {}
        agg = {
            "total_cost": Decimal("0"),
            "total_in": 0,
            "total_out": 0,
            "total_pages": 0,
            "status_counts": {},
            "monthly_cost": Decimal("0"),
        }
        with (
            patch("extractor.views.view_dashboard.is_offline", return_value=False),
            patch("extractor.views.view_dashboard.get_unbounded_doc_aggregates", return_value=agg),
            patch(
                "extractor.models.MonthlySpendLog.total_for_month_detail",
                return_value=(Decimal("12.5"), True),
            ),
            patch("extractor.surreal_db.list_document_statuses", return_value=[]),
            patch(
                "extractor.surreal_db.monthly_budget_evaluation",
                return_value=SimpleNamespace(live_spent=Decimal("0"), deleted_spent=Decimal("0"), cap=Decimal("10.0")),
            ),
        ):
            stats = view_dashboard._get_dashboard_stats(request)
        self.assertEqual(stats["monthly_spent"], Decimal("12.5"))
        self.assertFalse(stats["spend_read_incomplete"])
        self.assertTrue(stats["budget_exceeded"])

    def test_dashboard_monthly_spend_uses_global_live_total(self):
        """The budget card must mirror global enforcement: live spend comes
        from the shared monthly-budget evaluation, which sums across ALL
        documents (no actor scoping), not a per-actor aggregate, or
        budget_exceeded diverges from the worker gate and pre-check."""
        from extractor.views import view_dashboard

        request = RequestFactory().get("/dashboard/")
        request.user = self.user
        request.session = {}
        agg = {
            "total_cost": Decimal("0"),
            "total_in": 0,
            "total_out": 0,
            "total_pages": 0,
            "status_counts": {},
        }
        with (
            patch("extractor.views.view_dashboard.is_offline", return_value=False),
            patch("extractor.views.view_dashboard.get_unbounded_doc_aggregates", return_value=agg),
            patch(
                "extractor.models.MonthlySpendLog.total_for_month_detail",
                return_value=(Decimal("0"), True),
            ),
            patch("extractor.surreal_db.list_document_statuses", return_value=[]),
            patch(
                "extractor.surreal_db.monthly_budget_evaluation",
                return_value=SimpleNamespace(
                    live_spent=Decimal("7.5"), deleted_spent=Decimal("0"), cap=Decimal("10.0")
                ),
            ) as mock_eval,
        ):
            stats = view_dashboard._get_dashboard_stats(request)
        mock_eval.assert_called_once()
        self.assertEqual(stats["monthly_spent"], Decimal("7.5"))

    def test_total_for_month_detail_reports_ledger_leg_completeness(self):
        from extractor.models import MonthlySpendLog

        with (
            patch("extractor.models.is_offline", return_value=False),
            patch("extractor.surreal_db.kv_cache_get", return_value=None),
            patch("extractor.surreal_db.monthly_spend_ledger_total", return_value={"cost_usd": 12.0}),
        ):
            total, complete = MonthlySpendLog.total_for_month_detail(2026, 1)
        self.assertEqual(total, Decimal("12.0"))
        self.assertTrue(complete)

        with (
            patch("extractor.models.is_offline", return_value=False),
            patch("extractor.surreal_db.kv_cache_get", return_value=None),
            patch("extractor.surreal_db.monthly_spend_ledger_total", return_value=None),
        ):
            total, complete = MonthlySpendLog.total_for_month_detail(2026, 1)
        self.assertEqual(total, Decimal("0.0"))
        self.assertFalse(complete)

    def test_total_for_month_detail_offline_read_failure_is_incomplete(self):
        """A failed ORM spend read must not report a verified zero total."""
        from extractor.models import MonthlySpendLog

        with (
            patch("extractor.models.is_offline", return_value=True),
            patch("extractor.models.MonthlySpendLog.objects") as mock_objects,
        ):
            mock_objects.filter.side_effect = OperationalError("db down")
            total, complete = MonthlySpendLog.total_for_month_detail(2026, 1)
        self.assertEqual(total, Decimal("0.0"))
        self.assertFalse(complete)

        with (
            patch("extractor.models.is_offline", return_value=True),
            patch("extractor.models.MonthlySpendLog.objects") as mock_objects,
        ):
            mock_objects.filter.return_value.first.return_value = None
            total, complete = MonthlySpendLog.total_for_month_detail(2026, 1)
        self.assertEqual(total, Decimal("0.0"))
        self.assertTrue(complete)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_offline_cas_update_rechecks_worker_task_fence(self):
        """Offline CAS must mirror the Surreal task-name fence: a superseded
        worker cannot restore a document now owned by its retry."""
        doc = SourceDocument.objects.create(
            original_filename="cas-fenced.txt",
            status="EMBEDDING",
            cloud_task_name="current",
            pending_operation="reembed",
        )
        token = surreal_db.document_task_name.set("stale")
        try:
            rejected = surreal_db.update_document_cas(
                str(doc.uuid),
                {"status": "COMPLETED", "pending_operation": ""},
                allowed_statuses=["EMBEDDING"],
                allowed_pending_operations=["reembed"],
            )
        finally:
            surreal_db.document_task_name.reset(token)
        self.assertIsNone(rejected)
        doc.refresh_from_db()
        self.assertEqual(doc.status, "EMBEDDING")
        self.assertEqual(doc.pending_operation, "reembed")

        token = surreal_db.document_task_name.set("current")
        try:
            accepted = surreal_db.update_document_cas(
                str(doc.uuid),
                {"status": "COMPLETED", "pending_operation": ""},
                allowed_statuses=["EMBEDDING"],
                allowed_pending_operations=["reembed"],
            )
        finally:
            surreal_db.document_task_name.reset(token)
        self.assertIsNotNone(accepted)
        doc.refresh_from_db()
        self.assertEqual(doc.status, "COMPLETED")

    def test_export_lock_release_only_deletes_own_token(self):
        """An expired export lock reclaimed by a newer export must not be
        deleted by the stale owner's release."""
        from extractor.views import view_exports

        request = RequestFactory().post("/exports/zip/")
        request.user = self.user
        state, token = view_exports._acquire_export_lock(request)
        self.assertEqual(state, view_exports._EXPORT_LOCK_ACQUIRED)
        self.assertTrue(token)

        # A foreign token must not remove the live lock.
        view_exports._release_export_lock(request, "someone-elses-token")
        state2, _ = view_exports._acquire_export_lock(request)
        self.assertEqual(state2, view_exports._EXPORT_LOCK_BUSY)

        # The owner's token releases it.
        view_exports._release_export_lock(request, token)
        state3, token3 = view_exports._acquire_export_lock(request)
        self.assertEqual(state3, view_exports._EXPORT_LOCK_ACQUIRED)
        view_exports._release_export_lock(request, token3)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_offline_export_lock_release_is_serialized_with_acquire(self):
        """The offline compare-and-delete must hold the same mutex as acquire,
        so a replacement owner's cache.add cannot slip between get and delete."""
        from extractor.views import view_exports

        request = RequestFactory().post("/exports/zip/")
        request.user = self.user
        state, token = view_exports._acquire_export_lock(request)
        self.assertEqual(state, view_exports._EXPORT_LOCK_ACQUIRED)
        self.assertTrue(token)

        view_exports._OFFLINE_EXPORT_LOCK_MUTEX.acquire()
        started = threading.Event()
        finished = threading.Event()
        worker = None

        def release():
            started.set()
            view_exports._release_export_lock(request, token)
            finished.set()

        try:
            worker = threading.Thread(target=release)
            worker.start()
            self.assertTrue(started.wait(5))
            # While the mutex is held the release cannot complete its
            # compare-and-delete, so it cannot delete a replacement lock.
            self.assertFalse(finished.wait(0.3))
        finally:
            # Always release the mutex and reap the worker: a failed assertion
            # must report the failure, not hang every later export-lock test
            # on a permanently held mutex.
            try:
                view_exports._OFFLINE_EXPORT_LOCK_MUTEX.release()
            except RuntimeError:
                pass
            if worker is not None:
                worker.join(5)
        self.assertTrue(finished.wait(5))

        state2, token2 = view_exports._acquire_export_lock(request)
        self.assertEqual(state2, view_exports._EXPORT_LOCK_ACQUIRED)
        view_exports._release_export_lock(request, token2)

    def test_reembedding_claim_rejects_stale_cancelled_and_duplicate_deliveries(self):
        doc = SourceDocument.objects.create(
            original_filename="edit.txt", cloud_task_name="current", pending_operation="reembed"
        )
        token = surreal_db.document_task_name.set("stale")
        try:
            self.assertIsNone(surreal_db.claim_document_for_reembedding(str(doc.uuid)))
            surreal_db.document_task_name.set("current")
            doc.cancel_requested = True
            doc.save()
            self.assertIsNone(surreal_db.claim_document_for_reembedding(str(doc.uuid)))
            doc.cancel_requested = False
            doc.save()
            self.assertEqual(surreal_db.claim_document_for_reembedding(str(doc.uuid))["status"], "EMBEDDING")
            self.assertIsNone(surreal_db.claim_document_for_reembedding(str(doc.uuid)))
        finally:
            surreal_db.document_task_name.reset(token)

    def test_reembedding_claim_allows_legacy_delivery_without_task_name(self):
        doc = SourceDocument.objects.create(
            original_filename="legacy-edit.txt", status="COMPLETED", pending_operation="reembed"
        )
        self.assertEqual(surreal_db.claim_document_for_reembedding(str(doc.uuid))["status"], "EMBEDDING")

    def test_reembedding_claim_rejects_document_without_reembed_marker(self):
        # A duplicate at-least-once delivery arriving after the first run
        # cleared pending_operation must not re-claim and re-spend embeddings.
        doc = SourceDocument.objects.create(original_filename="consumed.txt", status="COMPLETED")
        self.assertIsNone(surreal_db.claim_document_for_reembedding(str(doc.uuid)))

    def test_reembedding_claim_allows_completed_document_with_current_task_identity(self):
        doc = SourceDocument.objects.create(
            original_filename="queued-edit.txt",
            status="COMPLETED",
            cloud_task_name="current",
            pending_operation="reembed",
        )
        token = surreal_db.document_task_name.set("current")
        try:
            claimed = surreal_db.claim_document_for_reembedding(str(doc.uuid))
        finally:
            surreal_db.document_task_name.reset(token)

        self.assertEqual(claimed["status"], "EMBEDDING")

    def test_processing_claim_transitions_pending_to_extracting_once(self):
        doc = SourceDocument.objects.create(original_filename="pending.txt", status="PENDING")

        claimed = surreal_db.claim_document_for_processing(str(doc.uuid))

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["status"], "EXTRACTING")
        doc.refresh_from_db()
        self.assertEqual(doc.status, "EXTRACTING")
        # The status guard makes the claim single-winner: a duplicate
        # at-least-once delivery finds no PENDING row left to claim.
        self.assertIsNone(surreal_db.claim_document_for_processing(str(doc.uuid)))

    def test_processing_claim_rejects_cancelled_non_pending_and_unknown(self):
        cancelled = SourceDocument.objects.create(
            original_filename="cancelled.txt", status="PENDING", cancel_requested=True
        )
        self.assertIsNone(surreal_db.claim_document_for_processing(str(cancelled.uuid)))

        extracting = SourceDocument.objects.create(original_filename="busy.txt", status="EXTRACTING")
        self.assertIsNone(surreal_db.claim_document_for_processing(str(extracting.uuid)))

        self.assertIsNone(surreal_db.claim_document_for_processing("not-a-uuid"))

    def test_processing_claim_enforces_task_identity_fence(self):
        doc = SourceDocument.objects.create(original_filename="fenced.txt", status="PENDING", cloud_task_name="current")
        token = surreal_db.document_task_name.set("stale")
        try:
            self.assertIsNone(surreal_db.claim_document_for_processing(str(doc.uuid)))
        finally:
            surreal_db.document_task_name.reset(token)

        token = surreal_db.document_task_name.set("current")
        try:
            claimed = surreal_db.claim_document_for_processing(str(doc.uuid))
        finally:
            surreal_db.document_task_name.reset(token)
        self.assertEqual(claimed["status"], "EXTRACTING")

        # A delivery without task context stays claimable, matching the
        # re-embedding claim's legacy-delivery contract.
        legacy = SourceDocument.objects.create(
            original_filename="legacy.txt", status="PENDING", cloud_task_name="other"
        )
        self.assertIsNotNone(surreal_db.claim_document_for_processing(str(legacy.uuid)))

    def test_upload_retry_preserves_reembed_marker_and_enqueues_reembed(self):
        """Re-uploading a FAILED doc that owes a re-embed must keep the marker
        and enqueue only the re-embed task — full re-extraction would overwrite
        the user's refined_markdown edits (AUD-355)."""
        from extractor.task_state import REEMBED_DOCUMENT_TASK
        from extractor.views.view_upload import _retry_failed_doc

        request = RequestFactory().post("/upload/")
        request.user = self.user
        doc_uuid = "doc-reembed-retry"
        existing_doc = {
            "doc_uuid": doc_uuid,
            "status": "FAILED",
            "retry_count": 0,
            "pending_operation": "reembed",
            "uploaded_by_id": str(self.user.id),
        }
        doc_ref = {"doc_uuid": doc_uuid, "status": "PENDING", "pending_operation": "reembed"}
        with (
            patch("extractor.surreal_db.update_document_cas", return_value=doc_ref) as mock_cas,
            patch("extractor.tasks.cloud_tasks.enqueue_document_task") as mock_enqueue,
            patch("extractor.views.view_upload.broadcast_status_change"),
            patch("extractor.views.view_common.invalidate_doc_rag_caches"),
        ):
            result = _retry_failed_doc(request, existing_doc, "edited.txt")

        self.assertEqual(result["status"], "success")
        _args, kwargs = mock_cas.call_args
        self.assertEqual(kwargs["allowed_statuses"], ["FAILED"])
        self.assertEqual(kwargs["allowed_pending_operations"], ["reembed"])
        payload = mock_cas.call_args[0][1]
        self.assertEqual(payload["pending_operation"], "reembed")
        mock_enqueue.assert_called_once_with(
            REEMBED_DOCUMENT_TASK, offline_doc=doc_ref, surreal_uuid=doc_uuid, preassigned_task_name=ANY
        )
        # P2-3: the minted identity rotates atomically inside the requeue CAS
        # payload, and the dispatch must carry exactly that identity.
        assert mock_enqueue.call_args.kwargs["preassigned_task_name"]
        assert payload["cloud_task_name"] == mock_enqueue.call_args.kwargs["preassigned_task_name"]

    def test_upload_retry_without_marker_runs_full_pipeline(self):
        """A FAILED doc with no re-embed marker (or a legacy row predating the
        field) still gets the full process_document pipeline."""
        from extractor.task_state import PROCESS_DOCUMENT_TASK
        from extractor.views.view_upload import _retry_failed_doc

        request = RequestFactory().post("/upload/")
        request.user = self.user
        doc_uuid = "doc-plain-retry"
        existing_doc = {
            "doc_uuid": doc_uuid,
            "status": "FAILED",
            "retry_count": 1,
            "uploaded_by_id": str(self.user.id),
        }
        doc_ref = {"doc_uuid": doc_uuid, "status": "PENDING"}
        with (
            patch("extractor.surreal_db.update_document_cas", return_value=doc_ref) as mock_cas,
            patch("extractor.tasks.cloud_tasks.enqueue_document_task") as mock_enqueue,
            patch("extractor.views.view_upload.broadcast_status_change"),
            patch("extractor.views.view_common.invalidate_doc_rag_caches"),
        ):
            result = _retry_failed_doc(request, existing_doc, "broken.txt")

        self.assertEqual(result["status"], "success")
        _args, kwargs = mock_cas.call_args
        self.assertEqual(kwargs["allowed_pending_operations"], [""])
        payload = mock_cas.call_args[0][1]
        self.assertEqual(payload["pending_operation"], "")
        self.assertEqual(payload["retry_count"], 2)
        mock_enqueue.assert_called_once_with(
            PROCESS_DOCUMENT_TASK, offline_doc=doc_ref, surreal_uuid=doc_uuid, preassigned_task_name=ANY
        )
        assert mock_enqueue.call_args.kwargs["preassigned_task_name"]

    def test_upload_retry_tolerates_none_retry_count(self):
        """Dict-shaped docs from rows predating the retry_count field can carry
        NONE; .get's default only covers a missing key, so the comparison must
        coerce before ``retry_cnt >= 3`` (same class as the reaper scan fix)."""
        from extractor.task_state import PROCESS_DOCUMENT_TASK
        from extractor.views.view_upload import _retry_failed_doc

        request = RequestFactory().post("/upload/")
        request.user = self.user
        doc_uuid = "doc-none-retry"
        existing_doc = {
            "doc_uuid": doc_uuid,
            "status": "FAILED",
            "retry_count": None,
            "pending_operation": "",
            "uploaded_by_id": str(self.user.id),
        }
        doc_ref = {"doc_uuid": doc_uuid, "status": "PENDING"}
        with (
            patch("extractor.surreal_db.update_document_cas", return_value=doc_ref) as mock_cas,
            patch("extractor.tasks.cloud_tasks.enqueue_document_task") as mock_enqueue,
            patch("extractor.views.view_upload.broadcast_status_change"),
            patch("extractor.views.view_common.invalidate_doc_rag_caches"),
        ):
            result = _retry_failed_doc(request, existing_doc, "legacy.txt")

        self.assertEqual(result["status"], "success")
        payload = mock_cas.call_args[0][1]
        self.assertEqual(payload["retry_count"], 1)
        mock_enqueue.assert_called_once_with(
            PROCESS_DOCUMENT_TASK, offline_doc=doc_ref, surreal_uuid=doc_uuid, preassigned_task_name=ANY
        )
        assert mock_enqueue.call_args.kwargs["preassigned_task_name"]

    def test_upload_retry_surfaces_cas_rejection(self):
        from extractor.views.view_upload import _retry_failed_doc

        request = RequestFactory().post("/upload/")
        request.user = self.user
        existing_doc = {
            "doc_uuid": "doc-raced-retry",
            "status": "FAILED",
            "retry_count": 0,
            "pending_operation": "",
            "uploaded_by_id": str(self.user.id),
        }
        with (
            patch("extractor.surreal_db.update_document_cas", return_value=None),
            patch("extractor.tasks.cloud_tasks.enqueue_document_task") as mock_enqueue,
        ):
            result = _retry_failed_doc(request, existing_doc, "raced.txt")

        self.assertEqual(result["status"], "error")
        mock_enqueue.assert_not_called()

    def _invoke_upload_retry(self, existing_doc, filename, *, probe_result, cas_return):
        """Shared harness for the retry-preflight pins: runs _retry_failed_doc
        under controlled probe/CAS/enqueue patching and returns the outcome
        plus the mock handles for assertions."""
        from extractor.views.view_upload import _retry_failed_doc

        request = RequestFactory().post("/upload/")
        request.user = self.user
        with (
            patch("extractor.views.view_upload._probe_raw_object_exists", return_value=probe_result) as mock_probe,
            patch("extractor.surreal_db.update_document_cas", return_value=cas_return) as mock_cas,
            patch("extractor.tasks.cloud_tasks.enqueue_document_task") as mock_enqueue,
            patch("extractor.views.view_upload.broadcast_status_change"),
            patch("extractor.views.view_common.invalidate_doc_rag_caches"),
        ):
            result = _retry_failed_doc(request, existing_doc, filename)
        return result, mock_probe, mock_cas, mock_enqueue

    @staticmethod
    def _retryable_doc(doc_uuid, owner_id, *, pending_operation=""):
        return {
            "doc_uuid": doc_uuid,
            "status": "FAILED",
            "retry_count": 0,
            "pending_operation": pending_operation,
            "file": "raw/ephemeral/u1/slug/file.bin",
            "uploaded_by_id": str(owner_id),
        }

    def test_upload_retry_refuses_when_backing_object_conclusively_missing(self):
        """Raw/ephemeral objects are TTL-bound: retrying a full reprocess whose
        object is gone would flip PENDING, dispatch, burn a worker cycle, and
        land back at FAILED. A conclusive absence must refuse up front with no
        state mutation."""
        existing_doc = self._retryable_doc("doc-ttl-expired", self.user.id)
        result, _probe, mock_cas, mock_enqueue = self._invoke_upload_retry(
            existing_doc, "expired.bin", probe_result=False, cas_return=None
        )

        self.assertEqual(result["status"], "error")
        self.assertIn("no longer in storage", result["error"])
        mock_cas.assert_not_called()
        mock_enqueue.assert_not_called()

    def test_upload_retry_proceeds_when_probe_inconclusive(self):
        """Probe exceptions (backend unreachable, offline mode) are not proof of
        absence — the retry proceeds and the worker adjudicates honestly."""
        from extractor.task_state import PROCESS_DOCUMENT_TASK

        doc_uuid = "doc-probe-inconclusive"
        existing_doc = self._retryable_doc(doc_uuid, self.user.id)
        doc_ref = {"doc_uuid": doc_uuid, "status": "PENDING"}
        result, _probe, _cas, mock_enqueue = self._invoke_upload_retry(
            existing_doc, "maybe.bin", probe_result=None, cas_return=doc_ref
        )

        self.assertEqual(result["status"], "success")
        mock_enqueue.assert_called_once_with(
            PROCESS_DOCUMENT_TASK, offline_doc=doc_ref, surreal_uuid=doc_uuid, preassigned_task_name=ANY
        )

    def test_upload_retry_reembed_exempt_from_object_probe(self):
        """Reembed-only retries read the edited markdown from the database and
        never touch the raw object — the probe must not gate them at all."""
        from extractor.task_state import REEMBED_DOCUMENT_TASK

        doc_uuid = "doc-reembed-no-object"
        existing_doc = self._retryable_doc(doc_uuid, self.user.id, pending_operation="reembed")
        doc_ref = {"doc_uuid": doc_uuid, "status": "PENDING", "pending_operation": "reembed"}
        result, mock_probe, _cas, mock_enqueue = self._invoke_upload_retry(
            existing_doc, "edited.txt", probe_result=False, cas_return=doc_ref
        )

        self.assertEqual(result["status"], "success")
        mock_probe.assert_not_called()
        mock_enqueue.assert_called_once_with(
            REEMBED_DOCUMENT_TASK, offline_doc=doc_ref, surreal_uuid=doc_uuid, preassigned_task_name=ANY
        )

    @override_settings(SURREALDB_OFFLINE=True)
    def test_offline_worker_update_rechecks_task_fence_under_lock(self):
        doc = SourceDocument.objects.create(
            original_filename="fenced.txt", status="EXTRACTING", cloud_task_name="current"
        )
        token = surreal_db.document_task_name.set("stale")
        try:
            self.assertIsNone(surreal_db.update_document(str(doc.uuid), {"status": "REFINING"}))
        finally:
            surreal_db.document_task_name.reset(token)

        doc.refresh_from_db()
        self.assertEqual(doc.status, "EXTRACTING")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_offline_update_fence_matches_surreal_task_context_semantics(self):
        # Parity with the Surreal leg: cancel/identity guards apply only under a
        # worker task context. A legacy (task-name-less) write applies offline
        # exactly as it does online; a fenced worker write on a cancelled doc
        # is rejected on both backends.
        doc = SourceDocument.objects.create(
            original_filename="cancelled-legacy.txt", status="EXTRACTING", cancel_requested=True
        )

        updated = surreal_db.update_document(str(doc.uuid), {"status": "REFINING"})
        self.assertIsNotNone(updated)
        doc.refresh_from_db()
        self.assertEqual(doc.status, "REFINING")

        doc.status = "EXTRACTING"
        doc.cancel_requested = True
        doc.cloud_task_name = "current"
        doc.save()
        token = surreal_db.document_task_name.set("current")
        try:
            self.assertIsNone(surreal_db.update_document(str(doc.uuid), {"status": "REFINING"}))
        finally:
            surreal_db.document_task_name.reset(token)
        doc.refresh_from_db()
        self.assertEqual(doc.status, "EXTRACTING")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_stage1_skips_save_and_broadcast_after_worker_is_cancelled(self):
        from extractor import tasks

        doc = SourceDocument.objects.create(
            original_filename="cancelled.txt", status="EXTRACTING", cloud_task_name="current", cancel_requested=True
        )
        token = surreal_db.document_task_name.set("current")
        try:
            with (
                patch.object(
                    tasks.tasks_entry,
                    "_get_doc_info_stage1",
                    return_value=(surreal_db.get_document(str(doc.uuid)), "txt", str(doc.uuid)),
                ),
                patch.object(
                    tasks.tasks_entry,
                    "_acquire_stage1_raw_markdown",
                    return_value=Stage1Result(
                        raw_markdown="content",
                        doc_type="TEXT",
                        page_count=1,
                        cost_usd=Decimal("0"),
                        input_tokens=0,
                        output_tokens=0,
                    ),
                ),
                patch.object(tasks.tasks_entry, "broadcast_status_change") as broadcast,
            ):
                tasks.tasks_entry._run_extraction_stage("unused", str(doc.uuid))
        finally:
            surreal_db.document_task_name.reset(token)

        doc.refresh_from_db()
        self.assertEqual(doc.status, "EXTRACTING")
        broadcast.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=True)
    def test_stage1_skips_cancelled_legacy_delivery_without_task_name(self):
        from extractor import tasks

        doc = SourceDocument.objects.create(
            original_filename="cancelled-legacy.txt", status="EXTRACTING", cancel_requested=True
        )
        with (
            patch.object(
                tasks.tasks_entry,
                "_get_doc_info_stage1",
                return_value=(surreal_db.get_document(str(doc.uuid)), "txt", str(doc.uuid)),
            ),
            patch.object(
                tasks.tasks_entry,
                "_acquire_stage1_raw_markdown",
                return_value=Stage1Result(
                    raw_markdown="content",
                    doc_type="TEXT",
                    page_count=1,
                    cost_usd=Decimal("0"),
                    input_tokens=0,
                    output_tokens=0,
                ),
            ),
            patch.object(tasks.tasks_entry, "broadcast_status_change") as broadcast,
        ):
            tasks.tasks_entry._run_extraction_stage("unused", str(doc.uuid))

        doc.refresh_from_db()
        self.assertEqual(doc.status, "EXTRACTING")
        broadcast.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=True)
    def test_private_hash_deduplication_never_reads_another_users_document(self):
        other = User.objects.create_user(username="other-tenant", password="test-password")
        SourceDocument.objects.create(
            original_filename="private.txt",
            file_hash="same-private-hash",
            status="COMPLETED",
            uploaded_by=other,
        )
        self.assertIsNone(_find_existing_doc_by_hash("same-private-hash", str(self.user.id)))

    @patch("extractor.documents.document_teardown.purge_document_blob", side_effect=RuntimeError("Storage unavailable"))
    def test_failed_file_delete_retains_document(self, _purge):
        doc = SourceDocument.objects.create(original_filename="keep.txt", status="COMPLETED", uploaded_by=self.user)
        response = self.client.post(reverse("delete_document", args=[doc.uuid]), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("Storage unavailable", response.json()["error"])
        self.assertTrue(SourceDocument.objects.filter(pk=doc.pk).exists())

    @patch("extractor.tasks.cloud_tasks.cancel_document_task", side_effect=RuntimeError("Queue endpoint unavailable"))
    def test_cancel_error_does_not_expose_provider_detail(self, _cancel):
        doc = SourceDocument.objects.create(original_filename="cancel.txt", status="PENDING", uploaded_by=self.user)
        response = self.client.post(reverse("cancel_document", args=[doc.uuid]), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("Queue endpoint unavailable", response.json()["error"])

    @patch("extractor.gcp.deployment.update_service_scale")
    def test_staff_cannot_change_scaling(self, scale):
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        response = self.client.post(reverse("deployment_controller"), {"mode": "hibernate"})
        self.assertEqual(response.status_code, 403)
        scale.assert_not_called()

    @override_settings(WORKER_SERVICE_NAME="configured-worker")
    @patch("extractor.gcp.deployment.update_service_scale")
    @patch("extractor.gcp.deployment.get_service_config", side_effect=RuntimeError("Worker unavailable"))
    def test_worker_lookup_failure_never_scales_web(self, config, scale):
        response = self.client.post(reverse("deployment_controller"), {"mode": "hibernate"})
        self.assertEqual(response.status_code, 302)
        config.assert_called_once_with("configured-worker")
        scale.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=False)
    @patch(
        "extractor.gcp.controller_checks.check_service_dependencies_health",
        return_value={"surrealdb": False, "supabase": True},
    )
    @patch("extractor.gcp.deployment.get_service_config", return_value={"spec": {}})
    @patch("extractor.gcp.deployment.update_service_scale")
    @patch("extractor.surreal_db.get_or_create_system_settings_record", return_value={})
    @patch("extractor.views.view_common.consume_distributed_rate_limit_slot", return_value=True)
    def test_deployment_controller_preflight_warns_when_surreal_offline(
        self, _limiter, _settings, scale, _config, probe
    ):
        import time as time_mod

        session = self.client.session
        session["supabase_user_id"] = "reliability-admin-subject"
        # Post-Auth-1 the subject middleware flushes production sessions whose
        # revalidation stamp is missing or stale — this test overrides offline
        # mode off, so the fixture must carry the fresh stamp a real
        # post-login session would.
        session["supabase_validated_at"] = time_mod.time()
        session.save()

        response = self.client.post(reverse("deployment_controller"), {"mode": "on-demand"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(probe.call_count, 1)
        scale.assert_called_once()
        messages = list(response.context["messages"])
        self.assertTrue(any("Preflight alert" in str(m) for m in messages))

    @override_settings(DEBUG=False)
    @patch("extractor.tasks.cloud_tasks.is_offline", return_value=False)
    @patch("extractor.tasks.cloud_tasks.get_tasks_client")
    def test_cancel_persists_marker_and_deletes_queue_task(self, client, _offline):
        doc = SourceDocument.objects.create(
            original_filename="cancel.txt", status="PENDING", cloud_task_name="projects/test/tasks/task-1"
        )
        cloud_tasks.cancel_document_task(str(doc.uuid), surreal_db.get_document(str(doc.uuid)))
        doc.refresh_from_db()
        self.assertTrue(doc.cancel_requested)
        self.assertEqual(doc.status, "FAILED")
        self.assertIn("stopped", doc.error_message)
        client.return_value.delete_task.assert_called_once_with(name=doc.cloud_task_name)

    @override_settings(DEBUG=False)
    @patch("extractor.tasks.cloud_tasks.is_offline", return_value=False)
    @patch("extractor.tasks.cloud_tasks.get_tasks_client")
    def test_queue_cleanup_failure_remains_retryable(self, client, _offline):
        doc = SourceDocument.objects.create(original_filename="cancel.txt", cloud_task_name="task-1")
        client.return_value.delete_task.side_effect = RuntimeError("Queue unavailable")
        with self.assertRaisesRegex(RuntimeError, "queue cleanup failed"):
            cloud_tasks.cancel_document_task(str(doc.uuid), surreal_db.get_document(str(doc.uuid)))
        doc.refresh_from_db()
        self.assertTrue(doc.cancel_requested)
        self.assertEqual(doc.cloud_task_name, "task-1")
        client.return_value.delete_task.side_effect = NotFound("Already gone")
        cloud_tasks.cancel_document_task(str(doc.uuid), surreal_db.get_document(str(doc.uuid)))

    @patch("django.core.cache.cache.add", side_effect=RuntimeError("Cache unreachable"))
    @patch("extractor.surreal_db.consume_rate_limit_slot_atomic", return_value=False)
    def test_rag_search_rate_limit_surreal_fallback_denies_on_limit(self, mock_atomic, _mock_cache):
        request = RequestFactory().get("/rag-search/?q=query", HTTP_X_REQUESTED_WITH="fetch")
        request.user = self.user
        response = DocumentRAGSearchView().get(request)
        self.assertEqual(response.status_code, 429)
        data = json.loads(response.content)
        self.assertIn("Search rate limit reached", data["error"])
        mock_atomic.assert_called_once()

    @patch("django.core.cache.cache.add", side_effect=RuntimeError("Cache unreachable"))
    @patch("extractor.surreal_db.consume_rate_limit_slot_atomic", return_value=False)
    def test_sft_preview_rate_limit_surreal_fallback_denies_on_limit(self, mock_atomic, _mock_cache):
        request = RequestFactory().get("/api/sft/preview/doc-123/")
        request.user = self.user
        response = SFTDatasetPreviewView().get(request, "doc-123")
        self.assertEqual(response.status_code, 429)
        data = json.loads(response.content)
        self.assertIn("Preview rate limit reached", data["message"])
        mock_atomic.assert_called_once()


class CacheInvalidationTests(SimpleTestCase):
    """invalidate_doc_rag_caches must isolate each purge leg: a failure in one
    must not skip the other, or stale RAG answers stay reusable until TTL."""

    def test_document_purge_failure_does_not_skip_actor_kv_purge(self):
        from extractor.views import view_common

        with (
            patch(
                "extractor.surreal_db.delete_rag_cache_for_document",
                side_effect=RuntimeError("surreal unavailable"),
            ),
            patch("extractor.surreal_db.kv_cache_delete_pattern") as mock_kv,
        ):
            view_common.invalidate_doc_rag_caches("doc-1")
        # The KV purge is global for every document class: staff-visible
        # private documents and mutator/owner divergence make actor-scoped
        # purges strand other actors' entries for up to the 24h TTL.
        mock_kv.assert_called_once_with(surreal_db.RAG_SEARCH_CACHE_PREFIX)

    def test_actor_kv_failure_does_not_propagate_or_skip_document_purge(self):
        from extractor.views import view_common

        with (
            patch("extractor.surreal_db.delete_rag_cache_for_document") as mock_doc,
            patch(
                "extractor.surreal_db.kv_cache_delete_pattern",
                side_effect=RuntimeError("kv unavailable"),
            ),
        ):
            view_common.invalidate_doc_rag_caches("doc-1")
        mock_doc.assert_called_once_with("doc-1")


class DurableDeliveryTests(SimpleTestCase):
    def test_aborted_final_stage_does_not_report_completion(self):
        from extractor import tasks

        with (
            patch.object(tasks.tasks_entry, "check_pipeline_active", return_value=True),
            patch.object(tasks.tasks_entry, "enforce_monthly_budget"),
            patch.object(tasks.tasks_entry, "_run_extraction_stage", return_value={}),
            patch.object(tasks.tasks_entry, "run_refinement_stage", return_value={}),
            patch.object(tasks.tasks_entry, "run_chunking_stage", return_value=None),
            patch.object(tasks.tasks_entry, "log_audit_event") as audit,
            patch.object(tasks.tasks_entry, "_handle_stage_failure") as failure,
        ):
            self.assertFalse(tasks.tasks_entry._run_pipeline_stages({}, "/unused", "doc-1"))
        audit.assert_not_called()
        failure.assert_not_called()

    @override_settings(DEBUG=False, WORKER_URL="", APP_URL="https://web.example.test")
    @patch("extractor.tasks.cloud_tasks.is_offline", return_value=False)
    @patch("extractor.tasks.cloud_tasks.get_gcp_project_details", return_value={"project_id": "test"})
    def test_production_never_routes_tasks_to_web(self, _details, _offline):
        with self.assertRaisesRegex(RuntimeError, "worker URL"):
            cloud_tasks.enqueue("process_document", {"document_uuid": "doc-1"})

    @patch("extractor.surreal_db.get_document")
    def test_stale_duplicate_delivery_is_not_acknowledged(self, get_document):
        get_document.return_value = {
            "status": "EXTRACTING",
            "cloud_task_name": "task-1",
            "updated_at": (timezone.now() - timedelta(minutes=6)).isoformat(),
        }
        with self.assertRaisesRegex(RuntimeError, "terminal outcome"):
            task_handlers._confirm_document_outcome(
                "process_document", {"document_uuid": "doc-1", "cloud_task_name": "task-1"}
            )

    @patch("extractor.surreal_db.get_document")
    def test_active_duplicate_delivery_can_be_acknowledged(self, get_document):
        get_document.return_value = {
            "status": "EXTRACTING",
            "cloud_task_name": "task-1",
            "updated_at": (timezone.now() - timedelta(minutes=1)).isoformat(),
        }
        task_handlers._confirm_document_outcome(
            "process_document", {"document_uuid": "doc-1", "cloud_task_name": "task-1"}
        )

    @patch("extractor.surreal_db.get_document", return_value={"status": "PENDING", "cloud_task_name": "task-2"})
    def test_superseded_delivery_can_be_acknowledged(self, _get):
        task_handlers._confirm_document_outcome(
            "process_document", {"document_uuid": "doc-1", "cloud_task_name": "task-1"}
        )

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.first_result", return_value=[])
    @patch("extractor.surreal_db.run")
    def test_worker_writes_are_fenced_by_identity_and_cancellation(self, run, _result):
        token = surreal_db.document_task_name.set("task-1")
        try:
            surreal_db.update_document("doc-1", {"status": "COMPLETED", "error_message": "detail"})
        finally:
            surreal_db.document_task_name.reset(token)
        sql, params = run.call_args.args
        self.assertIn("cloud_task_name = $expected_task", sql)
        self.assertIn("cancel_requested != true", sql)
        self.assertEqual(params["error_message"], "detail")
        self.assertEqual(params["expected_task"], "task-1")

    @patch("django.core.files.storage.default_storage.exists", side_effect=OSError("Storage down"))
    def test_storage_errors_propagate_to_delete_view(self, _exists):
        from extractor.documents import document_teardown

        self.assertFalse(document_teardown.purge_document_blob("stored.txt", file_hash="hash", shared_references=0))

    @override_settings(DEBUG=True)
    def test_task_payload_must_be_an_object(self):
        from django.test import RequestFactory

        with patch.dict(task_handlers.TASK_REGISTRY, {"test_payload": MagicMock()}):
            request = RequestFactory().post("/internal/tasks/test_payload/", data="[]", content_type="application/json")
            response = task_handlers.CloudTaskHandlerView().post(request, "test_payload")
        # Terminal ack-drop: the payload body is immutable across Cloud Tasks
        # retries, so a 4xx would NACK the poison delivery into the full queue
        # retry window. 2xx drops it deterministically; the error log keeps
        # the anomaly visible.
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content).get("reason"), "payload_not_object")

    @patch("extractor.tasks.cloud_tasks.cancel_document_task")
    @patch("extractor.surreal_db.get_document")
    def test_bulk_delete_cancels_inflight_tasks(self, mock_get_document, mock_cancel):
        from extractor.views.view_document_bulk import _abort_inflight_processing

        mock_doc = MagicMock()
        mock_doc.status = "EXTRACTING"
        mock_doc.uploaded_by_id = "owner-42"
        mock_get_document.return_value = {"status": "EXTRACTING", "cloud_task_name": "task-abc"}
        mock_cancel.return_value = {"status": "FAILED"}

        with patch("extractor.utils.broadcast_status_change") as mock_broadcast:
            _abort_inflight_processing(mock_doc, "doc-uuid-999")
            mock_cancel.assert_called_once_with("doc-uuid-999", {"status": "EXTRACTING", "cloud_task_name": "task-abc"})
            mock_broadcast.assert_called_once_with("doc-uuid-999", "FAILED", owner_id="owner-42")

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("extractor.surreal_db.update_document_cas")
    def test_reaper_clears_cancel_requested_flag(self, mock_update, mock_enqueue):
        from extractor.task_state import CANCEL_REQUESTED
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        mock_update.return_value = {"doc_uuid": "test-uuid-reap", "status": "PENDING"}
        doc = {
            "id": "doc:123",
            "doc_uuid": "test-uuid-reap",
            "status": "EXTRACTING",
            "retry_count": 1,
        }
        with patch("extractor.utils.broadcast_status_change"):
            success = _reap_single_stale_doc(doc)
            self.assertTrue(success)
            mock_update.assert_called_once()
            called_uuid, payload = mock_update.call_args[0][0], mock_update.call_args[0][1]
            self.assertEqual(called_uuid, "test-uuid-reap")
            self.assertEqual(payload["status"], "PENDING")
            self.assertEqual(payload["retry_count"], 2)
            self.assertFalse(payload[CANCEL_REQUESTED])
            self.assertEqual(
                mock_update.call_args[1]["allowed_statuses"],
                ["PENDING", "EXTRACTING", "REFINING", "EMBEDDING"],
            )

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("extractor.surreal_db.update_document_cas")
    def test_reaper_skips_reenqueue_when_document_changed_state(self, mock_update, mock_enqueue):
        """CAS guard: a worker that completed the doc after the scan must not
        be overwritten with PENDING or receive a duplicate processing task."""
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        mock_update.return_value = None
        doc = {
            "doc_uuid": "doc-raced-1",
            "status": "EXTRACTING",
            "retry_count": 0,
            "original_filename": "raced.pdf",
        }
        with patch("extractor.utils.broadcast_status_change"):
            self.assertFalse(_reap_single_stale_doc(doc))
        mock_enqueue.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("extractor.surreal_db.update_document_cas")
    def test_reaper_pins_scanned_pending_operation_marker(self, mock_update, mock_enqueue):
        """A COMPLETED doc whose reembed finished after the scan cleared its
        marker; the reaper CAS must require the live marker to still match the
        snapshot or it would flip the finished doc back to PENDING/FAILED."""
        from extractor.task_state import PENDING_OPERATION
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        mock_update.return_value = {"doc_uuid": "doc-marker-1", "status": "PENDING"}
        doc = {
            "doc_uuid": "doc-marker-1",
            "status": "COMPLETED",
            PENDING_OPERATION: "reembed",
            "retry_count": 0,
            "original_filename": "stuck-reembed.pdf",
        }
        with patch("extractor.utils.broadcast_status_change"):
            self.assertTrue(_reap_single_stale_doc(doc))
        self.assertEqual(mock_update.call_args[1]["allowed_pending_operations"], ["reembed"])
        self.assertIn("COMPLETED", mock_update.call_args[1]["allowed_statuses"])

        mock_update.reset_mock()
        mock_update.return_value = {"doc_uuid": "doc-marker-2", "status": "PENDING"}
        plain = {
            "doc_uuid": "doc-marker-2",
            "status": "EXTRACTING",
            "retry_count": 0,
            "original_filename": "plain.pdf",
        }
        with patch("extractor.utils.broadcast_status_change"):
            self.assertTrue(_reap_single_stale_doc(plain))
        self.assertEqual(mock_update.call_args[1]["allowed_pending_operations"], [""])

    @patch("extractor.tasks.cloud_tasks.document_task_still_queued")
    @patch("extractor.tasks.cloud_tasks.enqueue_document_task")
    @patch("extractor.surreal_db.update_document_cas")
    def test_reaper_preserves_identity_when_ambiguous_dispatch_committed(self, mock_update, mock_enqueue, mock_probe):
        """CodeRabbit PRRT_kwDOTRHqtc7H1Gcb: an enqueue that raises after Cloud
        Tasks accepted the task must NOT roll back the minted identity — the
        accepted delivery's claim would find the reverted pre-CAS identity, be
        acked as superseded, and the retained retry-count increment would burn
        the document to FAILED with no live task left. The reaper probes the
        minted task and preserves the identity when it exists."""
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        mock_update.return_value = {"doc_uuid": "doc-ambig-1", "status": "PENDING"}
        mock_enqueue.side_effect = RuntimeError("transport: response lost")
        mock_probe.return_value = True  # task exists — dispatch actually committed
        doc = {
            "doc_uuid": "doc-ambig-1",
            "status": "EXTRACTING",
            "retry_count": 1,
            "original_filename": "ambig.pdf",
        }
        with patch("extractor.utils.broadcast_status_change"):
            self.assertTrue(_reap_single_stale_doc(doc))
        # Exactly one write: the claim CAS. No identity-reverting rollback followed.
        self.assertEqual(mock_update.call_count, 1)
        # The probe must interrogate the MINTED identity the claim CAS wrote —
        # probing the pre-CAS identity would adjudicate the wrong task and
        # could restore the old identity over an accepted dispatch.
        mock_probe.assert_called_once_with(mock_update.call_args_list[0][0][1]["cloud_task_name"])

    @patch("extractor.tasks.cloud_tasks.document_task_still_queued")
    @patch("extractor.tasks.cloud_tasks.enqueue_document_task")
    @patch("extractor.surreal_db.update_document_cas")
    def test_reaper_rolls_back_only_on_definitive_dispatch_failure(self, mock_update, mock_enqueue, mock_probe):
        """The rollback remains for genuinely-rejected dispatches (probe says
        NotFound): the minted identity has no delivery behind it, so the row
        must return to its pre-claim shape for the next sweep."""
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        mock_update.return_value = {"doc_uuid": "doc-rej-1", "status": "PENDING"}
        mock_enqueue.side_effect = RuntimeError("queue not found")
        mock_probe.return_value = False  # definitive NotFound — never accepted
        doc = {
            "doc_uuid": "doc-rej-1",
            "status": "EXTRACTING",
            "retry_count": 1,
            "original_filename": "rejected.pdf",
        }
        with patch("extractor.utils.broadcast_status_change"):
            self.assertFalse(_reap_single_stale_doc(doc))
        # Claim CAS + pinned identity-restoring rollback.
        self.assertEqual(mock_update.call_count, 2)
        mock_probe.assert_called_once_with(mock_update.call_args_list[0][0][1]["cloud_task_name"])
        rollback = mock_update.call_args_list[1]
        self.assertEqual(rollback[0][1]["status"], "EXTRACTING")

    @patch("extractor.llm.llm_gateway.record_llm_spend")
    @patch("extractor.llm.llm_stages.init_refinement_client")
    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.rag.rag_embeddings.generate_surreal_embeddings")
    @patch("extractor.surreal_db.add_user_memory")
    def test_store_user_memory_abnormal_finish_is_terminal_and_records_spend(
        self, mock_add_memory, mock_embeddings, mock_gen, mock_init_client, mock_record_llm
    ):
        """Round-13 F3: an AbnormalFinishError rejection is input-deterministic —
        redelivery reproduces it exactly, so the delivery must classify
        terminally instead of re-billing the doomed call for the full attempt
        budget. The provider still billed the partial generation, and the
        pre-fix path lost that spend entirely because the generic except
        re-raised before record_memory_distill_spend ran."""
        from extractor.llm.llm_transport import AbnormalFinishError
        from extractor.tasks.tasks_maintenance import store_user_memory_task

        mock_gen.side_effect = AbnormalFinishError(
            "MAX_TOKENS truncation",
            input_tokens=120,
            output_tokens=40,
            finish_reason="MAX_TOKENS",
            served_flex=True,
            billed_model="gemini-flash-lite",
        )

        # Must NOT raise — the delivery terminates.
        store_user_memory_task({"user_id": "user-uuid-1", "text": "please be concise"})

        mock_record_llm.assert_called_once_with("gemini-flash-lite", 120, 40, served_flex=True)
        mock_embeddings.assert_not_called()
        mock_add_memory.assert_not_called()

    @patch("extractor.llm.llm_gateway.enforce_monthly_budget")
    @patch("extractor.llm.llm_stages.init_refinement_client")
    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.surreal_db.add_user_memory")
    def test_store_user_memory_budget_exhaustion_is_terminal(
        self, mock_add_memory, mock_gen, mock_init_client, mock_enforce
    ):
        """Round-13 F3: the distill call is paid, so the monthly budget gate
        must run before it — and exhaustion drops the best-effort enrichment
        terminally rather than looping a delivery that cannot succeed."""
        from extractor.llm.llm_gateway import BudgetExceededException
        from extractor.tasks.tasks_maintenance import store_user_memory_task

        mock_enforce.side_effect = BudgetExceededException("cap reached")

        store_user_memory_task({"user_id": "user-uuid-1", "text": "please be concise"})

        mock_gen.assert_not_called()
        mock_add_memory.assert_not_called()

    @patch("extractor.llm.llm_stages.init_refinement_client")
    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.rag.rag_embeddings.generate_surreal_embeddings")
    @patch("extractor.surreal_db.add_user_memory")
    def test_store_user_memory_uses_standard_model_constant(
        self, mock_add_memory, mock_embeddings, mock_gen, mock_init_client
    ):
        from extractor.llm.llm_gateway import MODEL_GEMINI_FLASH_LITE
        from extractor.tasks.tasks_maintenance import store_user_memory_task

        mock_gen_response = MagicMock()
        mock_gen_response.text = "User prefers detailed summaries."
        mock_gen.return_value = (mock_gen_response, 50)
        mock_embeddings.return_value = [[0.1] * 768]

        store_user_memory_task({"user_id": "user-uuid-1", "text": "Please provide detailed responses."})

        mock_gen.assert_called_once()
        called_args = mock_gen.call_args[0]
        # called_args: (client, model, contents=...)
        self.assertEqual(called_args[1], MODEL_GEMINI_FLASH_LITE)

    @patch("extractor.tasks.tasks_maintenance.record_memory_distill_spend")
    @patch("extractor.llm.llm_stages.init_refinement_client")
    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.rag.rag_embeddings.generate_surreal_embeddings")
    @patch("extractor.surreal_db.add_user_memory")
    def test_store_user_memory_handles_missing_response_text(
        self, mock_add_memory, mock_embeddings, mock_gen, mock_init_client, mock_record_spend
    ):
        """google-genai can return response.text=None; spend is still recorded and nothing is indexed."""
        from extractor.tasks.tasks_maintenance import store_user_memory_task

        mock_gen_response = MagicMock()
        mock_gen_response.text = None
        mock_gen_response.usage_metadata = None
        mock_gen.return_value = (mock_gen_response, 50)

        store_user_memory_task({"user_id": "user-uuid-1", "text": "Please be concise."})

        mock_gen.assert_called_once()
        mock_record_spend.assert_called_once()
        mock_embeddings.assert_not_called()
        mock_add_memory.assert_not_called()

    @patch("extractor.tasks.tasks_maintenance.record_memory_distill_spend")
    @patch("extractor.llm.llm_stages.init_refinement_client")
    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.rag.rag_embeddings.generate_surreal_embeddings")
    @patch("extractor.surreal_db.add_user_memory")
    def test_store_user_memory_retries_when_distillation_fails(
        self, mock_add_memory, mock_embeddings, mock_gen, mock_init_client, _spend
    ):
        """Distillation failure must propagate so the delivery stays retryable
        — matching the embedding-unavailable path in the same task. The pre-fix
        fallback stored the raw query verbatim, bypassing the NONE filter
        precisely during provider degradation: broad-regex noise ("can you
        summarize this") then persisted as a 180-day preference and polluted
        every future RAG context block."""
        from extractor.tasks.tasks_maintenance import store_user_memory_task

        mock_gen.side_effect = RuntimeError("provider 429")

        with self.assertRaises(RuntimeError):
            store_user_memory_task({"user_id": "user-uuid-1", "text": "can you summarize this document"})

        mock_embeddings.assert_not_called()
        mock_add_memory.assert_not_called()

    @patch("extractor.tasks.tasks_maintenance.record_memory_distill_spend")
    @patch("extractor.llm.llm_stages.init_refinement_client")
    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.rag.rag_embeddings.generate_surreal_embeddings")
    @patch("extractor.surreal_db.add_user_memory")
    def test_store_user_memory_retries_when_embedding_unavailable(
        self, mock_add_memory, mock_embeddings, mock_gen, mock_init_client, mock_record_spend
    ):
        from extractor.tasks.tasks_maintenance import store_user_memory_task

        mock_gen_response = MagicMock()
        mock_gen_response.text = "User prefers detailed summaries."
        mock_gen_response.usage_metadata = None
        mock_gen.return_value = (mock_gen_response, 50)
        mock_embeddings.return_value = [None]

        with self.assertRaisesRegex(RuntimeError, "embedding unavailable"):
            store_user_memory_task({"user_id": "user-uuid-1", "text": "Please provide detailed responses."})

        mock_embeddings.assert_called_once()
        mock_add_memory.assert_not_called()

    @patch("extractor.tasks.tasks_maintenance.record_memory_distill_spend")
    @patch("extractor.llm.llm_stages.init_refinement_client")
    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.rag.rag_embeddings.generate_surreal_embeddings")
    @patch("extractor.surreal_db.add_user_memory")
    def test_store_user_memory_propagates_index_failure(
        self, mock_add_memory, mock_embeddings, mock_gen, mock_init_client, mock_record_spend
    ):
        from extractor.tasks.tasks_maintenance import store_user_memory_task

        mock_gen_response = MagicMock()
        mock_gen_response.text = "User prefers detailed summaries."
        mock_gen_response.usage_metadata = None
        mock_gen.return_value = (mock_gen_response, 50)
        mock_embeddings.return_value = [[0.1] * 768]
        mock_add_memory.side_effect = RuntimeError("surreal unavailable")

        with self.assertRaisesRegex(RuntimeError, "surreal unavailable"):
            store_user_memory_task({"user_id": "user-uuid-1", "text": "Please provide detailed responses."})

        mock_add_memory.assert_called_once()


class MemoryTaskSentryEnrichmentPin(TestCase):
    """Regression pin: memory distillation is tenant-scoped — the payload's
    user_id must tag the Sentry scope before any provider work."""

    @patch("extractor.llm.llm_stages.init_refinement_client")
    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.rag.rag_embeddings.generate_surreal_embeddings")
    @patch("extractor.surreal_db.add_user_memory")
    def test_memory_task_enriches_scope_with_user(self, mock_add_memory, mock_embeddings, mock_gen, mock_init_client):
        from extractor.tasks.tasks_maintenance import store_user_memory_task

        mock_gen_response = MagicMock()
        mock_gen_response.text = "User prefers detailed summaries."
        mock_gen.return_value = (mock_gen_response, 50)
        mock_embeddings.return_value = [[0.1] * 768]

        with patch("core.sentry_scope.enrich_sentry_user_scope") as mock_enrich:
            store_user_memory_task({"user_id": "user-uuid-1", "text": "Please provide detailed responses."})
        mock_enrich.assert_called_once_with("user-uuid-1")
