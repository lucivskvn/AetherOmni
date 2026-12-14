"""Unit tests for extractor.documents.document_lifecycle requeue CAS."""

from unittest.mock import patch

from django.test import SimpleTestCase

from extractor.documents import document_lifecycle
from extractor.models import DocumentStatus
from extractor.task_state import CANCEL_REQUESTED, PENDING_OPERATION


class RequeueDocumentForReprocessingTests(SimpleTestCase):
    def _raw(self, **overrides):
        doc = {"status": DocumentStatus.FAILED, "pending_operation": "", "uploaded_by_id": "actor-1"}
        doc.update(overrides)
        return doc

    @patch("extractor.surreal_db.update_document_cas")
    def test_failed_retry_increments_retry_count(self, mock_cas):
        mock_cas.return_value = {"id": "doc-1"}
        outcome = document_lifecycle.requeue_document_for_reprocessing(
            "doc-1", self._raw(), retry_count=2, is_restart=False
        )
        self.assertIsNotNone(outcome)
        self.assertFalse(outcome.reembed_only)
        payload = mock_cas.call_args[0][1]
        self.assertEqual(payload["status"], DocumentStatus.PENDING)
        self.assertEqual(payload["retry_count"], 3)
        self.assertEqual(payload[PENDING_OPERATION], "")
        self.assertFalse(payload[CANCEL_REQUESTED])
        self.assertIn("updated_at", payload)
        self.assertNotIn("cost_usd", payload)
        self.assertEqual(
            mock_cas.call_args[1]["allowed_statuses"],
            [DocumentStatus.PENDING, DocumentStatus.FAILED, DocumentStatus.COMPLETED],
        )
        self.assertEqual(mock_cas.call_args[1]["allowed_pending_operations"], [""])

    @patch("extractor.surreal_db.update_document_cas")
    def test_restart_resets_retry_count(self, mock_cas):
        mock_cas.return_value = {"id": "doc-1"}
        document_lifecycle.requeue_document_for_reprocessing(
            "doc-1", self._raw(status=DocumentStatus.COMPLETED), retry_count=3, is_restart=True
        )
        self.assertEqual(mock_cas.call_args[0][1]["retry_count"], 0)

    @patch("extractor.surreal_db.update_document_cas")
    def test_pending_reembed_marker_preserved_and_flagged(self, mock_cas):
        mock_cas.return_value = {"id": "doc-1"}
        outcome = document_lifecycle.requeue_document_for_reprocessing(
            "doc-1", self._raw(pending_operation="reembed"), retry_count=0, is_restart=False
        )
        self.assertTrue(outcome.reembed_only)
        self.assertEqual(mock_cas.call_args[0][1][PENDING_OPERATION], "reembed")
        self.assertEqual(mock_cas.call_args[1]["allowed_pending_operations"], ["reembed"])

    @patch("extractor.surreal_db.update_document_cas", return_value=None)
    def test_cas_rejection_returns_none(self, _mock_cas):
        self.assertIsNone(
            document_lifecycle.requeue_document_for_reprocessing("doc-1", self._raw(), retry_count=0, is_restart=False)
        )
