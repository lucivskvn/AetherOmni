"""Direct unit tests for extractor.surreal.surreal_chunks pure helpers and offline paths."""

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from extractor.surreal import surreal_chunks, surreal_offline_store


class TransactionFlagTests(SimpleTestCase):
    def test_bool_passthrough(self):
        self.assertTrue(surreal_chunks._transaction_flag(True))
        self.assertFalse(surreal_chunks._transaction_flag(False))

    def test_dict_result_bool(self):
        self.assertTrue(surreal_chunks._transaction_flag([{"result": True}]))
        self.assertFalse(surreal_chunks._transaction_flag([{"status": "OK", "result": False}]))

    def test_dict_return_list_bool(self):
        self.assertTrue(surreal_chunks._transaction_flag([{"RETURN": [True]}]))

    def test_no_flag_returns_false(self):
        self.assertFalse(surreal_chunks._transaction_flag([{"result": "rows"}]))
        self.assertFalse(surreal_chunks._transaction_flag(None))


class WorkerChunkWriteErrorTests(SimpleTestCase):
    @patch("extractor.surreal_db.run")
    def test_worker_chunk_write_surreal_error_raises(self, mock_run):
        mock_run.return_value = [{"status": "ERR", "detail": "schema violation"}]
        with self.assertRaises(RuntimeError):
            surreal_chunks._write_worker_chunks("d1", [{"doc_uuid": "d1"}])


class ParseChunkCountsTests(SimpleTestCase):
    def test_counts_and_defaults(self):
        out = surreal_chunks._parse_chunk_counts(
            [{"doc_uuid": "a", "n": 3}, {"doc_uuid": "b", "n": 1}, {"n": 9}], ["a", "b", "c"]
        )
        self.assertEqual(out, {"a": 3, "b": 1, "c": 0})


class Bm25TermTests(SimpleTestCase):
    def test_terms_split_and_dedupe(self):
        terms = surreal_chunks._bm25_query_terms("The the Quick, brown fox!")
        self.assertEqual(terms, ["The", "Quick", "brown", "fox"])

    def test_short_tokens_dropped_and_max_terms(self):
        terms = surreal_chunks._bm25_query_terms("a bb cc dd ee ff gg hh ii jj", max_terms=3)
        self.assertEqual(terms, ["bb", "cc", "dd"])

    def test_empty_query(self):
        self.assertEqual(surreal_chunks._bm25_query_terms("   "), [])


class RankBm25RowsTests(SimpleTestCase):
    def test_ranks_by_term_coverage(self):
        rows = [
            {"content": "alpha only"},
            {"content": "alpha beta gamma"},
            {"content": "unrelated"},
        ]
        out = surreal_chunks._rank_bm25_rows(rows, ["alpha", "beta"], limit=2)
        self.assertEqual(out[0]["content"], "alpha beta gamma")
        self.assertEqual(len(out), 2)

    def test_no_terms_preserves_order(self):
        rows = [{"content": "x"}, {"content": "y"}]
        self.assertEqual(surreal_chunks._rank_bm25_rows(rows, [], limit=1), rows[:1])


class ValidEmbeddingDimTests(SimpleTestCase):
    def test_accepts_768_list(self):
        self.assertTrue(surreal_chunks._valid_embedding_dim([0.0] * 768))

    def test_rejects_wrong_dim_and_non_list(self):
        self.assertFalse(surreal_chunks._valid_embedding_dim([0.0] * 767))
        self.assertFalse(surreal_chunks._valid_embedding_dim("embedding"))
        self.assertFalse(surreal_chunks._valid_embedding_dim([]))


