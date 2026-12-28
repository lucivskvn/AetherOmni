"""Direct tests for extractor.tasks.tasks_maintenance cleanup and stale-task reaper."""

from datetime import UTC
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from extractor.models import SourceDocument


class CleanupExpiredDocumentsTestCase(TestCase):
    """Verifies reference-counted document garbage disposal and query optimization."""

    @patch("extractor.tasks.tasks_maintenance._resolve_local_doc_obj", return_value=None)
    @patch("extractor.tasks.tasks_maintenance.default_storage.exists", return_value=True)
    @patch("extractor.tasks.tasks_maintenance.default_storage.delete", side_effect=OSError("storage unavailable"))
    @patch("extractor.surreal_db.delete_document")
    @patch("extractor.surreal_db.delete_chunks")
    def test_cleanup_retains_record_when_storage_delete_fails(self, _del_chunks, _del_doc, _delete, _exists, _resolve):
        from extractor.tasks.tasks_maintenance import _cleanup_single_expired_doc

        retained = _cleanup_single_expired_doc(
            {"doc_uuid": "retained-doc", "file_hash": "unique-hash", "file": "documents/retained.pdf"},
            {"documents/retained.pdf": 1},
        )

        self.assertFalse(retained)
        _del_chunks.assert_not_called()
        _del_doc.assert_not_called()

    @patch("extractor.tasks.tasks_maintenance._resolve_local_doc_obj", return_value=None)
    @patch("extractor.tasks.tasks_maintenance.default_storage.exists", return_value=True)
    @patch("extractor.tasks.tasks_maintenance.default_storage.delete")
    @patch("extractor.surreal_db.delete_document")
    @patch("extractor.surreal_db.delete_chunks", side_effect=RuntimeError("surreal unavailable"))
    def test_cleanup_retains_record_when_chunk_delete_fails(self, _del_chunks, _del_doc, _delete, _exists, _resolve):
        from extractor.tasks.tasks_maintenance import _cleanup_single_expired_doc

        retained = _cleanup_single_expired_doc(
            {"doc_uuid": "chunk-fail-doc", "file_hash": "chunk-hash", "file": "documents/chunk-fail.pdf"},
            {"documents/chunk-fail.pdf": 1},
        )

        # Chunk purge is part of the compliance delete: its failure must retain
        # the record so the next sweep retries instead of orphaning chunks.
        self.assertFalse(retained)
        _del_doc.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue", return_value=None)
    @patch("extractor.surreal_db.delete_chunks")
    @patch("extractor.surreal_db.purge_expired_rag_cache")
    @patch("django.core.files.storage.default_storage.delete")
    @patch("django.core.files.storage.default_storage.exists")
    @patch("django.core.files.storage.default_storage.save")
    def test_cleanup_expired_documents(
        self, mock_save, mock_exists, mock_delete, mock_purge_cache, mock_delete_chunks, _enqueue
    ):
        from django.utils import timezone

        from extractor.tasks.tasks_maintenance import cleanup_expired_documents_task

        mock_save.side_effect = lambda name, content, max_length=None: name
        now = timezone.now()
        mock_exists.return_value = False

        # Verify that the optimized implementation runs with very few queries.
        # Assert the database count/exist queries stay constant and not N+1.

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
        # Scenario:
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
        # SimpleUploadedFile has no storage backing that deletes files easily unless mocked.
        with patch("django.db.models.fields.files.FieldFile.delete") as mock_file_delete:
            # Measure/assert query performance too.
            # Run the cleanup
            cleanup_expired_documents_task()

            # Check which files were physically deleted.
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

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("django.utils.timezone.now")
    def test_reap_stale_tasks(self, mock_now, mock_enqueue):
        from datetime import datetime, timedelta

        from extractor.tasks.tasks_maintenance import reap_stale_tasks

        base_time = datetime(2026, 6, 19, 12, 0, 0, tzinfo=UTC)
        mock_now.return_value = base_time

        # 1. Stuck task (> 5 minutes ago) with retry_count=0 -> should auto-re-enqueue to PENDING
        doc_stale_retry = SourceDocument.objects.create(
            original_filename="stuck_booklet.pdf", file_hash="stale-hash", status="EXTRACTING", retry_count=0
        )
        SourceDocument.objects.filter(id=doc_stale_retry.id).update(updated_at=base_time - timedelta(minutes=10))

        # 2. Stuck task with retry_count=3 -> should mark FAILED
        doc_stale_failed = SourceDocument.objects.create(
            original_filename="exhausted_booklet.pdf", file_hash="exhausted-hash", status="PENDING", retry_count=3
        )
        SourceDocument.objects.filter(id=doc_stale_failed.id).update(updated_at=base_time - timedelta(minutes=10))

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

    @override_settings(SURREALDB_OFFLINE=True)
    def test_embed_backfill_offline_clears_pending(self):
        """B1: the sweep re-embeds pending anchors and clears their markers."""
        from extractor.surreal import surreal_offline_store
        from extractor.tasks.tasks_maintenance import backfill_pending_anchor_embeddings

        surreal_offline_store.offline_korda_anchors.clear()
        surreal_offline_store.offline_korda_anchors["anc-1"] = {
            "anchor_id": "anc-1",
            "quote": "fact one",
            "status": "active",
            "embedding_pending": True,
        }
        surreal_offline_store.offline_korda_anchors["anc-2"] = {
            "anchor_id": "anc-2",
            "quote": "fact two",
            "status": "active",
            "embedding_pending": False,
        }

        class FakeStages:
            @staticmethod
            def generate_query_embedding(text):
                return [0.1] * 768

        with patch(
            "extractor.llm.llm_stages.generate_query_embedding", side_effect=FakeStages.generate_query_embedding
        ):
            count = backfill_pending_anchor_embeddings()

        self.assertEqual(count, 1)
        self.assertFalse(surreal_offline_store.offline_korda_anchors["anc-1"]["embedding_pending"])
        self.assertIn("embedding", surreal_offline_store.offline_korda_anchors["anc-1"])
        # Non-pending rows untouched.
        self.assertNotIn("embedding", surreal_offline_store.offline_korda_anchors["anc-2"])
        surreal_offline_store.offline_korda_anchors.clear()

    @override_settings(SURREALDB_OFFLINE=True)
    def test_embed_backfill_clears_permanently_unembeddable_rows(self):
        """Whitespace-only quotes can never embed (the helper strips to empty
        by design). The batch selection is deterministic, so skipping them
        without clearing would reselect the same dead rows every pass and
        starve valid anchors behind them."""
        from extractor.surreal import surreal_offline_store
        from extractor.tasks.tasks_maintenance import backfill_pending_anchor_embeddings

        surreal_offline_store.offline_korda_anchors.clear()
        surreal_offline_store.offline_korda_anchors["anc-dead"] = {
            "anchor_id": "anc-dead",
            "quote": "   ",
            "status": "active",
            "embedding_pending": True,
        }
        surreal_offline_store.offline_korda_anchors["anc-valid"] = {
            "anchor_id": "anc-valid",
            "quote": "real fact",
            "status": "active",
            "embedding_pending": True,
        }

        with patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768):
            count = backfill_pending_anchor_embeddings()

        # The dead row is resolved without an embedding write; the valid row embeds.
        self.assertFalse(surreal_offline_store.offline_korda_anchors["anc-dead"]["embedding_pending"])
        self.assertNotIn("embedding", surreal_offline_store.offline_korda_anchors["anc-dead"])
        self.assertEqual(count, 1)
        self.assertIn("embedding", surreal_offline_store.offline_korda_anchors["anc-valid"])
        surreal_offline_store.offline_korda_anchors.clear()

    def test_embed_backfill_clears_malformed_unicode_poison_rows(self):
        """Round-10: lone surrogates reach anchor quotes through JSON
        \\uD800-style escapes and fail UTF-8 serialization identically on
        every provider attempt — without clearing, the deterministic batch
        selection reselects the poison row at the head of every pass and
        starves every valid row behind it forever."""
        from extractor.surreal import surreal_offline_store
        from extractor.tasks.tasks_maintenance import backfill_pending_anchor_embeddings

        surreal_offline_store.offline_korda_anchors.clear()
        surreal_offline_store.offline_korda_anchors["anc-poison"] = {
            "anchor_id": "anc-poison",
            "quote": "valid prefix \ud800 poisoned",
            "status": "active",
            "embedding_pending": True,
        }
        surreal_offline_store.offline_korda_anchors["anc-behind"] = {
            "anchor_id": "anc-behind",
            "quote": "queued fact",
            "status": "active",
            "embedding_pending": True,
        }

        with patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768) as mock_embed:
            count = backfill_pending_anchor_embeddings()

        # The poison row must be resolved WITHOUT spending an embedding call
        # on it; the row queued behind it must embed in the same pass.
        self.assertFalse(surreal_offline_store.offline_korda_anchors["anc-poison"]["embedding_pending"])
        self.assertNotIn("embedding", surreal_offline_store.offline_korda_anchors["anc-poison"])
        self.assertIn("embedding", surreal_offline_store.offline_korda_anchors["anc-behind"])
        self.assertEqual(count, 1)
        embedded_inputs = [c.args[0] for c in mock_embed.call_args_list]
        self.assertNotIn("valid prefix \ud800 poisoned", embedded_inputs)
        surreal_offline_store.offline_korda_anchors.clear()

    @override_settings(SURREALDB_OFFLINE=False)
    def test_embed_backfill_live_scan_filters_pending(self):
        """B1: the live sweep scans only pending active rows, budget-fenced per batch."""
        from extractor.tasks import tasks_maintenance

        with (
            patch.object(tasks_maintenance.surreal_db, "run") as mock_run,
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
        ):
            mock_run.return_value = [{"anchor_id": "a1", "quote": "q1"}]
            count = tasks_maintenance.backfill_pending_anchor_embeddings()

        # The legacy-adoption write runs first: pre-marker-era rows (field
        # absent, i.e. NONE — schemafull defaults never retro-materialize)
        # are invisible to `embedding_pending = true` without it.
        adopt_sql = mock_run.call_args_list[0].args[0]
        self.assertIn("embedding_pending = NONE", adopt_sql)
        self.assertIn("embedding = NONE", adopt_sql)
        # The cross-model adoption runs second: vectors written by any other
        # model generation are incomparable to current-model queries, so they
        # are cleared to NONE and marked pending for re-embedding.
        xmodel_sql = mock_run.call_args_list[1].args[0]
        self.assertIn("embedding_model != $current_model", xmodel_sql)
        self.assertIn("embedding = NONE, embedding_pending = true", xmodel_sql)
        scan_sql = mock_run.call_args_list[2].args[0]
        self.assertIn("embedding_pending = true", scan_sql)
        self.assertIn("status = 'active'", scan_sql)
        self.assertEqual(count, 1)
        # The update CASes on the pending marker so a concurrent re-ingest is never overwritten.
        update_sql = mock_run.call_args_list[3].args[0]
        self.assertIn("embedding_pending = true", update_sql)
        # The sweep write stamps the producing model so strict retrieval can
        # serve it and future rotations can detect staleness.
        self.assertIn("embedding_model = $emb_model", update_sql)

    @override_settings(SURREALDB_OFFLINE=False)
    def test_chunk_backfill_adopts_cross_model_rows_before_scan(self):
        """Rotation-convergence pin: chunks carry no pending marker — their
        sentinel is the absent vector itself — so the cross-model adoption must
        clear mismatched-stamp vectors to NONE, making them visible to the
        existing null-embedding sweep. Without it, legacy-model chunk vectors
        stay populated yet unservable forever."""
        from extractor.tasks import tasks_maintenance

        with (
            patch.object(tasks_maintenance.surreal_db, "run") as mock_run,
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
        ):
            mock_run.return_value = []
            tasks_maintenance.backfill_null_chunk_embeddings()
        adopt_sql = mock_run.call_args_list[0].args[0]
        self.assertIn("UPDATE chunks SET embedding = NONE", adopt_sql)
        self.assertIn("embedding != NONE", adopt_sql)
        self.assertIn("embedding_model != $current_model", adopt_sql)
        adopt_params = mock_run.call_args_list[0].args[1]
        self.assertIn("current_model", adopt_params)
        # The scan runs after adoption so freshly-cleared rows are eligible
        # this same pass rather than one sweep later.
        scan_sql = mock_run.call_args_list[1].args[0]
        self.assertIn("embedding = NONE", scan_sql)
        # Round-13 RAG-1 starvation pin: whitespace-only chunks can never embed
        # (the viability predicate rejects them), so without the scan-level
        # exclusion those rows are reselected every sweep forever — and because
        # the scan is oldest-first with a small LIMIT, enough of them deadlock
        # the lane ahead of every real pending chunk.
        self.assertIn("string::trim(content)", scan_sql)

    @override_settings(SURREALDB_OFFLINE=False)
    def test_memory_backfill_adopts_cross_model_rows_before_scan(self):
        """Rotation-convergence pin: memories are the one vector lane whose
        retrieval filter hides stale-stamp rows without any healing path —
        the adoption UPDATE must clear mismatched vectors to NONE and mark
        them pending, and it must run before the pending scan so freshly
        adopted rows are eligible this same pass."""
        from extractor.tasks import tasks_maintenance

        with (
            patch.object(tasks_maintenance.surreal_db, "run") as mock_run,
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
        ):
            mock_run.return_value = []
            tasks_maintenance.backfill_pending_memory_embeddings()
        adopt_sql = mock_run.call_args_list[0].args[0]
        self.assertIn("UPDATE user_memories SET embedding = NONE, embedding_pending = true", adopt_sql)
        self.assertIn("embedding != NONE", adopt_sql)
        self.assertIn("embedding_model != $current_model", adopt_sql)
        adopt_params = mock_run.call_args_list[0].args[1]
        self.assertIn("current_model", adopt_params)
        scan_sql = mock_run.call_args_list[1].args[0]
        self.assertIn("embedding_pending = true", scan_sql)
        self.assertIn("embedding = NONE", scan_sql)
        # Rows search can never surface must not burn re-embed spend: the scan
        # carries the same expiry predicate as the retrieval filter.
        self.assertIn("expires_at != NONE AND expires_at > time::now()", scan_sql)

    @override_settings(SURREALDB_OFFLINE=False, GEMINI_EMBEDDING_MODEL="")
    def test_memory_backfill_skips_adoption_on_empty_selector(self):
        """Empty-selector guard parity with the anchor/chunk lanes: adoption
        under a blank model name would clear the memory vector fleet into a
        re-embed dependency the provider can never satisfy."""
        from extractor.tasks import tasks_maintenance

        with (
            patch.object(tasks_maintenance.surreal_db, "run") as mock_run,
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
        ):
            mock_run.return_value = []
            tasks_maintenance.backfill_pending_memory_embeddings()
        first_sql = mock_run.call_args_list[0].args[0]
        self.assertNotIn("UPDATE user_memories SET embedding = NONE, embedding_pending = true", first_sql)
        self.assertIn("SELECT", first_sql)

    def _run_memory_backfill_capture_writes(self, rows):
        """Run the memory backfill lane against the given scan rows, capturing
        write-transaction SQL in order. Returns (embedded, write_sql, mock_embed).
        Shared harness so the lane's pins assert behavior rather than repeating
        the six-patcher matrix."""
        from extractor.tasks import tasks_maintenance

        write_sql_statements = []

        def fake_execute_write(sql, params=None):
            write_sql_statements.append(sql)
            # A single-statement UPDATE hit returns the written rows; the lane
            # counts only non-empty write results (CAS-rejected writes return
            # an empty list), so the success harness must mirror that shape.
            return [{"id": "user_memories:written"}]

        with (
            patch.object(tasks_maintenance.surreal_db, "run", return_value=[rows] if rows else []),
            patch.object(
                tasks_maintenance.surreal_db, "first_result", side_effect=lambda res: rows if res and rows else []
            ),
            patch.object(tasks_maintenance.surreal_db, "execute_write_transaction", side_effect=fake_execute_write),
            patch.object(tasks_maintenance.surreal_db, "check_surreal_error", return_value=None),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768) as mock_embed,
        ):
            embedded = tasks_maintenance.backfill_pending_memory_embeddings()
        return embedded, write_sql_statements, mock_embed

    @override_settings(SURREALDB_OFFLINE=False)
    def test_memory_backfill_breaks_on_wall_clock_budget(self):
        """R11-T3: the lane must stop dispatching paid embeds once the pass
        exceeds its wall-clock budget — an overrun invites overlapped
        redelivery that double-spends on the same pending rows."""
        rows = [
            {"id": "user_memories:m1", "memory_text": "first"},
            {"id": "user_memories:m2", "memory_text": "second"},
        ]
        clock = iter([1000.0, 1000.0 + 2000.0])  # lane start, then past the 1400s budget
        with patch("extractor.tasks.tasks_maintenance.time.monotonic", side_effect=lambda: next(clock, 4000.0)):
            embedded, _writes, mock_embed = self._run_memory_backfill_capture_writes(rows)
        self.assertEqual(embedded, 0)
        mock_embed.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=False)
    def test_memory_backfill_embeds_pending_rows_with_marker_cas(self):
        """The re-embed write must CAS on the pending marker and absent vector:
        a concurrent fresh memory write already carries a current-model vector
        and must never be overwritten by the sweep's stale-computed embedding."""
        embedded, write_sql_statements, _ = self._run_memory_backfill_capture_writes(
            [{"id": "user_memories:abc", "memory_text": "prefers terse answers"}]
        )
        self.assertEqual(embedded, 1)
        self.assertTrue(any("embedding_pending = false" in sql for sql in write_sql_statements))
        self.assertTrue(
            any(
                "WHERE id = $rid AND embedding_pending = true AND embedding = NONE" in sql
                for sql in write_sql_statements
            )
        )

    @override_settings(SURREALDB_OFFLINE=False)
    def test_memory_backfill_does_not_count_cas_rejected_writes(self):
        """A concurrent memory wipe or fresh UPSERT makes the CAS match no row:
        the update returns an empty list (verified empirically over the live
        engine) and the pass count must not credit the sunk embed spend."""
        from extractor.tasks import tasks_maintenance

        rows = [{"id": "user_memories:raced", "memory_text": "raced away"}]

        with (
            patch.object(tasks_maintenance.surreal_db, "run", return_value=[rows]),
            patch.object(tasks_maintenance.surreal_db, "first_result", side_effect=lambda res: rows if res else []),
            patch.object(tasks_maintenance.surreal_db, "execute_write_transaction", return_value=[]),
            patch.object(tasks_maintenance.surreal_db, "check_surreal_error", return_value=None),
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
        ):
            embedded = tasks_maintenance.backfill_pending_memory_embeddings()
        self.assertEqual(embedded, 0)

    @override_settings(SURREALDB_OFFLINE=False)
    def test_memory_backfill_clears_dead_rows_out_of_selection(self):
        """Empty-memory_text rows are unembeddable by construction; under
        deterministic created_at ordering they would sit at the head of every
        batch forever and starve valid rows — same starvation defense as the
        anchor lane."""
        embedded, write_sql_statements, mock_embed = self._run_memory_backfill_capture_writes(
            [{"id": "user_memories:dead", "memory_text": "   "}]
        )
        self.assertEqual(embedded, 0)
        mock_embed.assert_not_called()
        self.assertTrue(any("embedding_pending = false" in sql for sql in write_sql_statements))

    @override_settings(SURREALDB_OFFLINE=False, GEMINI_EMBEDDING_MODEL="")
    def test_chunk_backfill_skips_adoption_on_empty_selector(self):
        """Empty-selector regression pin: an empty GEMINI_EMBEDDING_MODEL is the
        realistic wiring misconfiguration (env var left blank). Under it, the
        adoption predicate `embedding_model != ''` matches every stamped row and
        NONE-stamped legacy rows alike — a fleet-wide vector clear the provider
        can never re-embed (empty model name), defeating config-rollback
        recovery. The sweep must skip adoption entirely and scan only."""
        from extractor.tasks import tasks_maintenance

        with (
            patch.object(tasks_maintenance.surreal_db, "run") as mock_run,
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
        ):
            mock_run.return_value = []
            tasks_maintenance.backfill_null_chunk_embeddings()
        all_sql = [call.args[0] for call in mock_run.call_args_list]
        self.assertFalse(
            any("embedding_model != $current_model" in sql for sql in all_sql),
            "adoption UPDATE must not run under an empty selector",
        )
        # The scan itself is selector-independent and still runs.
        self.assertTrue(any("SELECT id, doc_uuid, content FROM chunks" in sql for sql in all_sql))

    @override_settings(SURREALDB_OFFLINE=False, GEMINI_EMBEDDING_MODEL="  ")
    def test_anchor_backfill_skips_adoption_on_blank_selector(self):
        """Blank-selector regression pin: whitespace-only selectors are equally
        ungeneratable at the provider, so adoption must skip; the legacy-marker
        adoption (which never clears vectors) and the scan must still run."""
        from extractor.tasks import tasks_maintenance

        with (
            patch.object(tasks_maintenance.surreal_db, "run") as mock_run,
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", return_value=None),
            patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768),
        ):
            mock_run.return_value = []
            tasks_maintenance.backfill_pending_anchor_embeddings()
        all_sql = [call.args[0] for call in mock_run.call_args_list]
        self.assertFalse(
            any("embedding_model != $current_model" in sql for sql in all_sql),
            "cross-model adoption must not run under a blank selector",
        )
        # Legacy-marker adoption is vector-preserving (marks NONE-embedding rows
        # only) and remains live under any selector.
        self.assertTrue(any("embedding_pending = NONE" in sql for sql in all_sql))

    @override_settings(SURREALDB_OFFLINE=False)
    def test_embed_backfill_budget_break_keeps_pending(self):
        """B1: budget exhaustion breaks the pass early — rows keep their markers for the next sweep."""
        from extractor.llm.llm_gateway import BudgetExceededException
        from extractor.tasks import tasks_maintenance

        with (
            patch.object(tasks_maintenance.surreal_db, "run") as mock_run,
            patch("extractor.llm.llm_gateway.enforce_monthly_budget", side_effect=BudgetExceededException("cap")),
            patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768) as mock_embed,
        ):
            mock_run.return_value = [{"anchor_id": "a1", "quote": "q1"}, {"anchor_id": "a2", "quote": "q2"}]
            count = tasks_maintenance.backfill_pending_anchor_embeddings()

        self.assertEqual(count, 0)
        mock_embed.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("django.utils.timezone.now")
    def test_reap_enqueue_failure_preserves_retry_increment(self, mock_now, mock_enqueue):
        """G2: a failed dispatch is a consumed attempt. Rolling retry_count back
        would loop forever on persistent enqueue failure — the document would
        churn indefinitely and never reach the FAILED threshold."""
        from datetime import datetime, timedelta

        from extractor.tasks.tasks_maintenance import reap_stale_tasks

        base_time = datetime(2026, 6, 19, 12, 0, 0, tzinfo=UTC)
        mock_now.return_value = base_time
        mock_enqueue.side_effect = RuntimeError("queue deleted")

        doc = SourceDocument.objects.create(
            original_filename="churn.pdf", file_hash="churn-hash", status="EXTRACTING", retry_count=2
        )
        SourceDocument.objects.filter(id=doc.id).update(updated_at=base_time - timedelta(minutes=10))

        reap_stale_tasks()

        doc.refresh_from_db()
        # retry_count consumed the failed attempt: the next sweep sees 3 and
        # marks FAILED instead of churning forever.
        self.assertEqual(doc.retry_count, 3)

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
        SourceDocument.objects.filter(id=doc.id).update(updated_at=base_time - timedelta(minutes=10))

        # A stale COMPLETED doc without the marker owes no work and must not be reaped.
        clean = SourceDocument.objects.create(
            original_filename="clean.pdf", file_hash="clean-hash", status="COMPLETED", retry_count=0
        )
        SourceDocument.objects.filter(id=clean.id).update(updated_at=base_time - timedelta(minutes=10))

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
    @patch("extractor.surreal_db.update_document_cas")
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
            "cloud_task_name": "tasks/legacy-identity",
        }
        reaped = _reap_single_stale_doc(doc)
        self.assertTrue(reaped)
        payload = mock_update.call_args[0][1]
        self.assertEqual(payload["retry_count"], 1)
        # Atomic rotation contract (P2-3): the identity rides the requeue CAS
        # and the write is fenced on the observed prior identity, so a racing
        # producer's rotation voids this requeue instead of double-dispatching.
        self.assertTrue(payload["cloud_task_name"])
        self.assertNotEqual(payload["cloud_task_name"], "tasks/legacy-identity")
        self.assertEqual(mock_update.call_args.kwargs["allowed_cloud_task_names"], ["tasks/legacy-identity"])
        mock_enqueue.assert_called_once()
        # The dispatched delivery must carry the same identity the CAS wrote —
        # a mismatch reopens the claim window the rotation exists to close.
        self.assertEqual(mock_enqueue.call_args.kwargs["preassigned_task_name"], payload["cloud_task_name"])

    @patch("extractor.tasks.tasks_maintenance.log_audit_event")
    @patch("extractor.documents.document_teardown.purge_document_blob", return_value=True)
    @patch("extractor.surreal_db.delete_chunks")
    @patch("extractor.surreal_db.delete_document")
    def test_cleanup_single_expired_doc_passes_actor_id(
        self, mock_del_doc, mock_del_chunks, mock_del_file, mock_log_audit
    ):
        from extractor.tasks.tasks_maintenance import _cleanup_single_expired_doc

        doc = {
            "doc_uuid": "doc-expired-456",
            "file_hash": "hash-exp-456",
            "file": "uploads/expired.pdf",
            "original_filename": "expired.pdf",
            "uploaded_by_id": "supabase-user-uuid-999",
        }
        path_counts = {"uploads/expired.pdf": 1}

        cleaned = _cleanup_single_expired_doc(doc, path_counts)
        self.assertTrue(cleaned)
        mock_log_audit.assert_called_once()
        audit_event = mock_log_audit.call_args[0][0]
        self.assertEqual(audit_event.actor_id, "supabase-user-uuid-999")
        self.assertEqual(audit_event.action, "DELETE")

    @patch("extractor.utils.broadcast_status_change")
    @patch("extractor.tasks.cloud_tasks.cancel_document_task")
    @patch("extractor.tasks.tasks_maintenance.log_audit_event")
    @patch("extractor.documents.document_teardown.purge_document_blob", return_value=True)
    @patch("extractor.surreal_db.delete_chunks")
    @patch("extractor.surreal_db.delete_document")
    @patch("extractor.surreal_db.get_document", return_value={"cloud_task_name": "task-abc"})
    def test_cleanup_single_expired_doc_cancels_inflight_task(
        self,
        _mock_get_doc,
        mock_del_doc,
        mock_del_chunks,
        mock_del_file,
        mock_log_audit,
        mock_cancel_task,
        mock_bcast_utils,
    ):
        from extractor.tasks.tasks_maintenance import _cleanup_single_expired_doc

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

        cleaned = _cleanup_single_expired_doc(doc, path_counts)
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
            # One fetch for in-flight statuses, one for terminal docs
            # (COMPLETED or FAILED) carrying the reembed marker.
            self.assertEqual(mock_run.call_count, 2)
            self.assertEqual(mock_first_res.call_count, 2)

    @patch("extractor.surreal_db.run")
    @patch("extractor.surreal_db.first_result", return_value=None)
    def test_stale_scan_terminal_leg_includes_failed_reembed_rows(self, mock_first_res, mock_run):
        """The FAILED+reembed zombie heal: the terminal scan leg must cover
        FAILED rows carrying the marker, not just COMPLETED — the reaper's
        terminal marking pins the marker into FAILED, so a COMPLETED-only scan
        never recovers the re-embed debt."""
        from extractor.tasks.tasks_maintenance import reap_stale_tasks

        with self.settings(SURREALDB_OFFLINE=False):
            reap_stale_tasks()
        terminal_sql = mock_run.call_args_list[1].args[0]
        self.assertIn("'FAILED'", terminal_sql)
        self.assertIn("'COMPLETED'", terminal_sql)
        self.assertIn("pending_operation = 'reembed'", terminal_sql)


