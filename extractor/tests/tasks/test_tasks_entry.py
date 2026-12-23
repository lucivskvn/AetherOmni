"""Direct tests for extractor.tasks.tasks_entry stage orchestration and re-embed."""

import os
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from extractor.models import SourceDocument


class ReembeddingTestCase(TestCase):
    """Verifies that manually edited documents can be successfully re-chunked and re-embedded in the background."""

    @patch("extractor.tasks.tasks_entry.log_audit_event")
    @patch("extractor.tasks.tasks_entry.generate_surreal_embeddings")
    @patch("extractor.surreal_db.recreate_chunks")
    def test_reembed_edited_document_task(self, mock_recreate, mock_embeddings, mock_log_audit):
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

    @patch("extractor.tasks.tasks_entry.log_audit_event")
    @patch("extractor.tasks.tasks_entry.generate_surreal_embeddings")
    @patch("extractor.surreal_db.recreate_chunks")
    @patch("extractor.surreal_db.invalidate_document_rag_caches")
    def test_reembed_completion_reinvalidates_rag_caches(
        self, mock_invalidate, mock_recreate, mock_embeddings, mock_log_audit
    ):
        """Regression pin: the completion write must purge window-straddler cache entries.

        Answers generated between the save-time purge and the re-embed completion
        were grounded in pre-edit chunks yet cite the document — without a second
        invalidation once fresh chunks are authoritative they serve stale content
        for the 7-day semantic TTL.
        """
        doc = SourceDocument.objects.create(
            original_filename="sample.txt",
            file_hash="sample-hash-2",
            title="Title",
            status="COMPLETED",
            refined_markdown="Edited paragraph one.\n\nEdited paragraph two.",
            pending_operation="reembed",
        )
        mock_embeddings.return_value = [[0.1] * 768]

        from extractor.tasks import reembed_edited_document_task

        reembed_edited_document_task({"document_id": doc.id})

        doc.refresh_from_db()
        self.assertEqual(doc.status, "COMPLETED")
        mock_invalidate.assert_called_once_with(str(doc.id))

    @patch("extractor.surreal_db.invalidate_document_rag_caches")
    @patch("extractor.surreal_db.update_document", return_value={"doc_uuid": "u1", "status": "COMPLETED"})
    def test_full_pipeline_completion_purges_window_straddler_caches(self, mock_update, mock_invalidate):
        """Regression pin: the full-pipeline completion write must close the staleness window.

        Restarted documents keep their pre-restart chunks queryable until the
        stage-3 recreate, and the requeue-time purge cannot reach RAG cache
        entries written mid-processing. The owner scope key hashes the uuid SET
        — unchanged by an in-place re-completion — so without a completion purge
        those stale-grounded entries serve for the 7-day TTL. The re-embed path
        already closes this window; the full pipeline must too.
        """
        from extractor.tasks.tasks_pipeline import _finalize_stage3_completion

        result = _finalize_stage3_completion("u1", 3, 30)

        self.assertIsNotNone(result)
        mock_invalidate.assert_called_once_with("u1")

    @patch("extractor.surreal_db.invalidate_document_rag_caches")
    @patch("extractor.surreal_db.update_document", return_value=None)
    def test_full_pipeline_failed_completion_write_skips_purge(self, mock_update, mock_invalidate):
        """A completion write that did not land must not purge: the fresh chunks
        are not authoritative, so existing cache entries remain the best truth
        available and purging would only amplify the outage into cache misses."""
        from extractor.tasks.tasks_pipeline import _finalize_stage3_completion

        result = _finalize_stage3_completion("u1", 3, 30)

        self.assertIsNone(result)
        mock_invalidate.assert_not_called()

    @patch("extractor.tasks.tasks_entry.enforce_monthly_budget")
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
        # Budget exhaustion is transient-by-month and the corpus is intact —
        # the cap fired before any paid batch, so chunk replacement never ran.
        # Failing the document would strand it FAILED+reembed, a state no
        # sweep scans, permanently orphaning the debt behind a false verdict.
        # The transient-failure restore path applies: COMPLETED with the
        # re-embed marker preserved for the reaper's recovery leg.
        self.assertEqual(doc.status, "COMPLETED")
        self.assertEqual(doc.pending_operation, "reembed")
        mock_recreate.assert_not_called()

    @patch("extractor.tasks.tasks_entry.log_audit_event")
    @patch("extractor.tasks.tasks_entry.chunk_document_semantically", return_value=[])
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

    @patch("extractor.tasks.tasks_entry.log_audit_event")
    @patch("extractor.tasks.tasks_entry.broadcast_status_change")
    @patch("extractor.tasks.tasks_entry.generate_surreal_embeddings")
    def test_reembed_transient_failure_preserves_pending_marker(self, mock_embeddings, _mock_broadcast, _mock_audit):
        """A transient failure before any chunk write restores COMPLETED but
        MUST keep pending_operation='reembed': the reaper's COMPLETED+reembed
        scan leg is the designed recovery path, and clearing the marker
        strands the edit permanently — RAG keeps serving pre-edit vectors
        with no signal while the user was told re-indexing succeeded."""
        doc = SourceDocument.objects.create(
            original_filename="transient.txt",
            file_hash="transient-hash",
            status="COMPLETED",
            refined_markdown="Paragraph one.\n\nParagraph two.",
            pending_operation="reembed",
        )
        mock_embeddings.side_effect = RuntimeError("spend snapshot hiccup")

        from extractor.tasks import reembed_edited_document_task

        reembed_edited_document_task({"document_id": doc.id})

        doc.refresh_from_db()
        self.assertEqual(doc.status, "COMPLETED")
        self.assertEqual(doc.pending_operation, "reembed")

    @patch("extractor.tasks.tasks_entry.broadcast_status_change")
    @patch("extractor.tasks.tasks_entry.generate_surreal_embeddings")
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

    @patch("extractor.tasks.tasks_entry.enforce_monthly_budget")
    @patch("extractor.tasks.tasks_entry.log_audit_event")
    @patch("extractor.surreal_db.recreate_chunks")
    def test_reembed_editor_save_shape_restores_pending_not_failed(self, mock_recreate, mock_audit, mock_budget):
        """Regression pin: the editor-save producer writes PENDING+reembed directly,
        so EVERY capped re-embed of a manually edited document reads prior PENDING.
        A COMPLETED-only restore guard strands all of them FAILED+reembed — a state
        no sweep scans. The restore must return the pre-claim status (PENDING),
        keep the marker, and record the deferral honestly in the audit trail."""
        from extractor.llm.llm_gateway import BudgetExceededException

        mock_budget.side_effect = BudgetExceededException("Monthly budget limit reached")

        doc = SourceDocument.objects.create(
            original_filename="edited.txt",
            file_hash="edited-hash",
            title="Edited",
            status="PENDING",
            refined_markdown="Manually edited paragraph one.\n\nManually edited paragraph two.",
            pending_operation="reembed",
        )

        from extractor.tasks import reembed_edited_document_task

        reembed_edited_document_task({"document_id": doc.id})

        doc.refresh_from_db()
        self.assertEqual(doc.status, "PENDING")
        self.assertEqual(doc.pending_operation, "reembed")
        mock_recreate.assert_not_called()
        actions = [c.args[0].action for c in mock_audit.call_args_list]
        self.assertIn("REEMBED_DEFERRED", actions)
        self.assertNotIn("EXTRACTION_FAILED", actions)