@override_settings(SURREALDB_OFFLINE=False)
class EmbeddingModelCachePredicateTests(SimpleTestCase):
    """B8/G3: cache reads must never serve vectors across model generations."""

    @patch("extractor.surreal_db.run")
    def test_batch_lookup_binds_current_model(self, mock_run):
        mock_run.return_value = [
            {"result": None, "status": "OK"},
            {"result": [{"content": "hello", "embedding": [0.1] * 768}], "status": "OK"},
        ]
        from extractor.surreal.surreal_chunks import find_chunk_embeddings_batch

        # Round-15 TENANT-T1: reuse is tenant-scoped, so the model-binding
        # contract is exercised through the scoped path — unscoped callers
        # get no reuse at all.
        with self.settings(GEMINI_EMBEDDING_MODEL="text-embedding-004"):
            mapping = find_chunk_embeddings_batch(["hello"], scope_owner_id="tenant-a")
        sql, params = mock_run.call_args.args[0], mock_run.call_args.args[1]
        self.assertIn("embedding_model = $model", sql)
        self.assertEqual(params["model"], "text-embedding-004")
        self.assertEqual(mapping["hello"], [0.1] * 768)

    @patch("extractor.surreal_db.run")
    def test_empty_model_selector_never_keys_cache(self, mock_run):
        """An empty GEMINI_EMBEDDING_MODEL is misconfiguration, not a cache key:
        rows stamped "" are unknown-provenance vectors and must never satisfy
        reuse — the lookups must short-circuit before querying at all."""
        from extractor.surreal.surreal_chunks import find_chunk_embedding, find_chunk_embeddings_batch

        # Scoped lookups — unscoped ones never query regardless (TENANT-T1),
        # so an unscoped variant of this pin would be vacuous.
        with self.settings(GEMINI_EMBEDDING_MODEL=""):
            self.assertIsNone(find_chunk_embedding("hello", scope_owner_id="tenant-a"))
            self.assertEqual(find_chunk_embeddings_batch(["hello"], scope_owner_id="tenant-a"), {})
        mock_run.assert_not_called()

    @patch("extractor.surreal_db.run")
    def test_single_lookup_binds_current_model(self, mock_run):
        mock_run.return_value = [
            {"result": None, "status": "OK"},
            {"result": [], "status": "OK"},
        ]
        from extractor.surreal.surreal_chunks import find_chunk_embedding

        with self.settings(GEMINI_EMBEDDING_MODEL="future-model-v2"):
            result = find_chunk_embedding("hello", scope_owner_id="tenant-a")
        params = mock_run.call_args.args[1]
        self.assertEqual(params["model"], "future-model-v2")
        self.assertIsNone(result)

    @patch("extractor.surreal_db.run")
    def test_recreate_chunks_stamps_current_model(self, mock_run):
        from extractor.surreal.surreal_chunks import recreate_chunks

        mock_run.return_value = [{"status": "OK", "result": True}]
        with self.settings(GEMINI_EMBEDDING_MODEL="text-embedding-004"):
            recreate_chunks("doc-x", [{"content": "c", "embedding": [0.1] * 768, "chunk_index": 0}])
        payloads = []
        for c in mock_run.call_args_list:
            if len(c.args) > 1 and isinstance(c.args[1], dict) and c.args[1].get("payloads"):
                payloads.extend(c.args[1]["payloads"])
        self.assertTrue(payloads, "no insert payloads captured")
        self.assertTrue(all(row.get("embedding_model") == "text-embedding-004" for row in payloads))

    @patch("extractor.surreal_db.run")
    def test_recreate_chunks_preserves_explicit_model(self, mock_run):
        """Cloned rows carry their original producing model; stamping must not overwrite it."""
        from extractor.surreal.surreal_chunks import recreate_chunks

        mock_run.return_value = [{"status": "OK", "result": True}]
        with self.settings(GEMINI_EMBEDDING_MODEL="new-model"):
            recreate_chunks(
                "doc-x", [{"content": "c", "embedding": [0.1] * 768, "chunk_index": 0, "embedding_model": "old-model"}]
            )
        payloads = []
        for c in mock_run.call_args_list:
            if len(c.args) > 1 and isinstance(c.args[1], dict) and c.args[1].get("payloads"):
                payloads.extend(c.args[1]["payloads"])
        self.assertTrue(payloads, "no insert payloads captured")
        self.assertTrue(all(row.get("embedding_model") == "old-model" for row in payloads))