class ReaperFailedReembedRecoveryTests(TestCase):
    """FAILED+reembed zombie recovery: the reaper must re-drive the re-embed
    lane for FAILED rows carrying the marker — uncapped by the extraction
    retry ceiling, without consuming the extraction retry counter."""

    def _make_stale_doc(self, base_time, *, status, retry_count, pending_operation="reembed", **extra):
        from datetime import timedelta

        doc = SourceDocument.objects.create(
            original_filename=extra.pop("original_filename", "zombie.pdf"),
            file_hash=extra.pop("file_hash", "zombie-hash"),
            status=status,
            retry_count=retry_count,
            pending_operation=pending_operation,
            **extra,
        )
        SourceDocument.objects.filter(id=doc.id).update(updated_at=base_time - timedelta(minutes=10))
        return doc

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("django.utils.timezone.now")
    def test_failed_reembed_doc_redrives_reembed_lane_uncapped(self, mock_now, mock_enqueue):
        """Regression pin: before the heal, FAILED+reembed rows were invisible
        to every scan — the re-embed debt (user edits) never embedded. The
        reaper must re-drive the reembed task even though retry_count is at
        the extraction ceiling, and the redrive must not inflate the terminal
        extraction retry record."""
        from datetime import datetime

        from extractor.task_state import REEMBED_DOCUMENT_TASK
        from extractor.tasks.tasks_maintenance import reap_stale_tasks

        base_time = datetime(2026, 6, 19, 12, 0, 0, tzinfo=UTC)
        mock_now.return_value = base_time

        zombie = self._make_stale_doc(base_time, status="FAILED", retry_count=3)
        # Control: a plain FAILED doc without the marker owes no work and must
        # never be scanned or re-driven.
        plain_failed = self._make_stale_doc(
            base_time,
            status="FAILED",
            retry_count=1,
            pending_operation="",
            original_filename="plain.pdf",
            file_hash="plain-hash",
        )

        reaped = reap_stale_tasks()
        zombie.refresh_from_db()
        plain_failed.refresh_from_db()

        self.assertEqual(reaped, 1)
        self.assertEqual(zombie.status, "PENDING")
        # The marker contract: retry/requeue paths preserve the reembed marker
        # and enqueue only the re-embed task — never full re-extraction, which
        # would destroy the user's edited refined_markdown.
        self.assertEqual(zombie.pending_operation, "reembed")
        self.assertEqual(mock_enqueue.call_args.args[0], REEMBED_DOCUMENT_TASK)
        # The redrive does not burn extraction retry semantics: the counter is
        # a terminal extraction record and stays at its consumed ceiling.
        self.assertEqual(zombie.retry_count, 3)
        self.assertEqual(plain_failed.status, "FAILED")
        self.assertEqual(plain_failed.retry_count, 1)

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("django.utils.timezone.now")
    def test_failed_reembed_under_ceiling_redrives_without_counting(self, mock_now, mock_enqueue):
        """A FAILED+reembed row below the ceiling (re-embed failed after chunk
        replacement on an early attempt) takes the same non-counting re-drive:
        extraction retry semantics never apply to re-embed debt."""
        from datetime import datetime

        from extractor.tasks.tasks_maintenance import reap_stale_tasks

        base_time = datetime(2026, 6, 19, 12, 0, 0, tzinfo=UTC)
        mock_now.return_value = base_time

        zombie = self._make_stale_doc(base_time, status="FAILED", retry_count=1)
        reaped = reap_stale_tasks()
        zombie.refresh_from_db()

        self.assertEqual(reaped, 1)
        self.assertEqual(zombie.status, "PENDING")
        self.assertEqual(zombie.retry_count, 1)
        self.assertEqual(zombie.pending_operation, "reembed")

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("django.utils.timezone.now")
    def test_completed_reembed_redrive_still_consumes_retry(self, mock_now, mock_enqueue):
        """Mirror-parity pin: COMPLETED+reembed rows keep today's counted
        re-drive — only the terminal FAILED zombie lane is uncapped."""
        from datetime import datetime

        from extractor.tasks.tasks_maintenance import reap_stale_tasks

        base_time = datetime(2026, 6, 19, 12, 0, 0, tzinfo=UTC)
        mock_now.return_value = base_time

        doc = self._make_stale_doc(base_time, status="COMPLETED", retry_count=1)
        reaped = reap_stale_tasks()
        doc.refresh_from_db()

        self.assertEqual(reaped, 1)
        self.assertEqual(doc.retry_count, 2)

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("extractor.tasks.cloud_tasks.document_task_still_queued", return_value=True)
    def test_failed_reembed_with_live_queued_task_is_not_double_dispatched(self, mock_queued, mock_enqueue):
        """A FAILED+reembed row whose recorded reembed delivery is verifiably
        still queued is genuinely queued work: the claim lane accepts FAILED
        rows, so reaping would double-dispatch the same delivery."""
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        doc = {
            "doc_uuid": "failed-reembed-queued",
            "status": "FAILED",
            "pending_operation": "reembed",
            "retry_count": 3,
            "cancel_requested": False,
            "cloud_task_name": "tasks/live-reembed",
        }
        self.assertFalse(_reap_single_stale_doc(doc))
        mock_enqueue.assert_not_called()

    @patch("extractor.tasks.tasks_maintenance._reembed_budget_capped", return_value=True)
    @patch("extractor.tasks.cloud_tasks.enqueue_document_task")
    @patch("extractor.tasks.cloud_tasks.document_task_still_queued", return_value=False)
    def test_failed_reembed_redrive_defers_while_budget_capped(self, _mock_queued, mock_enqueue, _mock_capped):
        """The FAILED+reembed re-drive is uncapped, so the budget deferral must
        cover it regardless of retry count — otherwise every capped pass churns
        a delivery that halts at the spend fence."""
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        doc = {
            "doc_uuid": "failed-reembed-capped",
            "status": "FAILED",
            "pending_operation": "reembed",
            "retry_count": 3,
            "cancel_requested": False,
            "cloud_task_name": "dead-task",
        }
        with patch("extractor.surreal_db.update_document_cas") as mock_cas:
            result = _reap_single_stale_doc(doc)
        self.assertFalse(result)
        mock_cas.assert_not_called()
        mock_enqueue.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue_document_task")
    @patch("extractor.tasks.cloud_tasks.document_task_still_queued", return_value=False)
    def test_failed_reembed_cancelled_row_is_not_redriven(self, _mock_queued, mock_enqueue):
        """The cancel marker is a durable stop: no lane re-drives it."""
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        doc = {
            "doc_uuid": "failed-reembed-cancelled",
            "status": "FAILED",
            "pending_operation": "reembed",
            "retry_count": 3,
            "cancel_requested": True,
            "cloud_task_name": "dead-task",
        }
        with patch("extractor.surreal_db.update_document_cas") as mock_cas:
            _reap_single_stale_doc(doc)
        redrive_calls = [c for c in mock_cas.call_args_list if c.args[1].get("status") == "PENDING"]
        self.assertEqual(redrive_calls, [])
        mock_enqueue.assert_not_called()


