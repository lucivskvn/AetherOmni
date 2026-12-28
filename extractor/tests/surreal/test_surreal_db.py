from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock, MagicMock, call, patch

from django.test import SimpleTestCase, TestCase, override_settings

from extractor import surreal_db
from extractor.document_record import DocumentWritePayload
from extractor.surreal import surreal_audit, surreal_chunks, surreal_documents


class SurrealDBClientTestCase(TestCase):
    def setUp(self):
        from django.conf import settings

        self.original_offline = getattr(settings, "SURREALDB_OFFLINE", False)
        settings.SURREALDB_OFFLINE = False

    def tearDown(self):
        from django.conf import settings

        settings.SURREALDB_OFFLINE = self.original_offline
        surreal_db._reset_detected_config()
        surreal_db._RPC_DB = None
        surreal_db._RPC_DB_NS = None
        surreal_db._RPC_DB_NAME = None

    def _create_mock_db(self, return_value=None):
        mock_db = MagicMock()
        mock_db.connect = AsyncMock()
        mock_db.close = AsyncMock()
        mock_db.signin = AsyncMock()
        mock_db.use = AsyncMock()
        mock_db.query = AsyncMock(return_value=return_value or [])
        mock_db.query_raw = AsyncMock(return_value={"result": return_value or []})
        return mock_db

    @override_settings(
        DEBUG=False,
        SURREAL_URL="ws:" + "//surreal.example.test:8000",
    )
    def test_get_surreal_url_rejects_unencrypted_production_transport(self):
        surreal_db._reset_detected_config()
        with self.assertRaisesRegex(ValueError, "encrypted wss transport"):
            surreal_db._get_surreal_url()

    @override_settings(DEBUG=False, SURREAL_URL="https://surreal.example.test")
    def test_get_surreal_url_normalizes_secure_http_transport(self):
        surreal_db._reset_detected_config()
        self.assertEqual(surreal_db._get_surreal_url(), "wss://surreal.example.test/rpc")
        surreal_db._reset_detected_config()

    @override_settings(DEBUG=True, SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_check_health_online(self, mock_surreal):
        mock_db = self._create_mock_db()
        mock_surreal.return_value = mock_db
        self.assertTrue(surreal_db.check_health())
        mock_surreal.assert_called_once()

    @override_settings(DEBUG=True)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_check_health_in_running_event_loop(self, mock_surreal):
        import asyncio

        mock_db = self._create_mock_db()
        mock_surreal.return_value = mock_db

        async def _test():
            return surreal_db.check_health()

        result = asyncio.run(_test())
        self.assertTrue(result)
        mock_surreal.assert_called_once()

    @override_settings(DEBUG=True)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_check_health_offline(self, mock_surreal):
        mock_surreal.side_effect = Exception("Connection refused")
        self.assertFalse(surreal_db.check_health())
        mock_surreal.assert_called_once()

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run", side_effect=RuntimeError("database unavailable"))
    def test_rate_limit_denies_when_surrealdb_is_unavailable(self, run):
        self.assertFalse(surreal_db.consume_rate_limit_slot_atomic("user:123", max_requests=5, window_seconds=60))

    @override_settings(SURREALDB_OFFLINE=True)
    @patch("extractor.models.MonthlySpendLog.add_cost", return_value=True)
    def testflush_document_cost_accepts_surreal_datetime(self, mock_add_cost):
        created_at = datetime(2026, 8, 12, tzinfo=UTC)

        self.assertTrue(
            surreal_audit.flush_document_cost(
                {"created_at": created_at, "cost_usd": 1.25, "input_tokens": 10, "output_tokens": 20}
            )
        )
        self.assertTrue(
            surreal_audit.flush_document_cost(
                {"created_at": "2026-08-12T00:00:00Z", "cost_usd": 1.25, "input_tokens": 10, "output_tokens": 20}
            )
        )
        mock_add_cost.assert_has_calls(
            [
                call(date=created_at, cost=Decimal("1.25"), input_tokens=10, output_tokens=20),
                call(date=datetime(2026, 8, 12, tzinfo=UTC), cost=Decimal("1.25"), input_tokens=10, output_tokens=20),
            ]
        )

    @override_settings(SURREALDB_OFFLINE=True)
    @patch("extractor.models.MonthlySpendLog.add_cost", return_value=True)
    def testflush_document_cost_normalizes_naive_timestamps_to_utc(self, mock_add_cost):
        # Round-11 D2: the audit path previously bypassed the shared
        # naive→UTC parser, so a naive stamp reached the ledger unnormalized
        # while every other spend path attributed it in UTC — offline/live
        # month attribution diverged for the same document.
        self.assertTrue(surreal_audit.flush_document_cost({"created_at": "2026-08-12T00:00:00", "cost_usd": 1.25}))
        date_arg = mock_add_cost.call_args.kwargs["date"]
        self.assertIsNotNone(date_arg.tzinfo)
        self.assertEqual(date_arg, datetime(2026, 8, 12, tzinfo=UTC))

    @override_settings(SURREALDB_OFFLINE=True)
    @patch("extractor.models.MonthlySpendLog.add_cost", return_value=False)
    def testflush_document_cost_reports_ledger_persistence_failure(self, mock_add_cost):
        self.assertFalse(surreal_audit.flush_document_cost({"created_at": "2026-08-12T00:00:00Z", "cost_usd": 1.25}))
        mock_add_cost.assert_called_once()

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run")
    def test_online_cost_reconciliation_is_document_idempotent(self, mock_run):
        document = {
            "doc_uuid": "paid-document",
            "created_at": "2026-08-12T00:00:00Z",
            "cost_usd": 1.25,
            "input_tokens": 10,
            "output_tokens": 20,
        }

        self.assertTrue(surreal_audit.flush_document_cost(document))
        sql, params = mock_run.call_args.args
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("document_spend_reconciliations", sql)
        self.assertEqual(params["doc_uuid"], "paid-document")

    @override_settings(SURREALDB_OFFLINE=True)
    @patch("extractor.models.MonthlySpendLog.add_cost")
    def testflush_document_cost_rejects_unsupported_timestamp(self, mock_add_cost):
        self.assertFalse(surreal_audit.flush_document_cost({"created_at": 42, "cost_usd": 1.25}))
        mock_add_cost.assert_not_called()

    @patch("extractor.surreal_db.run")
    @patch("extractor.surreal.surreal_audit.flush_document_cost", return_value=False)
    @patch("extractor.surreal_db.get_document", return_value={"cost_usd": 1.25, "created_at": "not-a-date"})
    def test_delete_document_proceeds_when_spend_cannot_flush_without_bricking(self, _mock_doc, _mock_flush, mock_run):
        # BUG-02: Deletion should not raise a hard RuntimeError that soft-bricks
        # documents permanently. It should log a warning and proceed.
        surreal_db.delete_document("paid-document")
        mock_run.assert_called_once()

    @override_settings(DEBUG=True)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_recreate_chunks(self, mock_surreal):
        mock_db = self._create_mock_db()
        mock_surreal.return_value = mock_db
        doc_uuid = "00000000-0000-0000-0000-000000000000"
        chunks = [{"chunk_index": 0, "content": "Text", "embedding": [0.1] * 768}]

        surreal_db.recreate_chunks(doc_uuid, chunks)
        self.assertEqual(mock_db.query_raw.call_count, 2)
        # Non-worker path: mutations are fenced on document existence (AUD-354)
        # rather than running bare DELETE/INSERT transactions.
        delete_sql, delete_params = mock_db.query_raw.call_args_list[0].args
        self.assertIn("LET $guard", delete_sql)
        self.assertIn("DELETE FROM chunks WHERE doc_uuid = $doc_uuid", delete_sql)
        self.assertEqual(delete_params["doc_uuid"], "00000000-0000-0000-0000-000000000000")
        insert_sql, insert_params = mock_db.query_raw.call_args_list[1].args
        # Chunk writes use deterministic record ids + UPSERT so an ambiguous
        # transport retry cannot duplicate rows (AUD-400).
        self.assertIn('type::record("chunks"', insert_sql)
        self.assertIn("UPSERT $rec MERGE $c", insert_sql)
        self.assertEqual(len(insert_params["payloads"]), 1)

    @override_settings(DEBUG=True)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_search_chunks_hnsw(self, mock_surreal):
        query_res = [
            {
                "result": [
                    {
                        "doc_uuid": "00000000-0000-0000-0000-000000000000",
                        "content": "Found text content",
                        "chunk_index": 0,
                    }
                ]
            }
        ]
        mock_db = self._create_mock_db(query_res)
        mock_surreal.return_value = mock_db

        results = surreal_db.search_chunks_hnsw([0.1] * 768, limit=1, allowed_doc_uuids=None)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["content"], "Found text content")
        self.assertEqual(results[0]["chunk_index"], 0)
        self.assertEqual(results[0]["doc_uuid"], "00000000-0000-0000-0000-000000000000")
        mock_db.query_raw.assert_called_once()

    @patch("extractor.surreal_db.run", return_value=[{"result": [{"memory_text": "prefers detail", "score": 0.1}]}])
    def test_search_user_memories_uses_knn_operator(self, mock_run):
        results = surreal_db.search_user_memories("user-1", [0.1] * 8, limit=5)
        sql = mock_run.call_args.args[0]
        self.assertIn("<|", sql)
        self.assertIn("vector::distance::knn()", sql)
        self.assertNotIn("vector::similarity::cosine", sql)
        self.assertEqual(results[0]["memory_text"], "prefers detail")

    @override_settings(DEBUG=True)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_kv_cache_set_and_get(self, mock_surreal):
        query_res = [{"result": [{"cache_value": {"answer": "cached response"}}]}]
        mock_db = self._create_mock_db(query_res)
        mock_surreal.return_value = mock_db

        val = surreal_db.kv_cache_get("my-key")
        self.assertEqual(val, {"answer": "cached response"})
        mock_db.query_raw.assert_called()

    @override_settings(DEBUG=True)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_create_document_filters_invalid_keys(self, mock_surreal):
        query_res = [{"result": [{"doc_uuid": "123", "title": "Test"}]}]
        mock_db = self._create_mock_db(query_res)
        mock_surreal.return_value = mock_db

        data = {
            "doc_uuid": "123",
            "title": "Test",
            "malicious_key": "DROP TABLE documents",
        }
        # Deliberately out-of-contract key: the runtime VALID_DOCUMENT_FIELDS
        # allowlist must filter it even though the TypedDict forbids it.
        res = surreal_db.create_document(cast(DocumentWritePayload, data))
        self.assertEqual(res, {"doc_uuid": "123", "title": "Test"})

        # Check that the payload parameters do not contain malicious_key
        call_args = mock_db.query_raw.call_args[0]
        sql = call_args[0]
        params = call_args[1] if len(call_args) > 1 else mock_db.query_raw.call_args[1].get("params", {})
        payload = params.get("payload", params)
        self.assertNotIn("malicious_key", str(sql))
        self.assertNotIn("malicious_key", payload)
        self.assertIn("doc_uuid", payload)
        self.assertIn("title", payload)

    @override_settings(DEBUG=True)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_update_document_filters_invalid_keys(self, mock_surreal):
        query_res = [{"result": [{"doc_uuid": "123", "title": "Test Updated"}]}]
        mock_db = self._create_mock_db(query_res)
        mock_surreal.return_value = mock_db

        data = {
            "title": "Test Updated",
            "malicious_key": "DROP TABLE documents",
        }
        res = surreal_db.update_document("123", cast(DocumentWritePayload, data))
        self.assertEqual(res, {"doc_uuid": "123", "title": "Test Updated"})

        # Check that the sql does not contain malicious_key
        call_args = mock_db.query_raw.call_args[0]
        sql = call_args[0]
        self.assertNotIn("malicious_key", sql)
        self.assertIn("title", sql)

    @override_settings(DEBUG=True, SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run", return_value=[{"result": [True]}])
    def test_rate_limiting_flow(self, run):

        # First request allowed (initial entry created)
        allowed = surreal_db.consume_rate_limit_slot_atomic("user:123", max_requests=5, window_seconds=60)
        self.assertTrue(allowed)

    @override_settings(DEBUG=True, SURREALDB_OFFLINE=False)
    @patch(
        "extractor.surreal_db.run",
        return_value=[
            {"status": "OK", "result": None},
            {"status": "OK", "result": None},
            {"status": "OK", "result": True},
            {"status": "OK", "result": None},
        ],
    )
    def test_rate_limiting_multi_statement_transaction(self, run):
        allowed = surreal_db.consume_rate_limit_slot_atomic("user:456", max_requests=10, window_seconds=60)
        self.assertTrue(allowed)

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run")
    def test_rate_limit_pair_atomic_single_transaction(self, run):
        run.return_value = [
            {"status": "OK", "result": None},
            {"status": "OK", "result": None},
            {"status": "OK", "result": None},
            {"status": "OK", "result": None},
            {"status": "OK", "result": None},
            {"status": "OK", "result": None},
            {"status": "OK", "result": None},
            {"status": "OK", "result": True},
            {"status": "OK", "result": None},
        ]
        allowed = surreal_db.consume_rate_limit_slot_pair_atomic(
            key1="export:actor", max_requests1=1, key2="export:ip", max_requests2=1, window_seconds=60
        )
        self.assertTrue(allowed)
        self.assertEqual(run.call_count, 1)
        sql, params = run.call_args.args[0], run.call_args.args[1]
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("COMMIT TRANSACTION", sql)
        self.assertIn("$ok1 AND $ok2", sql)
        self.assertEqual(params["key1"], "export:actor")
        self.assertEqual(params["key2"], "export:ip")
        self.assertEqual(params["max1"], 1)
        self.assertEqual(params["max2"], 1)

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run")
    def test_rate_limit_pair_atomic_denies_without_partial_reserve(self, run):
        run.return_value = [{"status": "OK", "result": False}]
        allowed = surreal_db.consume_rate_limit_slot_pair_atomic(
            key1="export:actor", max_requests1=1, key2="export:ip", max_requests2=1, window_seconds=60
        )
        self.assertFalse(allowed)

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal.surreal_rate_limit.consume_rate_limit_slot_atomic", return_value=True)
    def test_rate_limit_pair_atomic_identical_keys_delegate(self, single):
        self.assertTrue(
            surreal_db.consume_rate_limit_slot_pair_atomic(
                key1="same", max_requests1=5, key2="same", max_requests2=2, window_seconds=60
            )
        )
        single.assert_called_once_with("same", 2, window_seconds=60)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_rate_limit_pair_atomic_offline_allows(self):
        self.assertTrue(
            surreal_db.consume_rate_limit_slot_pair_atomic(
                key1="a", max_requests1=1, key2="b", max_requests2=1, window_seconds=60
            )
        )

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run")
    def test_purge_expired_kv_cache_counts_and_deletes_only_expired(self, mock_run):
        # AUD-375: count + delete run in a single transaction. Round-9 review
        # on #577 added the second leg: pre-TTL content rows (ocr:/refine:
        # with expires_at NONE) are reclaimed in the same sweep — they would
        # otherwise retain full document text forever.
        mock_run.return_value = [{"status": "OK", "result": [{"n": 7}]}]

        self.assertEqual(surreal_db.purge_expired_kv_cache(), 7)
        self.assertEqual(mock_run.call_count, 2)
        txn_sql = mock_run.call_args_list[0].args[0]
        self.assertIn("BEGIN TRANSACTION", txn_sql)
        self.assertIn("kv_cache", txn_sql)
        self.assertIn("expires_at < time::now()", txn_sql)
        self.assertIn("DELETE FROM kv_cache", txn_sql)
        legacy_sql = mock_run.call_args_list[1].args[0]
        self.assertIn("expires_at IS NONE", legacy_sql)
        self.assertIn("ocr:", legacy_sql)
        self.assertIn("refine:", legacy_sql)
        # Operational no-expiry rows (rate-limit counters, reference pricing)
        # must survive: the predicate is prefix-scoped to content keys only.
        self.assertNotIn("rate_limit", legacy_sql)

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run")
    def test_purge_expired_rate_limits_counts_and_deletes_only_expired(self, mock_run):
        mock_run.return_value = [{"status": "OK", "result": [{"n": 3}]}]

        self.assertEqual(surreal_db.purge_expired_rate_limits(), 3)
        self.assertEqual(mock_run.call_count, 1)
        sql = mock_run.call_args.args[0]
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("rate_limits", sql)
        self.assertIn("expires_at < time::now()", sql)
        self.assertIn("DELETE FROM rate_limits", sql)

    def test_update_document_offline_nonexistent(self):
        res = surreal_documents._update_document_offline("00000000-0000-0000-0000-000000000000", {"title": "New Title"})
        self.assertIsNone(res)

    def test_delete_offline_document_nonexistent(self):
        # Should not raise exception
        surreal_documents._delete_offline_document("00000000-0000-0000-0000-000000000000")
        surreal_documents._delete_offline_document("not-a-valid-int-or-uuid")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_find_chunk_embeddings_batch_offline(self):
        res = surreal_db.find_chunk_embeddings_batch(["nonexistent-uuid-1", "nonexistent-uuid-2"])
        self.assertEqual(res, {})

    @override_settings(SURREALDB_OFFLINE=True)
    def test_offline_cancel_update_rejects_non_vocabulary_fields(self):
        """The CANCEL_REQUESTED full-update path must honor the SurrealDB field allowlist."""
        from extractor.models import SourceDocument
        from extractor.task_state import CANCEL_REQUESTED

        doc = SourceDocument.objects.create(
            original_filename="vocab_test.pdf",
            file_hash="vocab_hash_123",
            title="Vocab Test Doc",
        )
        original_uuid = doc.uuid
        result = surreal_documents._update_document_offline(
            str(doc.uuid),
            {CANCEL_REQUESTED: True, "uuid": "00000000-0000-0000-0000-000000000000", "title": "Renamed"},
        )
        self.assertTrue(result)
        doc.refresh_from_db()
        self.assertEqual(doc.uuid, original_uuid)
        self.assertTrue(doc.cancel_requested)
        self.assertEqual(doc.title, "Renamed")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_delete_offline_document_purges_chunks(self):
        from extractor.models import SourceDocument

        doc = SourceDocument.objects.create(
            original_filename="offline_test.pdf",
            file_hash="offline_hash_123",
            title="Offline Test Doc",
        )
        doc_uuid = str(doc.uuid)
        chunks = [{"chunk_index": 0, "content": "Sample offline text", "embedding": [0.0] * 768}]
        surreal_db.recreate_chunks(doc_uuid, chunks)
        self.assertEqual(surreal_chunks.count_document_chunks(doc_uuid), 1)

        surreal_db.delete_document(doc_uuid)
        self.assertEqual(surreal_chunks.count_document_chunks(doc_uuid), 0)
        self.assertFalse(SourceDocument.objects.filter(uuid=doc_uuid).exists())

    @override_settings(SURREALDB_OFFLINE=True)
    def test_delete_document_with_mirror_orm_instance_purges_chunks(self):
        # Offline bulk delete passes the SourceDocument ORM instance, not a
        # dict — chunk-store entries must still be dropped or unscoped offline
        # BM25 searches keep serving the deleted document's embeddings.
        from extractor.models import SourceDocument

        doc = SourceDocument.objects.create(
            original_filename="mirror_test.pdf",
            file_hash="mirror_hash_123",
            title="Mirror Test Doc",
        )
        doc_uuid = str(doc.uuid)
        chunks = [{"chunk_index": 0, "content": "Mirror offline text", "embedding": [0.0] * 768}]
        surreal_db.recreate_chunks(doc_uuid, chunks)
        self.assertEqual(surreal_chunks.count_document_chunks(doc_uuid), 1)

        surreal_db.delete_document_with_mirror(doc_uuid, doc)
        self.assertEqual(surreal_chunks.count_document_chunks(doc_uuid), 0)
        self.assertFalse(SourceDocument.objects.filter(uuid=doc_uuid).exists())

    @override_settings(SURREALDB_OFFLINE=True)
    def test_count_documents_with_path_excluding_offline_id_forms(self):
        # Offline docs are addressable by int PK or UUID string; the exclude
        # must not build a uuid lookup Django cannot evaluate ("5" is not a
        # valid UUID and used to raise ValidationError mid-count).
        from extractor.models import SourceDocument

        doc_a = SourceDocument.objects.create(
            original_filename="a.pdf", file_hash="shared_hash", file="uploads/shared.pdf", title="A"
        )
        SourceDocument.objects.create(
            original_filename="b.pdf", file_hash="shared_hash", file="uploads/shared.pdf", title="B"
        )

        # UUID-string exclusion leaves the sibling counted.
        self.assertEqual(surreal_db.count_documents_with_path_excluding("uploads/shared.pdf", str(doc_a.uuid)), 1)
        # Integer-PK exclusion resolves the same row without a uuid lookup.
        self.assertEqual(surreal_db.count_documents_with_path_excluding("uploads/shared.pdf", str(doc_a.id)), 1)
        # Unparseable identifiers simply exclude nothing (over-count is the
        # safe direction: the shared file is preserved, never wrongly purged).
        self.assertEqual(surreal_db.count_documents_with_path_excluding("uploads/shared.pdf", "not-an-id"), 2)

    @override_settings(DEBUG=True)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_create_document_converts_datetime_strings_to_datetime_objects(self, mock_surreal):
        query_res = [{"result": [{"doc_uuid": "123", "title": "Test"}]}]
        mock_db = self._create_mock_db(query_res)
        mock_surreal.return_value = mock_db

        data: DocumentWritePayload = {
            "doc_uuid": "123",
            "title": "Test",
            "created_at": "2026-08-16T07:33:18Z",
            "updated_at": "2026-08-16T07:33:20+00:00",
            "expires_at": datetime(2026, 8, 17, 12, 0, 0, tzinfo=UTC),
        }
        surreal_db.create_document(data)

        call_args = mock_db.query_raw.call_args[0]
        params = call_args[1] if len(call_args) > 1 else mock_db.query_raw.call_args[1].get("params", {})
        payload = params.get("payload", params)

        self.assertIsInstance(payload["created_at"], datetime)
        self.assertEqual(payload["created_at"].tzinfo, UTC)
        self.assertIsInstance(payload["updated_at"], datetime)
        self.assertEqual(payload["updated_at"].tzinfo, UTC)
        self.assertIsInstance(payload["expires_at"], datetime)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_get_documents_mixed_ids_offline(self):
        from extractor.models import SourceDocument

        doc1 = SourceDocument.objects.create(
            original_filename="doc1.pdf",
            file_hash="hash_doc_1",
            title="Doc 1",
        )
        doc2 = SourceDocument.objects.create(
            original_filename="doc2.pdf",
            file_hash="hash_doc_2",
            title="Doc 2",
        )
        # Query using a mix of integer ID (str or int) and UUID string
        res = surreal_db.get_documents([str(doc1.id), str(doc2.uuid)])
        self.assertEqual(len(res), 2)
        resolved_titles = {d["title"] for d in res}
        self.assertEqual(resolved_titles, {"Doc 1", "Doc 2"})

    @override_settings(DEBUG=True)
    @patch("asyncio.sleep", new_callable=AsyncMock)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_async_run_transient_failure_recovery(self, mock_surreal, mock_sleep):
        surreal_db._detected_ns = "korda"
        mock_failing_db = MagicMock()
        mock_failing_db.connect = AsyncMock(side_effect=Exception("Connection reset by peer"))
        mock_failing_db.close = AsyncMock()

        mock_working_db = self._create_mock_db([{"result": [{"id": "1"}]}])

        mock_surreal.side_effect = [mock_failing_db, mock_working_db]

        res = surreal_db.run("SELECT * FROM test;")
        self.assertEqual(res, [{"result": [{"id": "1"}]}])
        self.assertEqual(mock_surreal.call_count, 2)
        mock_sleep.assert_called_once_with(1)

    @override_settings(DEBUG=True)
    @patch("asyncio.sleep", new_callable=AsyncMock)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_async_run_retry_exhaustion(self, mock_surreal, mock_sleep):
        surreal_db._detected_ns = "korda"
        mock_failing_db = MagicMock()
        mock_failing_db.connect = AsyncMock(side_effect=Exception("TCP reset"))
        mock_failing_db.close = AsyncMock()
        mock_surreal.return_value = mock_failing_db

        with self.assertRaisesRegex(RuntimeError, "SurrealDB error after 3 attempts: TCP reset"):
            surreal_db.run("SELECT * FROM test;")

        self.assertEqual(mock_surreal.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)
        mock_sleep.assert_has_calls([call(1), call(2)])

    @override_settings(DEBUG=True)
    @patch("extractor.surreal_db.AsyncSurreal")
    def test_async_run_returns_every_statement_result(self, mock_surreal):
        """Regression: db.query() collapses to the first statement result,
        hiding RETURN/COMMIT values inside transactions. run must use
        query_raw so callers can read every per-statement result."""
        surreal_db._detected_ns = "korda"
        stmts = [
            {"status": "OK", "result": None},
            {"status": "OK", "result": True},
            {"status": "OK", "result": None},
        ]
        mock_db = self._create_mock_db(stmts)
        mock_surreal.return_value = mock_db

        res = surreal_db.run("BEGIN TRANSACTION; RETURN true; COMMIT TRANSACTION;")

        self.assertEqual(res, stmts)
        mock_db.query_raw.assert_called_once()
        mock_db.query.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.recreate_chunks")
    @patch("extractor.surreal_db.run")
    def test_clone_chunks_reads_one_source_generation(self, mock_run, recreate):
        # Clone uses a single atomic chunk read: paginated windows can straddle
        # a concurrent re-embed's delete+insert cycle and mix generations.
        all_chunks = [{"chunk_index": index, "content": str(index)} for index in range(501)]
        mock_run.return_value = [{"result": all_chunks}]

        surreal_db.clone_chunks("source", "target")

        mock_run.assert_called_once()
        sql, params = mock_run.call_args.args
        self.assertIn("doc_uuid = $doc_uuid", sql)
        self.assertEqual(params["doc_uuid"], "source")
        target_uuid, cloned_chunks = recreate.call_args.args
        self.assertEqual(target_uuid, "target")
        self.assertEqual(len(cloned_chunks), 501)
        self.assertEqual(cloned_chunks[-1]["chunk_index"], 500)

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run", return_value=[{"result": []}])
    def test_list_document_statuses_projects_light_fields(self, mock_run):
        self.assertEqual(surreal_db.list_document_statuses(user_id="user-1", limit=25), [])
        sql, params = mock_run.call_args.args
        self.assertIn("SELECT id, doc_uuid, uploaded_by_id, status", sql)
        self.assertIn("(uploaded_by_id = $user_id AND $user_id != '') OR is_public = true", sql)
        self.assertIn("LIMIT $limit", sql)
        self.assertEqual(params, {"user_id": "user-1", "limit": 25})
        for heavy_field in ("raw_markdown", "refined_markdown", "yaml_metadata", "qa_dataset"):
            self.assertNotIn(heavy_field, sql)

        mock_run.reset_mock()
        surreal_db.list_document_statuses(limit=10)
        sql, params = mock_run.call_args.args
        self.assertNotIn("WHERE", sql)
        self.assertEqual(params, {"limit": 10})

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run", return_value=[{"result": []}])
    def test_empty_actor_id_scopes_to_public_not_unscoped(self, mock_run):
        # AUD-377: get_request_actor_id returns "" for sessions missing the
        # Supabase subject. An empty string must scope like any actor value
        # (own + public), never fall through to the unscoped staff/system
        # query — that would leak every tenant's rows to a broken session.
        surreal_db.list_document_statuses(user_id="", limit=5)
        sql, params = mock_run.call_args.args
        self.assertIn("(uploaded_by_id = $user_id AND $user_id != '') OR is_public = true", sql)
        self.assertEqual(params["user_id"], "")

        mock_run.reset_mock()
        surreal_db.get_document_aggregates(user_id="")
        for call_args in mock_run.call_args_list:
            sql, params = call_args.args
            self.assertIn("(uploaded_by_id = $user_id AND $user_id != '') OR is_public = true", sql)
            self.assertEqual(params["user_id"], "")

        mock_run.reset_mock()
        surreal_documents.get_user_total_spend(user_id="")
        sql, params = mock_run.call_args.args
        self.assertIn("uploaded_by_id = $user_id", sql)
        self.assertEqual(params["user_id"], "")

        mock_run.reset_mock()
        surreal_db.get_document_by_hash("deadbeef", user_id="")
        sql, params = mock_run.call_args.args
        self.assertIn("uploaded_by_id = $user_id", sql)
        self.assertEqual(params["user_id"], "")

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run")
    def test_upsert_source_owner_mismatch_is_permanent_value_error(self, mock_run):
        # The online THROW owner-guard surfaces as RuntimeError via
        # check_surreal_error; the Eventarc contract treats ValueError as
        # permanent (ack-and-drop), so the provenance layer must translate.
        mock_run.return_value = [{"status": "ERR", "detail": "Source record belongs to a different owner."}]
        with self.assertRaises(ValueError):
            surreal_db.upsert_source(
                surreal_db.SourceUpsert(
                    source_id="u1:doc",
                    doc_slug="doc",
                    owner_id="u1",
                    title="T",
                    mime_type="application/pdf",
                    gcs_uri="gs://b/raw/x",
                    sha256="abc",
                )
            )

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.run")
    def test_create_crystal_owner_mismatch_is_permanent_value_error(self, mock_run):
        mock_run.return_value = [{"status": "ERR", "detail": "Crystal record belongs to a different owner."}]
        with self.assertRaises(ValueError):
            surreal_db.create_crystal_with_provenance(
                surreal_db.CrystalGrounding(
                    crystal_id="c1",
                    owner_id="u1",
                    doc_slug="doc",
                    title="T",
                    summary="S",
                    anchor_ids=[],
                )
            )


class RecordFieldMirrorDriftTests(SimpleTestCase):
    """TypedDict wire records must not drift from the runtime field allowlists."""

    def test_write_payload_keys_match_valid_document_fields(self):
        from extractor.document_record import DocumentWritePayload

        self.assertEqual(
            set(DocumentWritePayload.__annotations__),
            set(surreal_documents.VALID_DOCUMENT_FIELDS),
        )

    def test_status_record_keys_match_status_doc_fields(self):
        from extractor.document_record import DocumentStatusRecord

        self.assertEqual(
            set(DocumentStatusRecord.__annotations__),
            set(surreal_documents._STATUS_DOC_FIELDS),
        )


@override_settings(SURREALDB_OFFLINE=False)
class DocumentWriteFenceSurrealTests(SimpleTestCase):
    """SurrealDB legs of the document write fences, asserted on emitted SQL."""

    def test_touch_document_fences_expected_task_and_cancel(self):
        with patch("extractor.surreal_db.run", return_value=[{"result": [{"id": "documents:d1"}]}]) as mock_run:
            self.assertTrue(surreal_documents.touch_document("d1", expected_task="task-9"))

        sql, params = mock_run.call_args.args
        self.assertIn("cloud_task_name = $expected_task", sql)
        self.assertIn("cancel_requested != true", sql)
        self.assertEqual(params["expected_task"], "task-9")
        self.assertEqual(params["doc_uuid"], "d1")

    def test_touch_document_without_expected_task_emits_no_fence(self):
        with patch("extractor.surreal_db.run", return_value=[{"result": [{"id": "documents:d1"}]}]) as mock_run:
            self.assertTrue(surreal_documents.touch_document("d1"))

        sql = mock_run.call_args.args[0]
        self.assertNotIn("cloud_task_name", sql)
        self.assertNotIn("cancel_requested", sql)

    def test_conditional_update_surreal_guard_includes_status_set_task_fence(self):
        token = surreal_db.document_task_name.set("worker-1")
        try:
            with patch("extractor.surreal_db.run", return_value=[{"result": [{"doc_uuid": "d1"}]}]) as mock_run:
                result = surreal_db.update_document_lifecycle_if_status(
                    "d1",
                    {"status": "FAILED", "error_message": "boom"},
                    allowed_statuses=["EXTRACTING"],
                )
        finally:
            surreal_db.document_task_name.reset(token)

        self.assertEqual(result["doc_uuid"], "d1")
        sql, params = mock_run.call_args.args
        self.assertIn("status IN $allowed_statuses", sql)
        self.assertIn("cancel_requested != true", sql)
        self.assertIn("cloud_task_name = $expected_task", sql)
        self.assertEqual(params["allowed_statuses"], ["EXTRACTING"])
        self.assertEqual(params["expected_task"], "worker-1")

    def test_cas_update_surreal_guard_includes_status_set_and_fence(self):
        token = surreal_db.document_task_name.set("worker-2")
        try:
            with patch("extractor.surreal_db.run", return_value=[{"result": [{"doc_uuid": "d1"}]}]) as mock_run:
                result = surreal_db.update_document_cas("d1", {"title": "Renamed"}, allowed_statuses=["PENDING"])
        finally:
            surreal_db.document_task_name.reset(token)

        self.assertEqual(result["doc_uuid"], "d1")
        sql, params = mock_run.call_args.args
        self.assertIn("status IN $allowed_statuses", sql)
        self.assertIn("cloud_task_name = $expected_task", sql)
        self.assertEqual(params["allowed_statuses"], ["PENDING"])

    def test_claim_for_processing_surreal_leg_emits_extracting_update(self):
        token = surreal_db.document_task_name.set("worker-3")
        try:
            with patch(
                "extractor.surreal_db.run",
                return_value=[{"result": [{"doc_uuid": "d1", "status": "EXTRACTING"}]}],
            ) as mock_run:
                result = surreal_db.claim_document_for_processing("d1")
        finally:
            surreal_db.document_task_name.reset(token)

        self.assertEqual(result["status"], "EXTRACTING")
        sql, params = mock_run.call_args.args
        self.assertIn("status = 'PENDING'", sql)
        self.assertIn("status = 'EXTRACTING'", sql)
        self.assertIn("pending_operation = ''", sql)
        self.assertIn("cancel_requested != true", sql)
        self.assertIn("cloud_task_name = $expected_task", sql)
        self.assertEqual(params["expected_task"], "worker-3")

    def test_claim_for_reembedding_surreal_leg_requires_reembed_marker(self):
        token = surreal_db.document_task_name.set("worker-4")
        try:
            with patch(
                "extractor.surreal_db.run",
                return_value=[{"result": [{"doc_uuid": "d1", "status": "EMBEDDING"}]}],
            ) as mock_run:
                result = surreal_db.claim_document_for_reembedding("d1")
        finally:
            surreal_db.document_task_name.reset(token)

        self.assertEqual(result["status"], "EMBEDDING")
        sql, params = mock_run.call_args.args
        self.assertIn("status IN $statuses", sql)
        self.assertIn("pending_operation = 'reembed'", sql)
        self.assertIn("cancel_requested != true", sql)
        self.assertIn("cloud_task_name = $expected_task", sql)
        self.assertEqual(params["statuses"], ["PENDING", "COMPLETED", "FAILED"])


class CrystalEvidenceJoinTests(SimpleTestCase):
    """The crystal evidence join must never present superseded anchors as current."""

    def test_superseded_anchors_excluded_and_counted(self):
        from extractor.surreal import surreal_provenance_crystals

        crystals = [
            {
                "crystal_id": "c1",
                "anchor_ids": ["a-active", "a-stale"],
                "title": "T",
                "status": "verified",
            }
        ]
        anchors = {
            "a-active": {"anchor_id": "a-active", "status": "active", "quote": "current"},
            "a-stale": {"anchor_id": "a-stale", "status": "superseded", "quote": "outdated"},
        }
        with (
            patch.object(surreal_provenance_crystals, "list_crystals_for_user", return_value=crystals),
            patch(
                "extractor.surreal.surreal_exam.get_anchors_by_ids",
                return_value=anchors,
            ),
        ):
            result = surreal_provenance_crystals.list_crystals_with_anchors("owner-1")

        self.assertEqual(len(result), 1)
        joined = result[0]["anchors"]
        self.assertEqual([a["anchor_id"] for a in joined], ["a-active"])
        self.assertEqual(result[0]["superseded_anchor_count"], 1)


class HybridFusionIsolationTests(SimpleTestCase):
    """Each retrieval leg degrades independently — one leg's failure must not
    kill the surviving leg's results."""

    def test_hnsw_leg_failure_preserves_bm25_results(self):
        from extractor.surreal import surreal_provenance_anchors as spa

        bm25_row = {"anchor_id": "a-bm25", "quote": "lexical hit", "status": "active"}

        def fake_run(sql, params=None):
            if "@1@" in sql:
                return [bm25_row]
            if "<|" in sql:
                raise RuntimeError("vector index exploded")
            return [[]]

        with (
            patch("extractor.surreal_db.run", side_effect=fake_run),
            patch.object(spa, "is_offline", return_value=False),
        ):
            rows = spa.search_anchors_hybrid("query", owner_id="owner", query_embedding=[0.1] * 768, limit=5)

        self.assertEqual([r["anchor_id"] for r in rows], ["a-bm25"])

    def test_wrong_dim_embedding_degrades_to_bm25(self):
        """A wrong-dimension query vector must not fail the whole query — the
        HNSW leg is skipped and BM25 still answers."""
        from extractor.surreal import surreal_provenance_anchors as spa

        bm25_row = {"anchor_id": "a-bm25", "quote": "lexical hit", "status": "active"}
        hnsw_attempted = []

        def fake_run(sql, params=None):
            if "@1@" in sql:
                return [bm25_row]
            if "<|" in sql:
                hnsw_attempted.append(True)
                return [[]]
            return [[]]

        with (
            patch("extractor.surreal_db.run", side_effect=fake_run),
            patch.object(spa, "is_offline", return_value=False),
        ):
            rows = spa.search_anchors_hybrid("query", owner_id="owner", query_embedding=[0.1] * 256, limit=5)

        self.assertEqual([r["anchor_id"] for r in rows], ["a-bm25"])
        self.assertFalse(hnsw_attempted)


class TransientWriteConflictRetryTests(SimpleTestCase):
    """T-1 (audit6): the retry helper must cover BOTH engine conflict vocabularies.

    Statement-time invalidation reads "query was not executed due to a failed
    transaction"; the commit-time write-write conflict reads "Transaction
    conflict: Write conflict, retry the transaction" — and carries no
    "failed transaction" substring. The crystal write-skew design
    (touch-write manufacturing commit-time conflicts) depends on the second
    shape retrying: it is the detection mechanism, not noise.
    """

    def test_classifier_matches_statement_time_shape(self):
        from extractor.surreal_db import is_transient_write_conflict

        exc = RuntimeError("SurrealDB query failed: The query was not executed due to a failed transaction")
        assert is_transient_write_conflict(exc)

    def test_classifier_matches_commit_time_shape(self):
        from extractor.surreal_db import is_transient_write_conflict

        exc = RuntimeError(
            "SurrealDB query failed: There was a problem with the key-value store: "
            "Transaction conflict: Write conflict, retry the transaction. This transaction can be retried"
        )
        assert is_transient_write_conflict(exc)

    def test_classifier_rejects_permanent_errors(self):
        from extractor.surreal_db import is_transient_write_conflict

        assert not is_transient_write_conflict(RuntimeError("SurrealDB query failed: permission denied"))
        assert not is_transient_write_conflict(RuntimeError("connection reset by peer"))

    def test_execute_write_transaction_retries_commit_time_conflict(self):
        from extractor import surreal_db

        # Engine-reported conflicts arrive inside the response envelope; the
        # transport-level raise path deliberately does not retry because the
        # commit state would be ambiguous (a timed-out write may have landed).
        conflict_envelope = [
            {
                "status": "ERR",
                "detail": "There was a problem with the key-value store: "
                "Transaction conflict: Write conflict, retry the transaction. This transaction can be retried",
            }
        ]
        calls = {"n": 0}

        def flaky_run(sql, params=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return conflict_envelope
            return [{"result": "ok"}]

        with (
            patch("extractor.surreal_db.run", side_effect=flaky_run),
            patch("extractor.surreal_db.time.sleep"),
        ):
            res = surreal_db.execute_write_transaction("CREATE x SET a = 1;", {})
        assert calls["n"] == 2, f"commit-time conflict was not retried (ran {calls['n']}x)"
        assert res == [{"result": "ok"}]

    def test_execute_write_transaction_does_not_retry_permanent(self):
        from extractor import surreal_db

        permanent_envelope = [{"status": "ERR", "detail": "permission denied for table"}]
        calls = {"n": 0}

        def failing_run(sql, params=None):
            calls["n"] += 1
            return permanent_envelope

        with (
            patch("extractor.surreal_db.run", side_effect=failing_run),
            patch("extractor.surreal_db.time.sleep"),
            self.assertRaises(RuntimeError),
        ):
            surreal_db.execute_write_transaction("CREATE x SET a = 1;", {})
        assert calls["n"] == 1, f"permanent error must not retry (ran {calls['n']}x)"