class StageOrchestrationTestCase(TestCase):
    """Working-path acquisition, stage-1 handoff, and pipeline abort coverage."""

    def test_get_working_path_local_missing_fallback(self):
        from extractor.tasks.tasks_entry import _get_working_path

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

    @patch("extractor.tasks.tasks_entry.broadcast_status_change")
    @patch("extractor.tasks.tasks_entry._acquire_stage1_raw_markdown")
    def test_run_stage1_offline_broadcasts_refining_without_crashing(self, mock_acquire, mock_bcast):
        """Offline _run_extraction_stage gets a SourceDocument model, not a dict — the
        REFINING broadcast must not call .get() on it (AUD-397)."""
        from extractor.tasks.tasks_entry import _run_extraction_stage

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

    @patch("extractor.tasks.tasks_entry.broadcast_status_change")
    @patch("extractor.tasks.tasks_entry._acquire_stage1_raw_markdown")
    @patch("extractor.tasks.tasks_entry._get_doc_info_stage1")
    @patch("extractor.surreal_db.update_document")
    def test_run_stage1_online_returns_post_write_doc_for_stage2(
        self, mock_update, mock_info, mock_acquire, mock_bcast
    ):
        """Stage 2 consumes ``doc["raw_markdown"]``; the dict fetched before
        Stage 1 still holds the upload-time empty value, so the stage must
        return the post-write row (or the merged write) — not the stale doc."""
        from extractor.tasks.stage_results import Stage1Result
        from extractor.tasks.tasks_entry import _run_extraction_stage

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
        mock_bcast.assert_called_once()
        self.assertEqual(mock_bcast.call_args.args[1], "REFINING")

    @patch("extractor.tasks.tasks_entry.broadcast_status_change")
    @patch("extractor.tasks.tasks_entry._acquire_stage1_raw_markdown")
    @patch("extractor.tasks.tasks_entry._get_doc_info_stage1")
    @patch("extractor.surreal_db.update_document", return_value=None)
    def test_run_stage1_online_fenced_out_write_skips_refining_broadcast(
        self, mock_update, mock_info, mock_acquire, mock_bcast
    ):
        """L2 regression pin: a fenced-out write (superseded worker or
        cancelled document) never transitioned the row to REFINING, so
        broadcasting REFINING would tell clients a lie that contradicts the
        owning lane's status. The stage still falls back to the merged view
        and the next check_pipeline_active fence aborts the cancelled work."""
        from extractor.tasks.stage_results import Stage1Result
        from extractor.tasks.tasks_entry import _run_extraction_stage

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

        with self.settings(SURREALDB_OFFLINE=False):
            result = _run_extraction_stage("/tmp/unused", "doc-1")

        mock_bcast.assert_not_called()
        # The merged fallback still carries the stage output for the fence
        # check downstream — only the broadcast is suppressed.
        self.assertEqual(result["raw_markdown"], "# Real OCR text")

    @patch("extractor.gcp.gcs.get_gcs_bucket")
    @patch("extractor.surreal_db.get_document")
    def test_get_working_path_surreal_accepts_django_storage_object_key(self, mock_get_document, mock_get_bucket):
        from extractor.tasks.tasks_entry import _get_working_path_surreal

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

    @patch("extractor.tasks.tasks_entry.enforce_monthly_budget")
    @patch("extractor.tasks.tasks_entry._run_extraction_stage")
    @patch("extractor.tasks.tasks_entry._get_working_path")
    @patch("extractor.tasks.tasks_entry._prepare_document_for_processing")
    @patch("extractor.tasks.tasks_entry.run_refinement_stage")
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

    @patch("extractor.tasks.tasks_entry.enforce_monthly_budget")
    @patch("extractor.surreal_db.claim_document_for_processing")
    def test_prepare_document_skips_unclaimed_when_budget_exceeded(self, mock_claim, mock_budget):
        from extractor.llm.llm_gateway import BudgetExceededException
        from extractor.tasks.tasks_entry import _prepare_document_for_processing

        # Simulate document already claimed / running
        mock_claim.return_value = None
        mock_budget.side_effect = BudgetExceededException("Budget limit reached")

        res = _prepare_document_for_processing("test-doc-uuid-1234")
        self.assertIsNone(res)
        # Budget check shouldn't even be reached if document cannot be claimed
        mock_budget.assert_not_called()

    @patch("extractor.tasks.tasks_entry._prepare_document_for_processing")
    @patch("extractor.tasks.tasks_entry._run_pipeline_stages")
    @patch("extractor.tasks.tasks_entry._get_working_path")
    @patch("extractor.tasks.tasks_entry.start_pipeline_heartbeat")
    def test_pipeline_enriches_sentry_scope_with_owner_uuid(self, mock_hb, mock_path, mock_stages, mock_prep):
        """T8-OBS1: worker extraction errors must carry the data owner's opaque
        UUID in Sentry so per-tenant blast radius is visible."""
        from extractor.tasks import process_document_task

        mock_prep.return_value = {"doc_uuid": "doc-1", "uploaded_by_id": "owner-uuid-42", "status": "EXTRACTING"}
        mock_path.return_value = "/tmp/doc1.pdf"  # nosec B108
        mock_hb.return_value = MagicMock()

        with patch("core.sentry_scope.enrich_sentry_user_scope") as mock_enrich:
            process_document_task({"document_uuid": "doc-1"})
        mock_enrich.assert_called_once_with("owner-uuid-42")

    @patch("extractor.tasks.tasks_entry._run_pipeline_stage")
    def test_pipeline_log_neutralizes_newlines_in_original_filename(self, mock_stage):
        """CWE-117: a crafted upload filename with embedded newlines must never
        forge additional physical log lines in worker telemetry."""
        from extractor.tasks.tasks_entry import _run_pipeline_stages

        mock_stage.return_value = (False, {"doc_uuid": "doc-123"})
        evil_name = "invoice.pdf\n[ERROR] forged admin action user=admin"
        with self.assertLogs("extractor.tasks.tasks_entry", level="INFO") as captured:
            _run_pipeline_stages({"doc_uuid": "doc-123", "original_filename": evil_name}, "/tmp/x.pdf", "doc-123")
        joined = chr(10).join(captured.output)
        # No raw newline from the attacker payload survives into any record.
        self.assertNotIn("invoice.pdf\n[ERROR]", joined)
        # The escaped two-character sequence is preserved for forensics.
        self.assertIn("invoice.pdf" + chr(92) + "n[ERROR]", joined)

    @patch("extractor.tasks.tasks_entry._run_extraction_stage")
    @patch("extractor.tasks.tasks_entry.run_refinement_stage")
    @patch("extractor.tasks.tasks_entry.run_chunking_stage")
    @patch("extractor.surreal_db.get_document")
    def test_pipeline_aborts_when_cancelled_or_deleted(self, mock_get_doc, mock_s3, mock_s2, mock_s1):
        from extractor.tasks.tasks_entry import _run_pipeline_stages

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


