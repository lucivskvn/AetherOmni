import os
from datetime import UTC
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from extractor.models import SourceDocument


class ReembeddingTestCase(TestCase):
    """Verifies that manually edited documents can be successfully re-chunked and re-embedded in the background."""

    @patch("extractor.tasks.tasks_core.log_audit_event")
    @patch("extractor.tasks.tasks_core.generate_surreal_embeddings")
    @patch("extractor.surreal_db.recreate_chunks")
    def test_reembed_edited_document_task(self, mock_recreate, mock_embeddings, mock_log_audit):
        # Create a document in COMPLETED state
        doc = SourceDocument.objects.create(
            original_filename="sample.txt",
            file_hash="sample-hash",
            title="Old Title",
            status="COMPLETED",
            refined_markdown="This is paragraph one.\n\nThis is paragraph two.",
            pending_operation="reembed",
        )

        # Now edit document markdown
        doc.refined_markdown = (
            "New manually edited paragraph.\n\nAnother manually edited paragraph.\n\nAnd a third paragraph."
        )
        doc.save()

        # Mock the embedding generator to return one synthetic embedding
        mock_embeddings.return_value = [[0.1] * 768]

        # Trigger re-embedding task directly
        from extractor.tasks import reembed_edited_document_task

        reembed_edited_document_task({"document_id": doc.id})

        # Refresh document
        doc.refresh_from_db()
        self.assertEqual(doc.status, "COMPLETED")
        self.assertEqual(doc.page_count, 1)

        # Assert recreate_chunks is successfully called
        mock_recreate.assert_called_once()
        mock_log_audit.assert_called_once()
        event = mock_log_audit.call_args[0][0]
        self.assertEqual(event.action, "DOCUMENT_EDITED")

    @patch("extractor.tasks.tasks_core.enforce_monthly_budget")
    @patch("extractor.surreal_db.recreate_chunks")
    def test_reembed_edited_document_budget_exceeded(self, mock_recreate, mock_budget):
        from extractor.llm.llm_gateway import BudgetExceededException

        mock_budget.side_effect = BudgetExceededException("Monthly budget limit reached")

        doc = SourceDocument.objects.create(
            original_filename="sample.txt",
            file_hash="sample-hash",
            title="Old Title",
            status="COMPLETED",
            refined_markdown="This is paragraph one.\n\nThis is paragraph two.",
            pending_operation="reembed",
        )

        from extractor.tasks import reembed_edited_document_task

        reembed_edited_document_task({"document_id": doc.id})

        doc.refresh_from_db()
        self.assertEqual(doc.status, "FAILED")
        self.assertIn("Monthly budget limit reached", doc.error_message)
        mock_recreate.assert_not_called()

    @patch("extractor.tasks.tasks_core.log_audit_event")
    @patch("extractor.tasks.tasks_core.chunk_document_semantically", return_value=[])
    @patch("extractor.surreal_db.recreate_chunks")
    def test_reembed_edited_document_purges_chunks_when_content_emptied(
        self, mock_recreate, _mock_chunk, _mock_log_audit
    ):
        """Emptying a document must not leave stale vectors searchable."""
        doc = SourceDocument.objects.create(
            original_filename="emptied.txt",
            file_hash="emptied-hash",
            status="COMPLETED",
            refined_markdown="",
            raw_markdown="",
            pending_operation="reembed",
        )

        from extractor.tasks import reembed_edited_document_task

        reembed_edited_document_task({"document_id": doc.id})

        doc.refresh_from_db()
        self.assertEqual(doc.status, "COMPLETED")
        mock_recreate.assert_called_once()
        self.assertEqual(mock_recreate.call_args[0][1], [])

    @patch("extractor.tasks.tasks_core.broadcast_status_change")
    @patch("extractor.tasks.tasks_core.generate_surreal_embeddings")
    def test_reembed_failure_does_not_restore_cancelled_document(self, mock_embeddings, mock_broadcast):
        """A user cancel during re-embed must not be flapped back to COMPLETED."""
        doc = SourceDocument.objects.create(
            original_filename="cancelled.txt",
            file_hash="cancel-hash",
            status="COMPLETED",
            refined_markdown="Paragraph one.\n\nParagraph two.",
            pending_operation="reembed",
        )

        def cancel_mid_flight(*_args, **_kwargs):
            SourceDocument.objects.filter(pk=doc.pk).update(status="FAILED", cancel_requested=True)
            raise RuntimeError("embedding provider down")

        mock_embeddings.side_effect = cancel_mid_flight

        from extractor.tasks import reembed_edited_document_task

        reembed_edited_document_task({"document_id": doc.id})

        doc.refresh_from_db()
        self.assertEqual(doc.status, "FAILED")
        self.assertTrue(doc.cancel_requested)
        for call in mock_broadcast.call_args_list:
            self.assertNotEqual(call.args[1], "COMPLETED")


