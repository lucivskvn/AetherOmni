import os
import tempfile
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from extractor.models import SourceDocument


@override_settings(DEBUG=True, SURREALDB_OFFLINE=True)
class IngestSourcesCommandTestCase(TestCase):
    """Covers every ingest_sources branch: missing dir, empty dir, fresh
    async/sync ingestion, duplicate clone, and force-mode dedup cleanup."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.sources_dir = self.temp_dir.name

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_sources_dir_not_exists(self):
        with self.assertRaises(CommandError):
            call_command("ingest_sources", sources_dir="/non-existent-dir-path")

    def test_no_files_found(self):
        empty_dir = tempfile.TemporaryDirectory()
        self.addCleanup(empty_dir.cleanup)
        call_command("ingest_sources", sources_dir=empty_dir.name)

    @patch("django.db.transaction.on_commit", lambda f: f())
    @patch("extractor.management.commands.ingest_sources.calculate_file_sha256")
    @patch("extractor.management.commands.ingest_sources.enforce_monthly_budget")
    @patch("extractor.management.commands.ingest_sources.cloud_tasks.enqueue")
    def test_ingest_fresh_file_async(self, mock_enqueue, mock_check_budget, mock_hash):
        mock_hash.return_value = "dummyhash123"
        file_path = os.path.join(self.sources_dir, "booklet.pdf")
        with open(file_path, "wb") as f:
            f.write(b"Dummy PDF Content")

        call_command("ingest_sources", sources_dir=self.sources_dir, sync=False)

        doc = SourceDocument.objects.get(file_hash="dummyhash123")
        self.assertEqual(doc.status, "PENDING")
        self.assertEqual(doc.original_filename, "booklet.pdf")
        mock_enqueue.assert_called_once_with("process_document", {"document_id": doc.id})

    @patch("extractor.management.commands.ingest_sources.calculate_file_sha256")
    @patch("extractor.management.commands.ingest_sources.enforce_monthly_budget")
    @patch("extractor.management.commands.ingest_sources.process_document_task")
    def test_ingest_fresh_file_sync(self, mock_process_task, mock_check_budget, mock_hash):
        mock_hash.return_value = "dummyhash456"
        file_path = os.path.join(self.sources_dir, "booklet.txt")
        with open(file_path, "wb") as f:
            f.write(b"Dummy Text Content")

        call_command("ingest_sources", sources_dir=self.sources_dir, sync=True)

        doc = SourceDocument.objects.get(file_hash="dummyhash456")
        self.assertEqual(doc.status, "PENDING")
        self.assertEqual(doc.original_filename, "booklet.txt")
        mock_process_task.assert_called_once_with({"document_id": doc.id})

    @patch("extractor.management.commands.ingest_sources.calculate_file_sha256")
    @patch("extractor.surreal_db.clone_chunks")
    def test_ingest_duplicate_file(self, mock_clone_chunks, mock_hash):
        mock_hash.return_value = "duplicatehash"

        existing_doc = SourceDocument.objects.create(
            original_filename="first.pdf",
            file_hash="duplicatehash",
            status="COMPLETED",
            language="Arabic",
            author="Scholar A",
            title="Book Title",
            document_type="PDF",
            page_count=10,
            cost_usd=Decimal("0.02"),
        )

        file_path = os.path.join(self.sources_dir, "second.pdf")
        with open(file_path, "wb") as f:
            f.write(b"Same Content")

        call_command("ingest_sources", sources_dir=self.sources_dir, sync=False)

        new_doc = SourceDocument.objects.get(original_filename="second.pdf")
        self.assertEqual(new_doc.status, "COMPLETED")
        self.assertEqual(new_doc.cost_usd, Decimal("0.00"))
        self.assertEqual(new_doc.title, "Book Title (Duplicate Source)")
        mock_clone_chunks.assert_called_once_with(str(existing_doc.uuid), str(new_doc.uuid))

    @patch("extractor.management.commands.ingest_sources.calculate_file_sha256")
    @patch("extractor.management.commands.ingest_sources.enforce_monthly_budget")
    @patch("extractor.management.commands.ingest_sources.cloud_tasks.enqueue")
    def test_ingest_force_mode_cleans_up_duplicates(self, mock_enqueue, mock_check_budget, mock_hash):
        mock_hash.return_value = "forcehash123"

        for i in range(3):
            SourceDocument.objects.create(
                original_filename=f"old_{i}.pdf",
                file_hash="forcehash123",
                status="COMPLETED",
            )

        self.assertEqual(SourceDocument.objects.filter(file_hash="forcehash123").count(), 3)

        file_path = os.path.join(self.sources_dir, "new_doc.pdf")
        with open(file_path, "wb") as f:
            f.write(b"Force Content")

        call_command("ingest_sources", sources_dir=self.sources_dir, sync=False, force=True)

        docs = SourceDocument.objects.filter(file_hash="forcehash123")
        self.assertEqual(docs.count(), 1)
        self.assertEqual(docs.first().original_filename, "new_doc.pdf")