class ReaperRollbackIdentityPinTests(TestCase):
    """L1 regression pins: the reaper's enqueue-failure rollback must be pinned
    to the minted task identity and restore the pre-CAS cloud_task_name — an
    unpinned rollback flaps a concurrent producer's rotated row back to the
    scanned status, orphaning its live dispatch behind a dead state."""

    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("django.utils.timezone.now")
    def test_enqueue_failure_restores_pre_cas_identity_offline(self, mock_now, mock_enqueue):
        """End-to-end offline: the rollback must return the row to its exact
        pre-CAS shape — scanned status AND the pre-CAS cloud_task_name — not
        leave the never-dispatched minted identity dangling on the row."""
        from datetime import datetime, timedelta

        from extractor.tasks.tasks_maintenance import reap_stale_tasks

        base_time = datetime(2026, 6, 19, 12, 0, 0, tzinfo=UTC)
        mock_now.return_value = base_time
        mock_enqueue.side_effect = RuntimeError("queue deleted")

        doc = SourceDocument.objects.create(
            original_filename="rollback.pdf",
            file_hash="rollback-hash",
            status="EXTRACTING",
            retry_count=1,
            cloud_task_name="tasks/pre-cas-identity",
        )
        SourceDocument.objects.filter(id=doc.id).update(updated_at=base_time - timedelta(minutes=10))

        reap_stale_tasks()
        doc.refresh_from_db()

        self.assertEqual(doc.status, "EXTRACTING")
        self.assertEqual(doc.cloud_task_name, "tasks/pre-cas-identity")
        # The retry increment is still consumed — a failed dispatch is an attempt.
        self.assertEqual(doc.retry_count, 2)

    @patch("extractor.tasks.cloud_tasks.enqueue_document_task", side_effect=RuntimeError("queue down"))
    @patch("extractor.tasks.cloud_tasks.mint_document_task_identity", return_value="tasks/minted-T2")
    @patch("extractor.surreal_db.update_document_cas")
    def test_rollback_cas_pins_the_minted_identity(self, mock_cas, _mock_mint, _mock_enqueue):
        """Unit pin on the rollback write itself: it must CAS on
        allowed_cloud_task_names=[the minted identity] so a concurrent
        producer's rotation voids the rollback instead of being clobbered by it."""
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        mock_cas.return_value = {"doc_uuid": "doc-race", "status": "PENDING"}
        doc = {
            "doc_uuid": "doc-race",
            "status": "EXTRACTING",
            "retry_count": 0,
            "cancel_requested": False,
            "cloud_task_name": "tasks/pre-cas-T1",
            "original_filename": "race.pdf",
        }
        result = _reap_single_stale_doc(doc)
        self.assertFalse(result)

        self.assertEqual(mock_cas.call_count, 2)
        rollback_payload = mock_cas.call_args_list[1].args[1]
        rollback_kwargs = mock_cas.call_args_list[1].kwargs
        self.assertEqual(rollback_payload["status"], "EXTRACTING")
        self.assertEqual(rollback_payload["cloud_task_name"], "tasks/pre-cas-T1")
        self.assertEqual(rollback_kwargs["allowed_cloud_task_names"], ["tasks/minted-T2"])
        self.assertEqual(rollback_kwargs["allowed_statuses"], ["PENDING"])