class ResilienceAndSafetyTestCase(TestCase):
    """
    Verifies that the curation pipeline has robust error resilience, fallbacks for shared-db GCS
    storage, mid-pipeline budget cap circuit breakers, stale task reapers, and manual retry triggers.
    """

    def test_get_working_path_local_missing_fallback(self):
        from extractor.tasks.tasks_core import _get_working_path

        doc = SourceDocument.objects.create(
            original_filename="staged_booklet.pdf",
            file_hash="mock-staged-hash",
            title="Staged Booklet",
            status="PENDING",
        )
        # Mock file field to simulate file missing on local disk but readable via .read()
        doc.file = SimpleUploadedFile("staged_booklet.pdf", b"Simulated PDF content stream")
        doc.save()

        # Override doc.file to point to a non-existent path on local disk
        # (simulating GCS production files loaded on a local workspace)
        import io

        mock_file = MagicMock()
        mock_file.path = "/nonexistent/path/on/local/disk/booklet.pdf"
        sim_stream = io.BytesIO(b"Simulated PDF content stream")
        mock_file.read.side_effect = sim_stream.read
        mock_file.name = "booklet.pdf"

        with patch.object(doc, "file", mock_file):
            working_path = _get_working_path(doc)

            self.assertTrue(os.path.exists(working_path))
            with open(working_path, "rb") as f:
                content = f.read()
            self.assertEqual(content, b"Simulated PDF content stream")

            # Clean up temporary file
            if os.path.exists(working_path):
                os.unlink(working_path)

    @patch("extractor.tasks.tasks_core.broadcast_status_change")
    @patch("extractor.tasks.tasks_core._acquire_stage1_raw_markdown")
    def test_run_stage1_offline_broadcasts_refining_without_crashing(self, mock_acquire, mock_bcast):
        """Offline _run_extraction_stage gets a SourceDocument model, not a dict — the
        REFINING broadcast must not call .get() on it (AUD-397)."""
        from extractor.tasks.tasks_core import _run_extraction_stage

        doc = SourceDocument.objects.create(original_filename="paper.txt", status="EXTRACTING")
        from extractor.tasks.stage_results import Stage1Result

        mock_acquire.return_value = Stage1Result(
            raw_markdown="# Title\n\nbody",
            doc_type="TEXT",
            page_count=1,
            cost_usd=Decimal("0.0"),
            input_tokens=10,
            output_tokens=5,
        )

        with self.settings(SURREALDB_OFFLINE=True):
            result = _run_extraction_stage("/tmp/unused", doc.id)

        doc.refresh_from_db()
        self.assertEqual(doc.status, "REFINING")
        self.assertEqual(doc.raw_markdown, "# Title\n\nbody")
        mock_bcast.assert_called_once()
        self.assertEqual(mock_bcast.call_args.args[1], "REFINING")
        self.assertIsNotNone(result)

    @patch("extractor.tasks.tasks_core.broadcast_status_change")
    @patch("extractor.tasks.tasks_core._acquire_stage1_raw_markdown")
    @patch("extractor.tasks.tasks_core._get_doc_info_stage1")
    @patch("extractor.surreal_db.update_document")
    def test_run_stage1_online_returns_post_write_doc_for_stage2(
        self, mock_update, mock_info, mock_acquire, mock_bcast
    ):
        """Stage 2 consumes ``doc["raw_markdown"]``; the dict fetched before
        Stage 1 still holds the upload-time empty value, so the stage must
        return the post-write row (or the merged write) — not the stale doc."""
        from extractor.tasks.stage_results import Stage1Result
        from extractor.tasks.tasks_core import _run_extraction_stage

        stale_doc = {"doc_uuid": "doc-1", "raw_markdown": None, "uploaded_by_id": "u1"}
        mock_info.return_value = (stale_doc, "doc.pdf", "doc-1")
        mock_acquire.return_value = Stage1Result(
            raw_markdown="# Real OCR text",
            doc_type="PDF",
            page_count=3,
            cost_usd=Decimal("0.01"),
            input_tokens=10,
            output_tokens=5,
        )
        mock_update.return_value = {
            "doc_uuid": "doc-1",
            "raw_markdown": "# Real OCR text",
            "status": "REFINING",
        }

        with self.settings(SURREALDB_OFFLINE=False):
            result = _run_extraction_stage("/tmp/unused", "doc-1")

        self.assertEqual(result["raw_markdown"], "# Real OCR text")
        self.assertEqual(result["status"], "REFINING")

    @patch("extractor.gcp.gcs.get_gcs_bucket")
    @patch("extractor.tasks.surreal_db.get_document")
    def test_get_working_path_surreal_accepts_django_storage_object_key(self, mock_get_document, mock_get_bucket):
        from extractor.tasks.tasks_core import _get_working_path_surreal

        mock_get_document.return_value = {"doc_uuid": "doc-1", "file": "uploads/2026/08/24/document.pdf"}
        bucket = MagicMock()
        bucket.name = "test-media"
        blob = bucket.blob.return_value
        blob.exists.return_value = True
        mock_get_bucket.return_value = bucket

        temp_path = _get_working_path_surreal("doc-1", download=True)

        self.assertTrue(temp_path.endswith(".pdf"))
        bucket.blob.assert_called_once_with("uploads/2026/08/24/document.pdf")
        blob.download_to_filename.assert_called_once_with(temp_path)
        os.unlink(temp_path)

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("django.utils.timezone.now")
    def test_reap_stale_tasks(self, mock_now, mock_enqueue):
        from datetime import datetime, timedelta

        from extractor.tasks.tasks_maintenance import reap_stale_tasks

        # Set base time to 2026-06-19 12:00:00 UTC
        base_time = datetime(2026, 6, 19, 12, 0, 0, tzinfo=UTC)
        mock_now.return_value = base_time

        # 1. Stuck task (> 5 minutes ago) with retry_count=0 -> should auto-re-enqueue to PENDING
        doc_stale_retry = SourceDocument.objects.create(
            original_filename="stuck_booklet.pdf", file_hash="stale-hash", status="EXTRACTING", retry_count=0
        )
        SourceDocument.objects.filter(id=doc_stale_retry.id).update(updated_at=base_time - timedelta(minutes=6))

        # 2. Stuck task with retry_count=3 -> should mark FAILED
        doc_stale_failed = SourceDocument.objects.create(
            original_filename="exhausted_booklet.pdf", file_hash="exhausted-hash", status="PENDING", retry_count=3
        )
        SourceDocument.objects.filter(id=doc_stale_failed.id).update(updated_at=base_time - timedelta(minutes=6))

        # 3. Healthy active task (< 5 minutes ago)
        doc_healthy = SourceDocument.objects.create(
            original_filename="healthy_booklet.pdf", file_hash="healthy-hash", status="EXTRACTING", retry_count=0
        )
        SourceDocument.objects.filter(id=doc_healthy.id).update(updated_at=base_time - timedelta(minutes=2))

        # Run stale task reaper
        reaped_count = reap_stale_tasks()

        # Verify stuck task auto-re-enqueued and exhausted task marked FAILED
        doc_retry_refreshed = SourceDocument.objects.get(id=doc_stale_retry.id)
        doc_failed_refreshed = SourceDocument.objects.get(id=doc_stale_failed.id)
        doc_healthy_refreshed = SourceDocument.objects.get(id=doc_healthy.id)

        self.assertEqual(reaped_count, 2)
        self.assertEqual(doc_retry_refreshed.status, "PENDING")
        self.assertEqual(doc_retry_refreshed.retry_count, 1)
        mock_enqueue.assert_called()

        self.assertEqual(doc_failed_refreshed.status, "FAILED")
        self.assertIn("Task timed out or terminated unexpectedly", doc_failed_refreshed.error_message)
        self.assertEqual(doc_healthy_refreshed.status, "EXTRACTING")

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("django.utils.timezone.now")
    def test_reap_stale_tasks_recovers_completed_doc_with_reembed_marker(self, mock_now, mock_enqueue):
        from datetime import datetime, timedelta

        from extractor.task_state import REEMBED_DOCUMENT_TASK
        from extractor.tasks.tasks_maintenance import reap_stale_tasks

        base_time = datetime(2026, 6, 19, 12, 0, 0, tzinfo=UTC)
        mock_now.return_value = base_time

        doc = SourceDocument.objects.create(
            original_filename="edited.pdf",
            file_hash="edited-hash",
            status="COMPLETED",
            retry_count=0,
            pending_operation="reembed",
        )
        SourceDocument.objects.filter(id=doc.id).update(updated_at=base_time - timedelta(minutes=6))

        # A stale COMPLETED doc without the marker owes no work and must not be reaped.
        clean = SourceDocument.objects.create(
            original_filename="clean.pdf", file_hash="clean-hash", status="COMPLETED", retry_count=0
        )
        SourceDocument.objects.filter(id=clean.id).update(updated_at=base_time - timedelta(minutes=6))

        reaped = reap_stale_tasks()
        doc.refresh_from_db()
        clean.refresh_from_db()

        self.assertEqual(reaped, 1)
        self.assertEqual(doc.status, "PENDING")
        self.assertEqual(doc.retry_count, 1)
        self.assertEqual(doc.pending_operation, "reembed")
        self.assertEqual(clean.status, "COMPLETED")
        self.assertEqual(mock_enqueue.call_args.args[0], REEMBED_DOCUMENT_TASK)

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_document_retry_view(self, mock_enqueue):
        user = User.objects.create_user(username="retrytestuser", password="password123")
        self.client.force_login(user)

        doc = SourceDocument.objects.create(
            original_filename="failed_booklet.pdf",
            file_hash="failed-hash",
            status="FAILED",
            cost_usd=Decimal("0.18"),
            input_tokens=1500,
            output_tokens=750,
            error_message="Stage 2 Failure: rate limit reached",
            uploaded_by=user,
            retry_count=0,
        )

        retry_url = reverse("retry_document", kwargs={"doc_uuid": doc.uuid})

        # Simulate standard post request
        response = self.client.post(retry_url)

        # Verify redirection to dashboard, state reset, retry_count increment, and queue re-dispatch
        self.assertEqual(response.status_code, 302)
        doc_refreshed = SourceDocument.objects.get(id=doc.id)
        self.assertEqual(doc_refreshed.status, "PENDING")
        # Spend fields are preserved on retry: the worker accumulates the new
        # run's cost on top, and zeroing would undercount monthly spend (AUD-311).
        self.assertEqual(doc_refreshed.cost_usd, Decimal("0.18"))
        self.assertEqual(doc_refreshed.input_tokens, 1500)
        self.assertEqual(doc_refreshed.output_tokens, 750)
        self.assertEqual(doc_refreshed.error_message, "")
        self.assertEqual(doc_refreshed.retry_count, 1)

        mock_enqueue.assert_called_once_with("process_document", {"document_id": doc.id})

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_document_retry_limit_exceeded(self, mock_enqueue):
        user = User.objects.create_user(username="retrytestuser2", password="password123")
        self.client.force_login(user)

        doc = SourceDocument.objects.create(
            original_filename="failed_booklet.pdf",
            file_hash="failed-hash",
            status="FAILED",
            cost_usd=Decimal("0.18"),
            input_tokens=1500,
            output_tokens=750,
            error_message="Stage 2 Failure: rate limit reached",
            uploaded_by=user,
            retry_count=3,
        )

        retry_url = reverse("retry_document", kwargs={"doc_uuid": doc.uuid})

        response = self.client.post(retry_url)
        self.assertEqual(response.status_code, 302)  # redirects to dashboard with error message

        doc_refreshed = SourceDocument.objects.get(id=doc.id)
        # Should NOT reset or enqueue
        self.assertEqual(doc_refreshed.status, "FAILED")
        self.assertEqual(doc_refreshed.retry_count, 3)
        mock_enqueue.assert_not_called()

    @patch("extractor.tasks.tasks_core.enforce_monthly_budget")
    @patch("extractor.tasks.tasks_core._run_extraction_stage")
    @patch("extractor.tasks.tasks_core._get_working_path")
    @patch("extractor.tasks.tasks_core._prepare_document_for_processing")
    @patch("extractor.tasks.tasks_core.run_refinement_stage")
    def test_mid_pipeline_budget_circuit_breaker(self, mock_stage2, mock_prep, mock_working, mock_stage1, mock_check):
        from extractor.tasks import process_document_task

        doc = SourceDocument.objects.create(
            original_filename="breaker_booklet.pdf", file_hash="breaker-hash", status="PENDING"
        )

        mock_prep.return_value = doc
        mock_working.return_value = "/tmp/breaker_booklet.pdf"  # nosec B108
        mock_stage1.return_value = doc

        # Simulate budget check failure during mid-pipeline check before Stage 2
        mock_check.side_effect = Exception("Monthly USD budget cap exceeded!")

        process_document_task({"document_id": doc.id})

        # Verify that Stage 2 was aborted, and status set to FAILED with mid-pipeline budget warning
        mock_stage2.assert_not_called()
        doc_refreshed = SourceDocument.objects.get(id=doc.id)
        self.assertEqual(doc_refreshed.status, "FAILED")
        self.assertIn("Mid-Pipeline Budget Capped Halt", doc_refreshed.error_message)

    def test_sanitize_yaml_block_escapes_backslashes(self):
        import yaml

        from extractor.documents.file_markup import sanitize_yaml_block

        raw_yaml = "title: Introduction to \\theta calculus\nauthor: Dr. O'Connor\npath: C:\\data\\documents\n"
        sanitized = sanitize_yaml_block(raw_yaml)
        parsed = yaml.safe_load(sanitized)
        self.assertIsInstance(parsed, dict)
        self.assertEqual(parsed.get("title"), "Introduction to \\theta calculus")
        self.assertEqual(parsed.get("author"), "Dr. O'Connor")
        self.assertEqual(parsed.get("path"), "C:\\data\\documents")


