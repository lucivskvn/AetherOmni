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