class ChunkEmbedBackfillTestCase(TestCase):
    """P2-5: sentinel NULL-embedding chunks must be repaired by the sweep."""

    def setUp(self):
        from extractor.surreal import surreal_offline_store

        surreal_offline_store.offline_chunks.clear()

    def tearDown(self):
        from extractor.surreal import surreal_offline_store

        surreal_offline_store.offline_chunks.clear()

    def _make_doc(self, status="COMPLETED", pending_operation=""):
        return SourceDocument.objects.create(
            original_filename="chunk-doc.pdf",
            file_hash="chunkhash",
            status=status,
            pending_operation=pending_operation,
        )

    def _seed_chunks(self, doc_uuid, rows):
        from extractor.surreal import surreal_offline_store

        surreal_offline_store.offline_chunks[doc_uuid] = rows

    def test_sentinel_chunks_embed_on_quiescent_document(self):
        from extractor.surreal import surreal_offline_store
        from extractor.tasks.tasks_maintenance import backfill_null_chunk_embeddings

        doc = self._make_doc()
        rows = [
            {"content": "alpha content", "embedding": None},
            {"content": "beta content", "embedding": [0.9] * 768},
        ]
        self._seed_chunks(str(doc.uuid), rows)

        with patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768):
            count = backfill_null_chunk_embeddings()

        self.assertEqual(count, 1)
        mutated = surreal_offline_store.offline_chunks[str(doc.uuid)]
        self.assertEqual(mutated[0]["embedding"], [0.1] * 768)
        # Already-embedded rows untouched.
        self.assertEqual(mutated[1]["embedding"], [0.9] * 768)

    def test_active_pipeline_document_is_skipped(self):
        """A re-embed recreates chunks wholesale — embedding rows that are
        about to be deleted burns paid calls for discarded output."""
        from extractor.surreal import surreal_offline_store
        from extractor.tasks.tasks_maintenance import backfill_null_chunk_embeddings

        doc = self._make_doc(status="COMPLETED", pending_operation="reembed")
        self._seed_chunks(str(doc.uuid), [{"content": "alpha", "embedding": None}])

        with patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768) as embed_mock:
            count = backfill_null_chunk_embeddings()

        self.assertEqual(count, 0)
        embed_mock.assert_not_called()
        self.assertIsNone(surreal_offline_store.offline_chunks[str(doc.uuid)][0]["embedding"])

    def test_processing_document_is_skipped(self):
        from extractor.tasks.tasks_maintenance import backfill_null_chunk_embeddings

        doc = self._make_doc(status="EXTRACTING")
        self._seed_chunks(str(doc.uuid), [{"content": "alpha", "embedding": None}])

        with patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768) as embed_mock:
            count = backfill_null_chunk_embeddings()

        self.assertEqual(count, 0)
        embed_mock.assert_not_called()

    def test_deleted_document_chunks_are_skipped(self):
        from extractor.tasks.tasks_maintenance import backfill_null_chunk_embeddings

        # No SourceDocument row at all — orphaned chunks are never embedded.
        self._seed_chunks("ghost-doc-uuid", [{"content": "alpha", "embedding": None}])

        with patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768) as embed_mock:
            count = backfill_null_chunk_embeddings()

        self.assertEqual(count, 0)
        embed_mock.assert_not_called()

    def test_failed_document_is_quiescent_and_embeds(self):
        """FAILED is terminal: no pipeline will recreate the chunks, so the
        repair is safe and the vector becomes retrievable."""
        from extractor.surreal import surreal_offline_store
        from extractor.tasks.tasks_maintenance import backfill_null_chunk_embeddings

        doc = self._make_doc(status="FAILED")
        self._seed_chunks(str(doc.uuid), [{"content": "alpha", "embedding": None}])

        with patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768):
            count = backfill_null_chunk_embeddings()

        self.assertEqual(count, 1)
        self.assertEqual(surreal_offline_store.offline_chunks[str(doc.uuid)][0]["embedding"], [0.1] * 768)

    def test_embedding_failure_leaves_sentinel_for_next_pass(self):
        from extractor.surreal import surreal_offline_store
        from extractor.tasks.tasks_maintenance import backfill_null_chunk_embeddings

        doc = self._make_doc()
        self._seed_chunks(str(doc.uuid), [{"content": "alpha", "embedding": None}])

        # Transport failure — the helper returns empty by contract.
        with patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[]):
            count = backfill_null_chunk_embeddings()

        self.assertEqual(count, 0)
        self.assertIsNone(surreal_offline_store.offline_chunks[str(doc.uuid)][0]["embedding"])

    def test_batch_limit_bounds_pass_work(self):
        from extractor.tasks.tasks_maintenance import _CHUNK_EMBED_BACKFILL_BATCH, backfill_null_chunk_embeddings

        doc = self._make_doc()
        rows = [{"content": f"chunk {i}", "embedding": None} for i in range(_CHUNK_EMBED_BACKFILL_BATCH + 5)]
        self._seed_chunks(str(doc.uuid), rows)

        with patch("extractor.llm.llm_stages.generate_query_embedding", return_value=[0.1] * 768):
            count = backfill_null_chunk_embeddings()

        self.assertEqual(count, _CHUNK_EMBED_BACKFILL_BATCH)

    def test_persistent_write_conflict_defers_row_instead_of_raising(self):
        """A hot row (concurrent re-embed/mutation) must skip retryably — a
        raised conflict would abort the sweep for every remaining row. The
        error text below is the exact commit-time conflict shape emitted by
        the engine (see is_transient_write_conflict)."""
        from extractor.tasks.tasks_maintenance import _chunk_backfill_embed_row

        stages = MagicMock()
        stages.generate_query_embedding.return_value = [0.1] * 768
        row = {"id": "chunks:abc", "doc_uuid": "doc-1", "content": "alpha"}
        conflict = RuntimeError("SurrealDB query failed: Transaction conflict: Write conflict, retry the transaction")
        with patch("extractor.surreal_db.execute_write_transaction", side_effect=conflict):
            self.assertFalse(_chunk_backfill_embed_row(row, stages))

    def test_non_conflict_write_error_still_raises(self):
        """Genuine write failures (schema drift, auth) must propagate — only
        the transient conflict class is retryable."""
        from extractor.tasks.tasks_maintenance import _chunk_backfill_embed_row

        stages = MagicMock()
        stages.generate_query_embedding.return_value = [0.1] * 768
        row = {"id": "chunks:abc", "doc_uuid": "doc-1", "content": "alpha"}
        with (
            patch("extractor.surreal_db.execute_write_transaction", side_effect=RuntimeError("permission denied")),
            self.assertRaises(RuntimeError),
        ):
            _chunk_backfill_embed_row(row, stages)

    def test_successful_cas_write_returns_true(self):
        from extractor.tasks.tasks_maintenance import _chunk_backfill_embed_row

        stages = MagicMock()
        stages.generate_query_embedding.return_value = [0.1] * 768
        row = {"id": "chunks:abc", "doc_uuid": "doc-1", "content": "alpha"}
        written = [{"result": [{"id": "chunks:abc"}], "status": "OK"}]
        with patch("extractor.surreal_db.execute_write_transaction", return_value=written) as write_mock:
            self.assertTrue(_chunk_backfill_embed_row(row, stages))
        write_mock.assert_called_once()