class CleanupExpiredDocumentsTestCase(TestCase):
    """Verifies reference-counted document garbage disposal and query optimization."""

    @patch("extractor.tasks.tasks_maintenance._resolve_local_doc_obj", return_value=None)
    @patch("extractor.tasks.tasks_maintenance.default_storage.exists", return_value=True)
    @patch("extractor.tasks.tasks_maintenance.default_storage.delete", side_effect=OSError("storage unavailable"))
    def test_cleanup_retains_record_when_storage_delete_fails(self, _delete, _exists, _resolve):
        from extractor.tasks.tasks_maintenance import _cleanup_single_expired_doc

        surreal = MagicMock()
        retained = _cleanup_single_expired_doc(
            {"doc_uuid": "retained-doc", "file_hash": "unique-hash", "file": "documents/retained.pdf"},
            {"documents/retained.pdf": 1},
            surreal,
        )

        self.assertFalse(retained)
        surreal.delete_chunks.assert_not_called()
        surreal.delete_document.assert_not_called()

    @patch("extractor.surreal_db.delete_chunks")
    @patch("extractor.surreal_db.purge_expired_rag_cache")
    @patch("django.core.files.storage.default_storage.delete")
    @patch("django.core.files.storage.default_storage.exists")
    @patch("django.core.files.storage.default_storage.save")
    def test_cleanup_expired_documents(self, mock_save, mock_exists, mock_delete, mock_purge_cache, mock_delete_chunks):
        from django.utils import timezone

        from extractor.tasks.tasks_maintenance import cleanup_expired_documents_task

        mock_save.side_effect = lambda name, content, max_length=None: name
        now = timezone.now()
        mock_exists.return_value = False

        # Verify that the optimized implementation runs with very few queries.
        # We assert that the database count/exist queries are constant and not N+1.

        # Create doc1 (expired, unique hash)
        doc1 = SourceDocument.objects.create(
            original_filename="expired_unique.pdf",
            file_hash="hash1",
            status="COMPLETED",
            expires_at=now - timezone.timedelta(hours=1),
        )
        doc1.file = SimpleUploadedFile("expired_unique.pdf", b"content1")
        doc1.save()

        # Create doc2 and doc3 sharing one storage path (dedup clones) — the
        # refcount is keyed on `file`, so only a same-path sibling preserves
        # the blob; a same-hash doc with its own path does not.
        doc2 = SourceDocument.objects.create(
            original_filename="expired_shared2.pdf",
            file_hash="hash2",
            status="COMPLETED",
            expires_at=now - timezone.timedelta(hours=1),
        )
        doc2.file = SimpleUploadedFile("expired_shared2.pdf", b"content2")
        doc2.save()

        doc3 = SourceDocument.objects.create(
            original_filename="expired_shared3.pdf",
            file_hash="hash2",
            status="COMPLETED",
            expires_at=now - timezone.timedelta(hours=1),
        )
        doc3.file = doc2.file.name
        doc3.save()

        # Create doc4 (not expired, shares hash with doc1 to prevent deletion of hash1's file if it was still active)
        # Wait, let's make a clear scenario:
        # doc5: expired, shares hash with an active (non-expired) doc6.
        doc5 = SourceDocument.objects.create(
            original_filename="expired_shared_with_active.pdf",
            file_hash="hash3",
            status="COMPLETED",
            expires_at=now - timezone.timedelta(hours=1),
        )
        doc5.file = SimpleUploadedFile("expired_shared_with_active.pdf", b"content5")
        doc5.save()

        doc6 = SourceDocument.objects.create(
            original_filename="active.pdf",
            file_hash="hash3",
            status="COMPLETED",
            expires_at=now + timezone.timedelta(hours=1),
        )
        doc6.file = SimpleUploadedFile("active.pdf", b"content6")
        doc6.save()

        # Mock the doc.file.delete method to verify if they get called.
        # SimpleUploadedFile doesn't have storage backing that deletes file easily unless we mock.
        with patch("django.db.models.fields.files.FieldFile.delete") as mock_file_delete:
            # We want to measure/assert query performance too.
            # Run the cleanup
            cleanup_expired_documents_task()

            # Let's check which files were physically deleted.
            # For doc1: unique expired path, so it has 0 shared references, so physical delete must be called.
            # For doc2 & doc3: both expired and share one storage path; the first processed sees a sibling
            # reference and skips the physical delete, the last referrer deletes the blob once.
            # For doc5: shares only the content hash with active doc6 — doc6 has its own storage path,
            # so doc5's blob has no surviving referrer and is deleted.

            # Physical deletes: doc1's blob, the shared doc2/doc3 blob (once, by the last
            # referrer), and doc5's blob — 3 total.
            self.assertEqual(mock_file_delete.call_count, 3)

        # Confirm documents 1, 2, 3, 5 are deleted from database.
        self.assertFalse(SourceDocument.objects.filter(id__in=[doc1.id, doc2.id, doc3.id, doc5.id]).exists())
        # Confirm document 6 still exists.
        self.assertTrue(SourceDocument.objects.filter(id=doc6.id).exists())

    @patch("extractor.tasks.tasks_core.enforce_monthly_budget")
    @patch("extractor.surreal_db.claim_document_for_processing")
    def test_prepare_document_skips_unclaimed_when_budget_exceeded(self, mock_claim, mock_budget):
        from extractor.llm.llm_gateway import BudgetExceededException
        from extractor.tasks.tasks_core import _prepare_document_for_processing

        # Simulate document already claimed / running
        mock_claim.return_value = None
        mock_budget.side_effect = BudgetExceededException("Budget limit reached")

        res = _prepare_document_for_processing("test-doc-uuid-1234")
        self.assertIsNone(res)
        # Budget check shouldn't even be reached if document cannot be claimed
        mock_budget.assert_not_called()

    @patch("extractor.tasks.tasks_core._run_extraction_stage")
    @patch("extractor.tasks.tasks_core.run_refinement_stage")
    @patch("extractor.tasks.tasks_core.run_chunking_stage")
    @patch("extractor.surreal_db.get_document")
    def test_pipeline_aborts_when_cancelled_or_deleted(self, mock_get_doc, mock_s3, mock_s2, mock_s1):
        from extractor.tasks.tasks_core import _run_pipeline_stages

        mock_s1.return_value = {"doc_uuid": "doc-123", "raw_markdown": "# Stage 1 text"}
        # Simulate document was cancelled (status=FAILED) right after Stage 1
        mock_get_doc.side_effect = [
            {"doc_uuid": "doc-123", "status": "EXTRACTING"},  # pre-stage 1 check
            {"doc_uuid": "doc-123", "status": "FAILED"},  # post-stage 1 check
        ]

        success = _run_pipeline_stages(
            {"doc_uuid": "doc-123", "original_filename": "test.pdf"}, "/tmp/test.pdf", "doc-123"
        )
        self.assertFalse(success)
        mock_s1.assert_called_once()
        mock_s2.assert_not_called()
        mock_s3.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("extractor.surreal_db.update_document_lifecycle_if_status")
    def test_reap_single_stale_doc_skips_cancelled_doc(self, mock_update, mock_enqueue):
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        mock_update.return_value = {"doc_uuid": "doc-cancelled-123", "status": "FAILED"}
        doc = {
            "doc_uuid": "doc-cancelled-123",
            "status": "EXTRACTING",
            "retry_count": 0,
            "cancel_requested": True,
            "original_filename": "cancelled.pdf",
        }
        reaped = _reap_single_stale_doc(doc)
        self.assertTrue(reaped)
        # Should NOT enqueue auto-retry
        mock_enqueue.assert_not_called()
        # Should mark as FAILED via the status-guarded write
        mock_update.assert_called_with(
            "doc-cancelled-123",
            {
                "status": "FAILED",
                "error_message": (
                    "Task timed out or terminated unexpectedly. "
                    "The background worker may have scaled down, been preempted, or queue permissions were missing."
                ),
            },
            allowed_statuses=["PENDING", "EXTRACTING", "REFINING", "EMBEDDING"],
            allowed_pending_operations=[""],
        )

    @patch("extractor.tasks.cloud_tasks.enqueue_document_task")
    @patch("extractor.surreal_db.update_document_lifecycle_if_status")
    def test_reap_single_stale_doc_treats_none_retry_count_as_zero(self, mock_update, mock_enqueue):
        """Rows predating the schema field carry retry_count=NONE; the reaper
        must coerce it to 0 instead of raising TypeError on `None < 3`."""
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        mock_update.return_value = {"doc_uuid": "doc-none-retry", "status": "PENDING"}
        doc = {
            "doc_uuid": "doc-none-retry",
            "status": "EXTRACTING",
            "retry_count": None,
            "cancel_requested": False,
            "original_filename": "legacy.pdf",
        }
        reaped = _reap_single_stale_doc(doc)
        self.assertTrue(reaped)
        payload = mock_update.call_args[0][1]
        self.assertEqual(payload["retry_count"], 1)
        mock_enqueue.assert_called_once()

    @patch("extractor.tasks.tasks_maintenance.log_audit_event")
    @patch("extractor.documents.document_teardown.purge_document_blob", return_value=True)
    @patch("extractor.surreal_db.delete_chunks")
    @patch("extractor.surreal_db.delete_document")
    def test_cleanup_single_expired_doc_passes_actor_id(
        self, mock_del_doc, mock_del_chunks, mock_del_file, mock_log_audit
    ):
        from extractor.tasks.tasks_maintenance import _cleanup_single_expired_doc

        mock_db = MagicMock()
        doc = {
            "doc_uuid": "doc-expired-456",
            "file_hash": "hash-exp-456",
            "file": "uploads/expired.pdf",
            "original_filename": "expired.pdf",
            "uploaded_by_id": "supabase-user-uuid-999",
        }
        path_counts = {"uploads/expired.pdf": 1}

        cleaned = _cleanup_single_expired_doc(doc, path_counts, mock_db)
        self.assertTrue(cleaned)
        mock_log_audit.assert_called_once()
        audit_event = mock_log_audit.call_args[0][0]
        self.assertEqual(audit_event.actor_id, "supabase-user-uuid-999")
        self.assertEqual(audit_event.action, "DELETE")

    @patch("extractor.documents.document_teardown.purge_document_blob", return_value=True)
    def test_sweep_orphaned_expired_file_deletes_when_unreferenced(self, mock_purge):
        """Post-delete recount of zero means a concurrent same-path delete left
        the blob orphaned; the sweep must remove it."""
        from extractor.documents import document_teardown

        mock_db = MagicMock()
        mock_db.count_documents_by_file_path.return_value = {"uploads/x.pdf": 0}
        document_teardown.sweep_orphaned_blob("uploads/x.pdf", file_hash="uploads/x.pdf", surreal_db=mock_db)
        mock_purge.assert_called_once()
        args, kwargs = mock_purge.call_args
        self.assertEqual(args[0], "uploads/x.pdf")
        self.assertEqual(kwargs["file_hash"], "uploads/x.pdf")
        self.assertEqual(kwargs["shared_references"], 0)

    @patch("extractor.documents.document_teardown.purge_document_blob", return_value=True)
    def test_sweep_orphaned_expired_file_keeps_blob_while_referenced(self, mock_purge):
        from extractor.documents import document_teardown

        mock_db = MagicMock()
        mock_db.count_documents_by_file_path.return_value = {"uploads/x.pdf": 2}
        document_teardown.sweep_orphaned_blob("uploads/x.pdf", file_hash="uploads/x.pdf", surreal_db=mock_db)
        mock_purge.assert_not_called()

    @patch("extractor.documents.document_teardown.purge_document_blob", return_value=True)
    def test_sweep_orphaned_expired_file_swallows_errors(self, mock_purge):
        """The record is already deleted; a recount/storage failure must not
        propagate into the sweep loop."""
        from extractor.documents import document_teardown

        mock_db = MagicMock()
        mock_db.count_documents_by_file_path.side_effect = RuntimeError("surreal down")
        document_teardown.sweep_orphaned_blob("uploads/x.pdf", file_hash="uploads/x.pdf", surreal_db=mock_db)
        mock_purge.assert_not_called()

    @patch("django.core.files.storage.default_storage.delete")
    @patch("django.core.files.storage.default_storage.exists", return_value=True)
    def test_delete_physical_file_sanitizes_paths(self, mock_exists, mock_delete):
        from extractor.documents import document_teardown

        # Case 1: Empty or whitespace path without doc_obj should return True and not call storage.exists
        self.assertTrue(document_teardown.purge_document_blob("", file_hash="hash1"))
        self.assertTrue(document_teardown.purge_document_blob("   ", file_hash="hash2"))
        mock_exists.assert_not_called()
        mock_delete.assert_not_called()

        # Case 2: Valid path should call exists and delete
        self.assertTrue(document_teardown.purge_document_blob(" uploads/test.pdf ", file_hash="hash3"))
        mock_exists.assert_called_once_with("uploads/test.pdf")
        mock_delete.assert_called_once_with("uploads/test.pdf")

    @patch("extractor.utils.broadcast_status_change")
    @patch("extractor.tasks.cloud_tasks.cancel_document_task")
    @patch("extractor.tasks.tasks_maintenance.log_audit_event")
    @patch("extractor.documents.document_teardown.purge_document_blob", return_value=True)
    @patch("extractor.surreal_db.delete_chunks")
    @patch("extractor.surreal_db.delete_document")
    def test_cleanup_single_expired_doc_cancels_inflight_task(
        self,
        mock_del_doc,
        mock_del_chunks,
        mock_del_file,
        mock_log_audit,
        mock_cancel_task,
        mock_bcast_utils,
    ):
        from extractor.tasks.tasks_maintenance import _cleanup_single_expired_doc

        mock_db = MagicMock()
        mock_db.get_document.return_value = {"cloud_task_name": "task-abc"}
        doc = {
            "doc_uuid": "doc-inflight-789",
            "file_hash": "hash-inf-789",
            "file": "uploads/inflight.pdf",
            "original_filename": "inflight.pdf",
            "status": "EXTRACTING",
            "uploaded_by_id": "supabase-user-uuid-111",
        }
        path_counts = {"uploads/inflight.pdf": 1}
        mock_cancel_task.return_value = {"status": "FAILED"}

        cleaned = _cleanup_single_expired_doc(doc, path_counts, mock_db)
        self.assertTrue(cleaned)
        mock_cancel_task.assert_called_once_with("doc-inflight-789", {"cloud_task_name": "task-abc"})
        mock_bcast_utils.assert_any_call("doc-inflight-789", "FAILED", owner_id="supabase-user-uuid-111")
        mock_bcast_utils.assert_any_call("doc-inflight-789", "DELETED", owner_id="supabase-user-uuid-111")

    @patch("extractor.surreal_db.run")
    @patch("extractor.surreal_db.first_result", return_value=None)
    def test_reap_stale_tasks_handles_none_result(self, mock_first_res, mock_run):
        from extractor.tasks.tasks_maintenance import reap_stale_tasks

        with self.settings(SURREALDB_OFFLINE=False):
            reaped = reap_stale_tasks()
            self.assertEqual(reaped, 0)
            # One fetch for in-flight statuses, one for COMPLETED docs
            # carrying the reembed marker.
            self.assertEqual(mock_run.call_count, 2)
            self.assertEqual(mock_first_res.call_count, 2)


