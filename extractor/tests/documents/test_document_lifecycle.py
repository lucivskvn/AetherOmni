"""Unit tests for extractor.documents.document_lifecycle requeue CAS."""

import uuid
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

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

    @patch("extractor.surreal_db.update_document_cas")
    def test_rotation_identity_rides_cas_payload_and_fence(self, mock_cas):
        """P2-3: the minted identity must rotate inside the same mutation as
        the status flip, fenced on the observed prior identity — otherwise a
        superseded delivery can claim between the two writes and orphan the
        document with a live-looking claim."""
        mock_cas.return_value = {"id": "doc-1"}
        document_lifecycle.requeue_document_for_reprocessing(
            "doc-1",
            self._raw(cloud_task_name="tasks/previous-identity"),
            retry_count=0,
            is_restart=False,
            new_cloud_task_name="tasks/minted-identity",
        )
        payload = mock_cas.call_args[0][1]
        self.assertEqual(payload["cloud_task_name"], "tasks/minted-identity")
        self.assertEqual(mock_cas.call_args[1]["allowed_cloud_task_names"], ["tasks/previous-identity"])

    @patch("extractor.surreal_db.update_document_cas")
    def test_rotation_fence_treats_missing_identity_as_blank(self, mock_cas):
        """Rows predating enforcement carry no identity key in the snapshot;
        the fence must observe blank so legacy rows stay requeueable."""
        mock_cas.return_value = {"id": "doc-1"}
        document_lifecycle.requeue_document_for_reprocessing(
            "doc-1", self._raw(), retry_count=0, is_restart=False, new_cloud_task_name="tasks/minted"
        )
        self.assertEqual(mock_cas.call_args[1]["allowed_cloud_task_names"], [""])

    @patch("extractor.surreal_db.update_document_cas")
    def test_no_rotation_without_minted_identity(self, mock_cas):
        """Legacy callers (no minted identity) must not write or fence the
        identity field at all — the pre-P2-3 shape stays byte-identical."""
        mock_cas.return_value = {"id": "doc-1"}
        document_lifecycle.requeue_document_for_reprocessing("doc-1", self._raw(), retry_count=0, is_restart=False)
        self.assertNotIn("cloud_task_name", mock_cas.call_args[0][1])
        self.assertIsNone(mock_cas.call_args[1]["allowed_cloud_task_names"])


class OfflineIdentityMachineryTests(TestCase):
    """Offline-leg parity for the P2-3 identity machinery against the ORM."""

    def _create_doc(self, **overrides):
        from extractor.models import SourceDocument

        fields = {
            "original_filename": "offline.pdf",
            "file_hash": f"hash-{uuid.uuid4().hex[:8]}",
            "status": "FAILED",
        }
        fields.update(overrides)
        return SourceDocument.objects.create(**fields)

    def test_persist_identity_writes_blank_refuses_foreign(self):
        from extractor import surreal_db

        doc = self._create_doc()
        uuid_str = str(doc.uuid)
        self.assertTrue(surreal_db.persist_document_task_identity(uuid_str, "tasks/first"))
        self.assertTrue(surreal_db.persist_document_task_identity(uuid_str, "tasks/first"))
        self.assertFalse(surreal_db.persist_document_task_identity(uuid_str, "tasks/foreign"))
        doc.refresh_from_db()
        self.assertEqual(doc.cloud_task_name, "tasks/first")

    def test_cas_identity_fence_rejects_rotated_row_offline(self):
        from extractor import surreal_db

        doc = self._create_doc(cloud_task_name="tasks/identity-a")
        uuid_str = str(doc.uuid)
        winner = surreal_db.update_document_cas(
            uuid_str,
            {"status": "PENDING", "cloud_task_name": "tasks/identity-b"},
            allowed_statuses=["FAILED"],
            allowed_cloud_task_names=["tasks/identity-a"],
        )
        self.assertIsNotNone(winner)
        loser = surreal_db.update_document_cas(
            uuid_str,
            {"status": "PENDING", "cloud_task_name": "tasks/identity-c"},
            allowed_statuses=["FAILED", "PENDING"],
            allowed_cloud_task_names=["tasks/identity-a"],
        )
        self.assertIsNone(loser)
        doc.refresh_from_db()
        self.assertEqual(doc.cloud_task_name, "tasks/identity-b")