class ReaperBudgetDeferralPin(TestCase):
    """Budget-capped re-embed redispatch must not consume reaper retries."""

    @patch("extractor.tasks.tasks_maintenance._reembed_budget_capped", return_value=True)
    @patch("extractor.tasks.cloud_tasks.enqueue_document_task")
    @patch("extractor.tasks.cloud_tasks.document_task_still_queued", return_value=False)
    def test_capped_reembed_deferral_skips_redispatch_without_retry_consumption(
        self, _mock_queued, mock_enqueue, _mock_capped
    ):
        """A capped re-embed redispatched inside the budget window halts at the
        spend fence, goes stale again, and burns one of three reaper retries per
        pass — the third reap marks the row FAILED+reembed, a state no scan
        recovers. The reaper must defer the redispatch without mutating the row:
        no CAS, no retry increment, no enqueue."""
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        doc = {
            "doc_uuid": "capped-reembed-1",
            "status": "COMPLETED",
            "pending_operation": "reembed",
            "retry_count": 0,
            "cancel_requested": False,
            "cloud_task_name": "dead-task",
            "updated_at": timezone.now() - timezone.timedelta(hours=2),
        }
        with patch("extractor.surreal_db.update_document_cas") as mock_cas:
            result = _reap_single_stale_doc(doc)
        self.assertFalse(result)
        mock_cas.assert_not_called()
        mock_enqueue.assert_not_called()

    @patch("extractor.tasks.tasks_maintenance._reembed_budget_capped", return_value=False)
    @patch("extractor.tasks.cloud_tasks.enqueue_document_task")
    @patch("extractor.tasks.cloud_tasks.document_task_still_queued", return_value=False)
    def test_uncapped_reembed_reap_redispatches_normally(self, _mock_queued, mock_enqueue, _mock_capped):
        """Complement: once the budget window resets, the deferral lifts and the
        reaper redrives the re-embed — the debt is never silently dropped."""
        from extractor.tasks.tasks_maintenance import _reap_single_stale_doc

        doc = {
            "doc_uuid": "uncapped-reembed-1",
            "status": "COMPLETED",
            "pending_operation": "reembed",
            "retry_count": 0,
            "cancel_requested": False,
            "cloud_task_name": "dead-task",
            "updated_at": timezone.now() - timezone.timedelta(hours=2),
        }
        with patch("extractor.surreal_db.update_document_cas", return_value=dict(doc)):
            result = _reap_single_stale_doc(doc)
        self.assertTrue(result)
        mock_enqueue.assert_called_once()