@override_settings(SURREALDB_OFFLINE=True)
class OfflineChunkStoreTests(SimpleTestCase):
    def setUp(self):
        surreal_offline_store.clear_all()

    def tearDown(self):
        surreal_offline_store.clear_all()

    def test_offline_chunk_roundtrip(self):
        payloads = [{"doc_uuid": "d1", "chunk_index": 0, "content": "hello"}]
        surreal_chunks.recreate_chunks("d1", payloads)
        self.assertEqual(len(surreal_chunks.get_document_chunks("d1")), 1)
        self.assertEqual(surreal_chunks.count_document_chunks("d1"), 1)

    def test_offline_delete_chunks(self):
        surreal_chunks.recreate_chunks("d1", [{"doc_uuid": "d1", "chunk_index": 0, "content": "x"}])
        surreal_chunks.delete_chunks("d1")
        self.assertEqual(surreal_chunks.count_document_chunks("d1"), 0)

    def test_offline_clone_chunks(self):
        surreal_chunks.recreate_chunks("src", [{"doc_uuid": "src", "chunk_index": 0, "content": "x"}])
        surreal_chunks.clone_chunks("src", "dst")
        cloned = surreal_chunks.get_document_all_chunks("dst")
        self.assertEqual(len(cloned), 1)
        self.assertEqual(cloned[0]["doc_uuid"], "dst")

    def test_offline_bm25_search(self):
        surreal_chunks.recreate_chunks(
            "d1",
            [
                {"doc_uuid": "d1", "chunk_index": 0, "content": "alpha beta content"},
                {"doc_uuid": "d1", "chunk_index": 1, "content": "gamma delta"},
            ],
        )
        results = surreal_chunks.search_chunks_bm25("alpha beta", limit=5, allowed_doc_uuids=None)
        self.assertTrue(results)
        self.assertEqual(results[0]["content"], "alpha beta content")

    @override_settings(SURREALDB_OFFLINE=True)
    def test_offline_bm25_tolerates_none_content(self):
        # A chunk row with content=None must not crash the punctuation-only
        # query path (empty term list takes the whole-query CONTAINS branch).
        surreal_offline_store.offline_chunks["d1"] = [{"doc_uuid": "d1", "content": None}]
        self.assertEqual(surreal_chunks.search_chunks_bm25("!!!", limit=5, allowed_doc_uuids=None), [])


@override_settings(SURREALDB_OFFLINE=True)
class OfflineChunkShapeParityTests(SimpleTestCase):
    """Round-16 HARNES-H1: the offline chunk rows must carry the same keys the
    online rows do. Pre-fix they were stored verbatim — no doc_uuid, no record
    id, no embedding_model — so reciprocal-rank fusion collapsed every chunk
    onto the cross-document keys "_0"/"_1" and citation rendering produced
    uuid-less deep links with Unknown metadata."""

    def tearDown(self):
        surreal_offline_store.offline_chunks.clear()

    def test_offline_rows_carry_doc_uuid_id_and_embedding_model(self):
        payloads = [
            {"chunk_index": 0, "content": "alpha", "embedding": [0.1] * 8},
            {"chunk_index": 1, "content": "beta", "embedding": [0.2] * 8},
        ]
        surreal_chunks.recreate_chunks("doc-uuid-x", payloads)
        rows = surreal_offline_store.offline_chunks["doc-uuid-x"]
        for row in rows:
            self.assertEqual(row["doc_uuid"], "doc-uuid-x")
            self.assertIn("id", row)
            self.assertTrue(str(row["id"]).startswith("chunks:"))
            self.assertIn("embedding_model", row)

    def test_fusion_keys_are_unique_across_documents(self):
        # The RRF fallback key is doc_uuid + "_" + chunk_index — pre-fix both
        # sides were absent and every document's chunks collided onto the
        # same few keys, silently overwriting each other in the fusion map.
        surreal_chunks.recreate_chunks("doc-a", [{"chunk_index": 0, "content": "a", "embedding": [0.1] * 8}])
        surreal_chunks.recreate_chunks("doc-b", [{"chunk_index": 0, "content": "b", "embedding": [0.2] * 8}])
        keys = set()
        for doc_uuid in ("doc-a", "doc-b"):
            for row in surreal_offline_store.offline_chunks[doc_uuid]:
                keys.add(str(row.get("id") or (str(row.get("doc_uuid", "")) + "_" + str(row.get("chunk_index", 0)))))
        self.assertEqual(len(keys), 2)
