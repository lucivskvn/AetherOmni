"""Unit tests for backfill_metadata management command."""

import datetime
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings

from extractor.models import SourceDocument


@override_settings(DEBUG=True, SURREALDB_OFFLINE=True)
class BackfillMetadataCommandTest(TestCase):
    """Covers the created-at cutoff and the missing-metadata selection branches.

    The command re-queues COMPLETED documents created before 2026-07-16 whose
    publisher is empty/Unknown or whose doi is empty. Three fixtures isolate
    each exclusion reason so neither filter can silently widen.
    """

    def setUp(self):
        old = datetime.datetime(2026, 7, 10, tzinfo=datetime.UTC)

        self.doc_needing_backfill = SourceDocument.objects.create(
            original_filename="old_doc.pdf",
            file_hash="hash1",
            title="Old Doc",
            status="COMPLETED",
            publisher="Unknown",
            doi="",
        )
        SourceDocument.objects.filter(id=self.doc_needing_backfill.id).update(created_at=old)

        # Old enough but metadata-complete: excluded by the metadata filter only.
        self.doc_complete_old = SourceDocument.objects.create(
            original_filename="complete_old.pdf",
            file_hash="hash2",
            title="Complete Old",
            status="COMPLETED",
            publisher="Nature",
            doi="10.1038/s41586-026-0000-0",
        )
        SourceDocument.objects.filter(id=self.doc_complete_old.id).update(created_at=old)

        # Missing metadata but created after the cutoff: excluded by the date filter only.
        self.doc_recent_incomplete = SourceDocument.objects.create(
            original_filename="recent_doc.pdf",
            file_hash="hash3",
            title="Recent Doc",
            status="COMPLETED",
            publisher="Unknown",
            doi="",
        )

    @patch("extractor.management.commands.backfill_metadata.enqueue")
    def test_backfill_metadata_command(self, mock_enqueue):
        out = StringIO()
        call_command("backfill_metadata", stdout=out)
        output = out.getvalue()

        self.doc_needing_backfill.refresh_from_db()
        self.doc_complete_old.refresh_from_db()
        self.doc_recent_incomplete.refresh_from_db()

        self.assertEqual(self.doc_needing_backfill.status, "PENDING")
        self.assertEqual(self.doc_complete_old.status, "COMPLETED")
        self.assertEqual(self.doc_recent_incomplete.status, "COMPLETED")
        mock_enqueue.assert_called_once()
        self.assertIn("Re-queued document", output)
        self.assertIn("Successfully re-queued 1 documents", output)

    @patch("extractor.management.commands.backfill_metadata.enqueue")
    def test_backfill_metadata_no_documents(self, mock_enqueue):
        SourceDocument.objects.all().delete()
        out = StringIO()
        call_command("backfill_metadata", stdout=out)
        output = out.getvalue()
        self.assertIn("No documents require backfilling!", output)
        mock_enqueue.assert_not_called()