class ReconcileSourceAssetsWatermarkTests(TestCase):
    """The reconciliation sweep must advance the rotation watermark for every
    row it probes — otherwise rows whose objects still exist keep the oldest
    ordering position forever, get re-probed every sweep, and starve every row
    beyond the scan limit. Marking is per-row after the probe so an interrupted
    lane never advances rows it never examined."""

    def _sources(self, count: int) -> list[dict]:
        return [
            {
                "source_id": f"src-{i}",
                "owner_id": "u1",
                "doc_slug": f"doc-{i}",
                "gcs_uri": f"gs://b/src-{i}.pdf",
                "gcs_generation": 1,
            }
            for i in range(count)
        ]

    @patch("extractor.tasks.tasks_maintenance.default_storage")
    @patch("extractor.surreal_db.mark_sources_reconciled")
    @patch("extractor.surreal_db.list_active_gcs_sources")
    @override_settings(SURREALDB_OFFLINE=False)
    def test_sweep_watermarks_every_selected_row(self, mock_list, mock_mark, mock_storage):
        from extractor.tasks.tasks_maintenance import _reconcile_source_assets

        mock_list.return_value = self._sources(3)
        mock_storage.exists.return_value = True  # all objects present — the survivor case
        _reconcile_source_assets()
        self.assertEqual(mock_mark.call_count, 3)
        marked_ids = sorted(call.args[0][0] for call in mock_mark.call_args_list)
        self.assertEqual(marked_ids, ["src-0", "src-1", "src-2"])

    @patch("extractor.tasks.tasks_maintenance.default_storage")
    @patch("extractor.surreal_db.mark_sources_reconciled")
    @patch("extractor.surreal_db.list_active_gcs_sources")
    @override_settings(SURREALDB_OFFLINE=False)
    def test_watermark_follows_each_rows_probe(self, mock_list, mock_mark, mock_storage):
        """The mark must trail its row's probe: batch-advancing up front would
        let an interrupted lane skip unprobed rows for a full rotation cycle —
        per-row marking leaves them at the front of the queue for the retry."""
        from extractor.tasks.tasks_maintenance import _reconcile_source_assets

        mock_list.return_value = self._sources(2)
        mock_storage.exists.return_value = True
        events = []
        mock_storage.exists.side_effect = lambda key: events.append(f"probe:{key}") or True
        mock_mark.side_effect = lambda ids: events.append(f"mark:{ids[0]}")
        _reconcile_source_assets()
        self.assertEqual(events, ["probe:src-0.pdf", "mark:src-0", "probe:src-1.pdf", "mark:src-1"])

    @patch("extractor.tasks.tasks_maintenance.default_storage")
    @patch("extractor.surreal_db.mark_sources_reconciled", side_effect=RuntimeError("engine blip"))
    @patch("extractor.surreal_db.list_active_gcs_sources")
    @override_settings(SURREALDB_OFFLINE=False)
    def test_watermark_failure_never_gates_probe_work(self, mock_list, _mark, mock_storage):
        """The watermark is rotation bookkeeping, not correctness-bearing: a
        lost write only re-examines rows early, so its failure must not skip
        the reconciliation probes themselves."""
        from extractor.tasks.tasks_maintenance import _reconcile_source_assets

        mock_list.return_value = self._sources(2)
        mock_storage.exists.return_value = True
        _reconcile_source_assets()  # must not raise
        self.assertEqual(mock_storage.exists.call_count, 2)

    @patch("extractor.tasks.tasks_maintenance.default_storage")
    @patch("extractor.surreal_db.mark_sources_reconciled")
    @patch("extractor.surreal_db.list_active_gcs_sources")
    @override_settings(SURREALDB_OFFLINE=False)
    def test_scan_failure_raises_so_the_delivery_retries(self, mock_list, mock_mark, _storage):
        """The sweep runs as its own acknowledged Cloud Tasks delivery: a
        listing failure means nothing was examined, so returning normally
        would ack an empty pass and defeat the queue retry policy that the
        dispatch split exists to engage. The exception must escape — and no
        watermark may be written for rows the sweep never saw."""
        from extractor.tasks.tasks_maintenance import _reconcile_source_assets

        mock_list.side_effect = RuntimeError("engine down")
        with self.assertRaises(RuntimeError):
            _reconcile_source_assets()
        mock_mark.assert_not_called()


