"""Direct tests for extractor.documents.document_teardown blob lifecycle helpers."""

from unittest.mock import patch

from django.test import SimpleTestCase


class OrphanBlobSweepTests(SimpleTestCase):
    """Post-delete recount decides whether a shared-path blob may be purged."""

    @patch("extractor.documents.document_teardown.purge_document_blob")
    @patch("extractor.surreal_db.count_documents_by_file_path")
    def test_sweep_removes_blob_when_last_ref_gone(self, mock_count, mock_purge):
        """A concurrent same-path delete can leave the blob with zero referrers
        after our record is gone; the post-delete recount must purge it."""
        from extractor.documents import document_teardown

        mock_count.return_value = {"uploads/x.pdf": 0}
        document_teardown.sweep_orphaned_blob("uploads/x.pdf", file_hash="hash-orphan")
        mock_purge.assert_called_once()
        args, kwargs = mock_purge.call_args
        self.assertEqual(args[0], "uploads/x.pdf")
        self.assertEqual(kwargs["file_hash"], "hash-orphan")
        self.assertEqual(kwargs["shared_references"], 0)

    @patch("extractor.documents.document_teardown.purge_document_blob")
    @patch("extractor.surreal_db.count_documents_by_file_path")
    def test_sweep_keeps_blob_while_referenced(self, mock_count, mock_purge):
        from extractor.documents import document_teardown

        mock_count.return_value = {"uploads/x.pdf": 2}
        document_teardown.sweep_orphaned_blob("uploads/x.pdf", file_hash="hash-kept")
        mock_purge.assert_not_called()

    @patch("extractor.documents.document_teardown.purge_document_blob")
    @patch("extractor.surreal_db.count_documents_by_file_path")
    def test_sweep_swallows_errors(self, mock_count, mock_purge):
        """The record delete already succeeded; sweep failures must not surface."""
        from extractor.documents import document_teardown

        mock_count.side_effect = RuntimeError("surreal down")
        document_teardown.sweep_orphaned_blob("uploads/x.pdf", file_hash="hash-x")
        mock_purge.assert_not_called()


class PurgeDocumentBlobTests(SimpleTestCase):
    """Physical blob deletion sanitizes paths and no-ops on empty input."""

    @patch("django.core.files.storage.default_storage.delete")
    @patch("django.core.files.storage.default_storage.exists", return_value=True)
    def test_purge_document_blob_sanitizes_paths(self, mock_exists, mock_delete):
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