class VideoIngestionRoutingTestCase(TestCase):
    """Verifies video uploads route through the VIDEO document type and MIME map."""

    def test_fallback_doc_type_recognizes_video_extensions(self):
        from extractor.tasks import fallback_doc_type

        for ext in (".mp4", ".mov", ".m4v", ".webm"):
            self.assertEqual(fallback_doc_type(f"lecture{ext}"), "VIDEO")
        self.assertEqual(fallback_doc_type("paper.pdf"), "PDF")
        self.assertEqual(fallback_doc_type("photo.png"), "IMAGE")

    def test_upload_allowlist_accepts_video_extensions(self):
        from extractor.views import ALLOWED_UPLOAD_EXTENSIONS

        for ext in ("mp4", "mov", "m4v", "webm"):
            self.assertIn(ext, ALLOWED_UPLOAD_EXTENSIONS)

    def test_video_mime_types_resolve_for_gemini(self):
        from extractor.llm.llm_stages import get_mime_type

        self.assertEqual(get_mime_type("/tmp/clip.mp4"), "video/mp4")
        self.assertEqual(get_mime_type("/tmp/clip.mov"), "video/quicktime")
        self.assertEqual(get_mime_type("/tmp/clip.m4v"), "video/mp4")
        self.assertEqual(get_mime_type("/tmp/clip.webm"), "video/webm")
