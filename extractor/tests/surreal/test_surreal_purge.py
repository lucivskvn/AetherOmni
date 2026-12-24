"""Direct tests for extractor.surreal.surreal_purge.purge_all."""

from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from extractor.surreal import surreal_purge


class PurgeAllOfflineTests(TestCase):
    """Offline path deletes ORM rows and clears the offline store."""

    @patch("extractor.surreal.surreal_purge.is_offline", return_value=True)
    @patch("extractor.surreal.surreal_purge.surreal_offline_store.clear_all")
    def test_offline_clears_orm_and_store(self, mock_clear, _mock_offline):
        from extractor.models import SourceDocument

        for filename, file_hash in (("purge_me.pdf", "purgehash001"), ("purge_me_too.pdf", "purgehash002")):
            SourceDocument.objects.create(
                original_filename=filename,
                file_hash=file_hash,
                title="Purge Me",
                status="COMPLETED",
            )
        surreal_purge.purge_all()
        self.assertEqual(SourceDocument.objects.count(), 0)
        mock_clear.assert_called_once_with()


class PurgeAllOnlineTests(SimpleTestCase):
    @patch("extractor.surreal.surreal_purge.is_offline", return_value=False)
    @patch("extractor.surreal_db.run")
    @patch("extractor.surreal.surreal_audit.flush_document_cost", return_value=True)
    @patch("extractor.surreal_db.list_documents", return_value=[{"id": "documents:1"}])
    def test_online_deletes_all_derived_tables(self, mock_list, mock_flush, mock_run, _mock_offline):
        surreal_purge.purge_all()
        mock_list.assert_called_once_with()
        mock_flush.assert_called_once_with({"id": "documents:1"})
        # The corpus transaction plus one run per erased content prefix
        # (ocr:/refine:/rag_search_cache:) — round-9 R9-2 GDPR erasure,
        # extended in round 13: cached generated answers are document-derived
        # content too (S-F7).
        self.assertEqual(mock_run.call_count, 4)
        sql = mock_run.call_args_list[0][0][0]
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("COMMIT TRANSACTION", sql)
        prefix_sql = " ".join(str(call[0][0]) for call in mock_run.call_args_list[1:])
        self.assertIn("string::starts_with", prefix_sql)
        prefixes = [call[0][1]["prefix"] for call in mock_run.call_args_list[1:]]
        self.assertEqual(sorted(prefixes), ["ocr:", "rag_search_cache:", "refine:"])
        for table in (
            "documents",
            "chunks",
            "rag_cache",
            "user_memories",
            "anchor",
            "source_version",
            "crystal",
            "exam_item",
            "attempt",
            "entities",
            "context_cache",
        ):
            self.assertIn(f"DELETE FROM {table}", sql)  # noqa: S608 -- test assertion literal
        # Financial/audit tables must be retained.
        for retained in ("monthly_spend_ledger", "audit_logs", "system_settings", "kv_cache"):
            self.assertNotIn(f"DELETE FROM {retained}", sql)  # noqa: S608 -- test assertion literal

    @patch("extractor.surreal.surreal_purge.is_offline", return_value=False)
    @patch("extractor.surreal_db.run")
    @patch("extractor.surreal.surreal_audit.flush_document_cost", return_value=False)
    @patch("extractor.surreal_db.list_documents", return_value=[{"id": "documents:1"}])
    def test_flush_failure_aborts_purge(self, mock_list, mock_flush, mock_run, _mock_offline):
        with self.assertRaises(RuntimeError):
            surreal_purge.purge_all()
        mock_list.assert_called_once_with()
        mock_flush.assert_called_once()
        mock_run.assert_not_called()

    @patch("extractor.surreal.surreal_purge.is_offline", return_value=False)
    @patch("extractor.surreal_db.run")
    @patch("extractor.surreal.surreal_audit.flush_document_cost")
    @patch("extractor.surreal_db.list_documents", return_value=[])
    def test_empty_corpus_skips_flush_and_deletes(self, mock_list, mock_flush, mock_run, _mock_offline):
        surreal_purge.purge_all()
        mock_list.assert_called_once_with()
        mock_flush.assert_not_called()
        # Corpus transaction plus the content-prefix erasure runs.
        self.assertEqual(mock_run.call_count, 4)