class BackfillChainingTestCase(TestCase):
    """The scheduler-triggered cleanup is the backfill sweep's only production
    activation path — in-process periodic threads are disabled in deployment."""

    @patch("extractor.tasks.tasks_maintenance._reconcile_source_assets")
    @patch("extractor.tasks.cloud_tasks.enqueue")
    @patch("extractor.surreal_db.list_expired_documents", return_value=[])
    @patch("extractor.surreal_db.purge_expired_rag_cache", return_value=0)
    @patch("extractor.surreal_db.purge_expired_kv_cache", return_value=0)
    @patch("extractor.surreal_db.purge_expired_rate_limits", return_value=0)
    @patch("extractor.surreal_db.purge_expired_user_memories", return_value=0)
    def test_cleanup_dispatches_backfill_sweep_task(self, _um, _rl, _kv, _rag, _docs, mock_enqueue, mock_reconcile):
        """The sweep must be dispatched as its own task, never run inline:
        provider 429 backoff inside the sweep can individually burn minutes,
        and the cleanup request answers to Cloud Scheduler's 3-minute default
        deadline — an inline sweep can push the response past it and cause
        retries of the already-durable cleanup."""
        from extractor.task_state import (
            BACKFILL_ANCHOR_EMBEDDINGS_TASK,
            BACKFILL_CHUNK_EMBEDDINGS_TASK,
            BACKFILL_MEMORY_EMBEDDINGS_TASK,
            RECONCILE_SOURCE_ASSETS_TASK,
        )
        from extractor.tasks.tasks_maintenance import cleanup_expired_documents_task

        # Frozen across dispatch and assertion — the hour-slot name derivation
        # and this comparison must share one clock or an hour rollover flakes.
        frozen = timezone.datetime(2026, 12, 21, 4, 30, tzinfo=UTC)
        with patch.object(timezone, "now", return_value=frozen):
            cleanup_expired_documents_task()
        # All three sweep lanes dispatch as their own tasks: anchor, chunk
        # sentinel repair, and memory cross-model adoption/backfill. None may
        # run inline — provider backoff would push the cleanup past the
        # Scheduler deadline.

        hour_slot = frozen.strftime("%Y%m%d%H")
        expected_lanes = [
            (BACKFILL_ANCHOR_EMBEDDINGS_TASK, "backfill-anchor-"),
            (BACKFILL_CHUNK_EMBEDDINGS_TASK, "backfill-chunk-"),
            (BACKFILL_MEMORY_EMBEDDINGS_TASK, "backfill-memory-"),
            (RECONCILE_SOURCE_ASSETS_TASK, "reconcile-source-assets-"),
        ]
        self.assertEqual(len(mock_enqueue.call_args_list), 4)
        for call_obj, (lane_task, lane_prefix) in zip(mock_enqueue.call_args_list, expected_lanes):
            self.assertEqual(call_obj.args[0], lane_task)
            self.assertEqual(call_obj.args[1], {})
            preassigned = call_obj.kwargs.get("preassigned_task_name") or ""
            self.assertIn(f"/tasks/{lane_prefix}", preassigned)
            self.assertTrue(preassigned.endswith(hour_slot), preassigned)

        # The reconciliation sweep is a periodic sweep like the backfill
        # lanes: the maintenance contract forbids executing it inline inside
        # the scheduler-driven cleanup — its serial storage probes compound
        # with the purge work against the 3-minute Scheduler deadline.
        mock_reconcile.assert_not_called()

    @patch("extractor.tasks.tasks_maintenance._reconcile_source_assets")
    @patch(
        "extractor.tasks.cloud_tasks.enqueue",
        side_effect=RuntimeError("queue outage"),
    )
    @patch("extractor.surreal_db.list_expired_documents", return_value=[])
    @patch("extractor.surreal_db.purge_expired_rag_cache", return_value=0)
    @patch("extractor.surreal_db.purge_expired_kv_cache", return_value=0)
    @patch("extractor.surreal_db.purge_expired_rate_limits", return_value=0)
    @patch("extractor.surreal_db.purge_expired_user_memories", return_value=0)
    def test_lane_dispatch_failure_propagates_for_retry(self, _um, _rl, _kv, _rag, _docs, _bf, _reconcile):
        from extractor.tasks.tasks_maintenance import cleanup_expired_documents_task

        # Round-14 OPS-F4 contract inversion: the failure MUST propagate so
        # the delivery stays retryable — swallowing it acked the pass while
        # the whole sweep chain silently died, and a persistent dispatch
        # outage disabled every maintenance lane with zero signal. The
        # redelivery converges safely: already-dispatched lanes collide on
        # their deterministic preassigned names, which enqueue treats as
        # success, so a retry re-attempts exactly the failed lanes. The
        # cleanup's own purge work is already durable and idempotent, so the
        # redelivery cost is one bounded re-scan.
        with self.assertRaises(RuntimeError):
            cleanup_expired_documents_task()

    def test_registry_exposes_backfill_task(self):
        from extractor.task_state import (
            BACKFILL_ANCHOR_EMBEDDINGS_TASK,
            BACKFILL_CHUNK_EMBEDDINGS_TASK,
            RECONCILE_SOURCE_ASSETS_TASK,
        )
        from extractor.tasks.task_handlers import ensure_task_registry

        registry = ensure_task_registry()
        self.assertIn(BACKFILL_ANCHOR_EMBEDDINGS_TASK, registry)
        # The chunk sentinel sweep must be dispatch-addressable or it is dead
        # code in production — in-process threads are disabled in deployment.
        self.assertIn(BACKFILL_CHUNK_EMBEDDINGS_TASK, registry)
        # Same activation contract for the reconciliation sweep.
        self.assertIn(RECONCILE_SOURCE_ASSETS_TASK, registry)

    def test_reconcile_task_handler_invokes_sweep(self):
        """The registered handler must reach the sweep implementation — a
        registry entry pointing at a no-op is dead code with extra steps."""
        from extractor.tasks import tasks_maintenance as tm

        with patch("extractor.tasks.tasks_maintenance._reconcile_source_assets") as sweep:
            tm.reconcile_source_assets_task({})
        sweep.assert_called_once_with()