class ReembedSentryEnrichmentPin(TestCase):
    """Regression pin: re-embedding failures are tenant-scoped — the task must
    tag the Sentry scope with the document owner's opaque id after claim."""

    @patch("extractor.tasks.tasks_entry.log_audit_event")
    @patch("extractor.tasks.tasks_entry.generate_surreal_embeddings")
    @patch("extractor.surreal_db.recreate_chunks")
    def test_reembed_enriches_scope_with_owner(self, mock_recreate, mock_embeddings, mock_log_audit):
        from django.contrib.auth.models import User

        owner = User.objects.create_user(username="reembed-owner", password="pw")
        doc = SourceDocument.objects.create(
            original_filename="owned.txt",
            file_hash="owned-hash",
            title="Owned",
            status="COMPLETED",
            refined_markdown="paragraph one.\n\nparagraph two.",
            pending_operation="reembed",
            uploaded_by=owner,
        )
        mock_embeddings.return_value = [[0.1] * 768]

        from extractor.tasks import reembed_edited_document_task

        with patch("core.sentry_scope.enrich_sentry_user_scope") as mock_enrich:
            reembed_edited_document_task({"document_id": doc.id})
        mock_enrich.assert_called_once_with(str(owner.id))


class Stage1ProductionFlushTests(TestCase):
    """Round-9 review on #577: production-time cost commitment. The OCR cache
    write is ordered strictly after the spend commit — a hit may only ever be
    reachable when the production cost already landed, so zero-cost hits are
    correct and the original R9-1 evasion is structurally impossible."""

    def _doc(self):
        return {
            "doc_uuid": "doc-flush-1",
            "file_hash": "fh-prod",
            "uploaded_by_id": "owner-1",
        }

    def _ocr_result(self):
        return {
            "raw_markdown": "# ocr output long enough to matter",
            "cost_usd": 0.05,
            "input_tokens": 120,
            "output_tokens": 60,
        }

    def _run_acquire(self):
        from extractor.tasks.tasks_entry import _acquire_stage1_raw_markdown

        return _acquire_stage1_raw_markdown(
            "/tmp/nonexistent-scan.pdf", "scan.pdf", self._doc(), "fh-prod", "doc-display"
        )

    def test_cache_written_after_successful_flush_without_cost_fields(self):
        with (
            patch("extractor.tasks.tasks_entry._get_existing_or_cached_markdown", return_value=None),
            patch("extractor.tasks.tasks_entry.run_stage1_multimodal_ocr", return_value=self._ocr_result()),
            patch("extractor.tasks.tasks_entry.determine_actual_page_count", return_value=2),
            patch("extractor.tasks.tasks_entry._flush_incremental_cost", return_value=True) as mock_flush,
            patch("extractor.tasks.tasks_entry.surreal_db.kv_cache_set_if_document_exists") as mock_cache,
        ):
            result = self._run_acquire()

        mock_flush.assert_called_once()
        self.assertEqual(mock_flush.call_args[0][0], "doc-flush-1")
        self.assertEqual(mock_flush.call_args[0][1], Decimal("0.05"))
        mock_cache.assert_called_once()
        payload = mock_cache.call_args[0][1]
        self.assertNotIn("cost_usd", payload)
        self.assertNotIn("input_tokens", payload)
        self.assertEqual(result.flushed_cost_usd, Decimal("0.05"))
        self.assertEqual(result.cost_usd, Decimal("0.05"))

    def test_cache_skipped_when_flush_fails_but_stage_completes(self):
        with (
            patch("extractor.tasks.tasks_entry._get_existing_or_cached_markdown", return_value=None),
            patch("extractor.tasks.tasks_entry.run_stage1_multimodal_ocr", return_value=self._ocr_result()),
            patch("extractor.tasks.tasks_entry.determine_actual_page_count", return_value=2),
            patch("extractor.tasks.tasks_entry._flush_incremental_cost", return_value=False),
            patch("extractor.tasks.tasks_entry.surreal_db.kv_cache_set_if_document_exists") as mock_cache,
        ):
            result = self._run_acquire()

        # The document pipeline proceeds and boundary accounting commits the
        # spend — only the redelivery optimization is lost.
        mock_cache.assert_not_called()
        self.assertEqual(result.cost_usd, Decimal("0.05"))
        self.assertEqual(result.flushed_cost_usd, Decimal("0.0"))

    def test_rejection_flushes_billed_spend_and_propagates(self):
        from extractor.llm.llm_transport import AbnormalFinishError

        rejection = AbnormalFinishError(
            "truncated", input_tokens=100, output_tokens=4000, finish_reason="MAX_TOKENS", served_flex=True
        )
        with (
            patch("extractor.tasks.tasks_entry._get_existing_or_cached_markdown", return_value=None),
            patch("extractor.tasks.tasks_entry.run_stage1_multimodal_ocr", side_effect=rejection),
            patch("extractor.tasks.tasks_entry._flush_incremental_cost", return_value=True) as mock_flush,
            patch("extractor.tasks.tasks_entry.calculate_gemini_cost", return_value=Decimal("0.012")) as mock_cost,
            patch("extractor.tasks.tasks_entry.surreal_db.kv_cache_set_if_document_exists") as mock_cache,
            self.assertRaises(AbnormalFinishError),
        ):
            self._run_acquire()

        # The rejection's tokens are priced with the SERVED tier and flushed —
        # rejection-shaped inputs must not become a budget-evasion channel.
        mock_cost.assert_called_once()
        self.assertEqual(mock_cost.call_args[1].get("served_flex") or mock_cost.call_args[0][3], True)
        mock_flush.assert_called_once()
        self.assertEqual(mock_flush.call_args[0][1], Decimal("0.012"))
        mock_cache.assert_not_called()

    def test_rejection_flush_failure_annotates_retry_context(self):
        """Round-3 on #577 (T2-class): when the first rejection flush fails,
        the exception must carry the retry context — cost and the SAME nonce —
        so the failure boundary can re-flush with watermark dedupe safety."""
        from extractor.llm.llm_transport import AbnormalFinishError

        rejection = AbnormalFinishError("truncated", input_tokens=100, output_tokens=4000, finish_reason="MAX_TOKENS")
        with (
            patch("extractor.tasks.tasks_entry._get_existing_or_cached_markdown", return_value=None),
            patch("extractor.tasks.tasks_entry.run_stage1_multimodal_ocr", side_effect=rejection),
            patch("extractor.tasks.tasks_entry._flush_incremental_cost", return_value=False),
            patch("extractor.tasks.tasks_entry.calculate_gemini_cost", return_value=Decimal("0.012")),
            self.assertRaises(AbnormalFinishError) as caught,
        ):
            self._run_acquire()

        exc = caught.exception
        self.assertTrue(hasattr(exc, "unflushed_spend"), "failed flush must annotate retry context")
        cost, nonce = exc.unflushed_spend
        self.assertEqual(cost, Decimal("0.012"))
        self.assertTrue(nonce, "nonce must be minted for watermark dedupe")

    def test_failure_boundary_reflushes_with_same_watermark(self):
        """Round-3 on #577: the failure handler replays the rejection flush
        with the SAME (nonce, seq) identity — a first attempt that committed
        but misreported is deduped by the watermark, so retrying can never
        double-charge."""
        from decimal import Decimal as D

        import extractor.tasks.tasks_entry as te

        class FakeRejection(Exception):
            pass

        rejection = FakeRejection("boom")
        rejection.unflushed_spend = (D("0.012"), "nonce-abc")

        flush_calls = []

        def fake_flush(doc_uuid, delta, run, seq):
            flush_calls.append((str(doc_uuid), delta, run, seq))
            return True

        with (
            patch.object(te, "_flush_incremental_cost", side_effect=fake_flush),
            patch.object(te, "_fail_document") as mock_fail,
        ):
            te._handle_stage_failure("doc-1", "Stage 1", rejection)

        self.assertEqual(len(flush_calls), 1)
        _, delta, run, seq = flush_calls[0]
        self.assertEqual(delta, D("0.012"))
        self.assertEqual(run, "nonce-abc")
        self.assertEqual(seq, 1, "same watermark identity — dedupe depends on it")
        mock_fail.assert_called_once()

    def test_failure_boundary_without_annotation_skips_reflush(self):
        """No annotation → no reflush — ordinary failures must not trigger
        spend writes."""
        import extractor.tasks.tasks_entry as te

        with (
            patch.object(te, "_flush_incremental_cost") as mock_flush,
            patch.object(te, "_fail_document"),
        ):
            te._handle_stage_failure("doc-1", "Stage 2", RuntimeError("ordinary"))
        mock_flush.assert_not_called()