class AssertRlsPostureTestCase(TestCase):
    """The hourly RLS invariant assertion must skip non-Postgres and fail loud."""

    def test_skips_non_postgres_backend(self):
        from extractor.tasks.tasks_maintenance import _assert_rls_posture

        with patch("extractor.tasks.tasks_maintenance.connection") as mock_conn:
            mock_conn.vendor = "sqlite"
            with patch("extractor.tasks.tasks_maintenance.logger") as mock_logger:
                _assert_rls_posture()
        mock_logger.error.assert_not_called()
        mock_conn.cursor.assert_not_called()

    def test_quiet_when_all_tables_protected(self):
        from extractor.tasks.tasks_maintenance import _assert_rls_posture

        cursor = MagicMock()
        cursor.fetchall.return_value = []
        cm = MagicMock()
        cm.__enter__.return_value = cursor
        with patch("extractor.tasks.tasks_maintenance.connection") as mock_conn:
            mock_conn.vendor = "postgresql"
            mock_conn.cursor.return_value = cm
            with patch("extractor.tasks.tasks_maintenance.logger") as mock_logger:
                _assert_rls_posture()
        mock_logger.error.assert_not_called()

    def test_loud_error_names_unprotected_tables(self):
        from extractor.tasks.tasks_maintenance import _assert_rls_posture

        cursor = MagicMock()
        cursor.fetchall.return_value = [("auth_user",), ("django_session",)]
        cm = MagicMock()
        cm.__enter__.return_value = cursor
        with patch("extractor.tasks.tasks_maintenance.connection") as mock_conn:
            mock_conn.vendor = "postgresql"
            mock_conn.cursor.return_value = cm
            with patch("extractor.tasks.tasks_maintenance.logger") as mock_logger:
                _assert_rls_posture()
        mock_logger.error.assert_called_once()
        args = mock_logger.error.call_args.args
        rendered = args[0] % args[1:]
        self.assertIn("auth_user", rendered)
        self.assertIn("django_session", rendered)

    def test_indeterminate_check_is_reportable_not_silent(self):
        from extractor.tasks.tasks_maintenance import _assert_rls_posture

        with patch("extractor.tasks.tasks_maintenance.connection") as mock_conn:
            mock_conn.vendor = "postgresql"
            mock_conn.cursor.side_effect = Exception("catalog unreachable")
            with patch("extractor.tasks.tasks_maintenance.logger") as mock_logger:
                _assert_rls_posture()
        # logger.exception is error-level plus traceback capture; the contract
        # pinned here is reportability of the indeterminate posture, not the
        # specific logging method.
        mock_logger.exception.assert_called_once()
        self.assertIn("could not complete", mock_logger.exception.call_args.args[0])

    def test_probe_includes_partitioned_table_parents(self):
        from extractor.tasks.tasks_maintenance import _assert_rls_posture

        cursor = MagicMock()
        cursor.fetchall.return_value = []
        cm = MagicMock()
        cm.__enter__.return_value = cursor
        with patch("extractor.tasks.tasks_maintenance.connection") as mock_conn:
            mock_conn.vendor = "postgresql"
            mock_conn.cursor.return_value = cm
            _assert_rls_posture()
        # Partitioned parents are relkind 'p', not 'r': excluding them would
        # leave a partitioned public table outside the safety net.
        sql = cursor.execute.call_args.args[0]
        assert "IN ('r', 'p')" in sql

    @patch("extractor.tasks.cloud_tasks.enqueue", return_value=None)
    @patch("extractor.tasks.tasks_maintenance._reconcile_source_assets")
    @patch("extractor.surreal_db.purge_expired_user_memories")
    @patch("extractor.surreal_db.purge_expired_rate_limits")
    @patch("extractor.surreal_db.purge_expired_kv_cache")
    @patch("extractor.surreal_db.purge_expired_rag_cache")
    @patch("extractor.surreal_db.list_expired_documents", side_effect=RuntimeError("surreal down"))
    def test_probe_runs_despite_surreal_outage(self, _list, _rag, _kv, _rl, _um, _reconcile, _enqueue):
        from extractor.tasks.tasks_maintenance import cleanup_expired_documents_task

        cursor = MagicMock()
        cursor.fetchall.return_value = []
        cm = MagicMock()
        cm.__enter__.return_value = cursor
        with patch("extractor.tasks.tasks_maintenance.connection") as mock_conn:
            mock_conn.vendor = "postgresql"
            mock_conn.cursor.return_value = cm
            try:
                cleanup_expired_documents_task()
            except RuntimeError:
                pass
        # The probe is PostgreSQL-only and independent of the engine outage:
        # it must have executed before the Surreal-backed sweep raised.
        cursor.execute.assert_called_once()


class BackfillDispatchIdentityTests(SimpleTestCase):
    """Backfill sweep dispatches must carry deterministic hour-scoped identities.

    A retried cleanup within the same hour recomputes the same task name, so
    Cloud Tasks' AlreadyExists dedupes the redispatch instead of running two
    deliveries whose deterministic row selection embeds the same rows twice.
    """

    def test_all_four_lanes_dispatch_with_deterministic_names(self):
        from extractor.tasks import tasks_maintenance as tm

        enqueued = []

        def fake_enqueue(task_name, payload, **kwargs):
            enqueued.append((task_name, kwargs.get("preassigned_task_name")))

        # Freeze the clock for dispatch AND assertion: an hour rollover between
        # the two would reject correctly generated names — a once-per-hour race.
        frozen = timezone.datetime(2026, 12, 21, 4, 30, tzinfo=UTC)
        with (
            patch("extractor.tasks.cloud_tasks.enqueue", side_effect=fake_enqueue),
            patch.object(timezone, "now", return_value=frozen),
        ):
            tm._chain_dispatch_maintenance_sweeps()

        self.assertEqual(len(enqueued), 4)
        for task_name, preassigned in enqueued:
            self.assertIsNotNone(preassigned, f"{task_name} dispatched without a deterministic identity")
            self.assertTrue(
                "/tasks/backfill-" in preassigned or "/tasks/reconcile-source-assets-" in preassigned,
                preassigned,
            )
        hour_slot = frozen.strftime("%Y%m%d%H")
        for _task_name, preassigned in enqueued:
            self.assertTrue(preassigned.endswith(hour_slot), preassigned)

    def test_already_exists_is_dispatch_success_for_deterministic_lanes(self):
        """An ambiguous create_task (committed but response lost) must not
        re-report failure: the redispatch finds the original task queued,
        which is exactly the outcome the caller wanted."""
        from google.api_core.exceptions import AlreadyExists

        import extractor.tasks.cloud_tasks as cloud_tasks

        with (
            patch.object(cloud_tasks, "get_gcp_project_details", return_value={"project_id": "p", "region": "r"}),
            patch.object(cloud_tasks.settings, "WORKER_URL", "https://worker.example", create=True),
            patch.object(cloud_tasks.settings, "CLOUD_TASKS_SERVICE_ACCOUNT", "sa@example", create=True),
            patch.object(cloud_tasks, "get_tasks_client") as mock_client,
            patch.object(cloud_tasks, "_persist_document_task"),
        ):
            mock_client.return_value.create_task.side_effect = AlreadyExists("exists")
            cloud_tasks.enqueue(
                "backfill_anchor_embeddings",
                {},
                preassigned_task_name="projects/p/locations/r/queues/q/tasks/backfill-anchor-2026122104",
            )

    def test_already_exists_still_raises_for_random_names(self):
        """Without a deterministic preassigned name the dedupe contract does
        not apply — collisions are anomalies, not confirmations."""
        from google.api_core.exceptions import AlreadyExists

        import extractor.tasks.cloud_tasks as cloud_tasks

        with (
            patch.object(cloud_tasks, "get_gcp_project_details", return_value={"project_id": "p", "region": "r"}),
            patch.object(cloud_tasks.settings, "WORKER_URL", "https://worker.example", create=True),
            patch.object(cloud_tasks.settings, "CLOUD_TASKS_SERVICE_ACCOUNT", "sa@example", create=True),
            patch.object(cloud_tasks, "get_tasks_client") as mock_client,
            patch.object(cloud_tasks, "_persist_document_task"),
            patch.object(cloud_tasks.settings, "DEBUG", False),
            patch.object(cloud_tasks, "is_offline", return_value=False),
        ):
            mock_client.return_value.create_task.side_effect = AlreadyExists("exists")
            with self.assertRaises(RuntimeError):
                cloud_tasks.enqueue("backfill_anchor_embeddings", {})
