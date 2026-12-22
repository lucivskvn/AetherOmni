"""Direct tests for extractor.surreal.surreal_cache RAG-cache and purge helpers."""

from datetime import UTC, datetime
from unittest.mock import patch

from django.test import SimpleTestCase

from extractor.surreal import surreal_cache


class FindPurgeCountTests(SimpleTestCase):
    def test_finds_n_in_nested_result(self):
        res = [{"status": "OK", "result": [{"n": 7}]}]
        self.assertEqual(surreal_cache._find_purge_count(res), 7)

    def test_finds_n_deep_in_lists(self):
        res = [[[{"other": 1}, {"n": 3}]]]
        self.assertEqual(surreal_cache._find_purge_count(res), 3)

    def test_missing_n_returns_none(self):
        self.assertIsNone(surreal_cache._find_purge_count([{"status": "OK"}]))
        self.assertIsNone(surreal_cache._find_purge_count("nope"))
        self.assertIsNone(surreal_cache._find_purge_count(None))

    def test_none_n_coerces_to_zero(self):
        self.assertEqual(surreal_cache._find_purge_count({"n": None}), 0)


class PurgeExpiredTableTests(SimpleTestCase):
    def _run_result(self, n):
        return [{"result": [{"n": n}]}]

    @patch("extractor.surreal_db.check_surreal_error")
    @patch("extractor.surreal_db.run")
    def test_deletes_expired_and_returns_count(self, mock_run, _mock_check):
        mock_run.return_value = self._run_result(4)
        count = surreal_cache.purge_expired_table("rag_cache")
        self.assertEqual(count, 4)
        sql = mock_run.call_args[0][0]
        self.assertIn("DELETE FROM rag_cache", sql)
        self.assertIn("expires_at < time::now()", sql)
        self.assertIn("BEGIN TRANSACTION", sql)
        # NONE sorts below every datetime in SurrealDB, so the bare comparison
        # would match permanent rows; the guard is what retains them.
        self.assertIn("expires_at IS NOT NONE AND expires_at < time::now()", sql)
        self.assertNotIn(" OR expires_at IS NONE", sql)

    @patch("extractor.surreal_db.check_surreal_error")
    @patch("extractor.surreal_db.run")
    def test_reap_null_adds_is_none_predicate(self, mock_run, _mock_check):
        mock_run.return_value = self._run_result(2)
        surreal_cache.purge_expired_table("rag_cache", reap_null_expires_at=True)
        sql = mock_run.call_args[0][0]
        self.assertIn("expires_at IS NONE", sql)

    @patch("extractor.surreal_db.check_surreal_error")
    @patch("extractor.surreal_db.run")
    def test_missing_count_returns_zero(self, mock_run, _mock_check):
        mock_run.return_value = [{"result": []}]
        self.assertEqual(surreal_cache.purge_expired_table("rag_cache"), 0)

    @patch("extractor.surreal_db.check_surreal_error")
    @patch("extractor.surreal_db.run")
    def test_purge_expired_rag_cache_reaps_nulls(self, mock_run, _mock_check):
        mock_run.return_value = self._run_result(1)
        surreal_cache.purge_expired_rag_cache()
        sql = mock_run.call_args[0][0]
        self.assertIn("DELETE FROM rag_cache", sql)
        self.assertIn("expires_at IS NONE", sql)


class RagCacheCrudTests(SimpleTestCase):
    @patch("extractor.surreal_db.run")
    def test_upsert_passes_all_fields(self, mock_run):
        before = datetime.now(UTC)
        surreal_cache.upsert_rag_cache(
            user_id="user-1",
            query_text="query text",
            query_embedding=[0.1, 0.2],
            answer_text="answer",
            sources=["doc-a"],
            ttl_seconds=60,
        )
        sql, params = mock_run.call_args[0]
        # Deterministic record id: an ambiguous-commit transport retry must
        # converge onto the same row instead of duplicating it (round-8 L9).
        self.assertIn("UPSERT type::record('rag_cache', $record_key)", sql)
        self.assertEqual(params["user_id"], "user-1")
        self.assertEqual(params["query_text"], "query text")
        self.assertEqual(params["query_embedding"], [0.1, 0.2])
        self.assertEqual(params["answer_text"], "answer")
        self.assertEqual(params["sources"], ["doc-a"])
        # Server-clock expiry: window param only, no client-clock timestamp.
        self.assertEqual(params["window_sec"], 60)
        self.assertNotIn("expires_at", params)
        self.assertIn("time::now() + type::duration", sql)

    @patch("extractor.surreal_db.run", return_value=[{"status": "ERR", "detail": "rejected"}])
    def test_err_entry_raises(self, _mock_run):
        # Statement-level ERR results do not raise from run(); the cache
        # write must surface them so callers can log the skipped entry.
        with self.assertRaises(RuntimeError):
            surreal_cache.upsert_rag_cache(
                user_id="user-1", query_text="q", query_embedding=[0.1], answer_text="a", sources=["d"]
            )

    @patch("extractor.surreal_db.run")
    def test_record_key_deterministic_and_scoped(self, mock_run):
        """The replay-convergence key must be stable for identical writes and
        distinct across the semantic scope components (user/query/model/
        corpus revision/document membership)."""
        base = {"user_id": "u", "query_text": "q", "query_embedding": [0.1], "answer_text": "a", "sources": ["d"]}
        keys = []
        for _ in range(2):
            surreal_cache.upsert_rag_cache(**base)
            keys.append(mock_run.call_args[0][1]["record_key"])
        self.assertEqual(keys[0], keys[1])
        for field, value in (
            ("user_id", "other-user"),
            ("query_text", "different query"),
        ):
            variant = {**base, field: value}
            surreal_cache.upsert_rag_cache(**variant)
            self.assertNotEqual(mock_run.call_args[0][1]["record_key"], keys[0], field)
        # Non-keyed payloads (sources/answer/ttl) may differ freely: the key's
        # job is retry convergence for one logical cache write, and the scope
        # partitioning rides on user_id per the caller contract.

    @patch("extractor.surreal_db.check_surreal_error")
    @patch("extractor.surreal_db.run")
    def test_purge_all_deletes_table(self, mock_run, _mock_check):
        surreal_cache.purge_all_rag_cache()
        mock_run.assert_called_once_with("DELETE FROM rag_cache;")

    @patch("extractor.surreal.surreal_cache.is_offline", return_value=True)
    @patch("extractor.surreal_db.run")
    def test_delete_for_document_skipped_offline(self, mock_run, _mock_offline):
        surreal_cache.delete_rag_cache_for_document("doc-1")
        mock_run.assert_not_called()

    @patch("extractor.surreal.surreal_cache.is_offline", return_value=False)
    @patch("extractor.surreal_db.run")
    def test_delete_for_document_scopes_sources(self, mock_run, _mock_offline):
        surreal_cache.delete_rag_cache_for_document("doc-1")
        sql, params = mock_run.call_args[0]
        self.assertIn("INSIDE sources", sql)
        self.assertEqual(params["doc_uuid"], "doc-1")


class SearchRagCacheHnswTests(SimpleTestCase):
    @patch("extractor.surreal_db.first_result")
    @patch("extractor.surreal_db.run")
    def test_filters_by_threshold(self, mock_run, mock_first):
        mock_first.return_value = [
            {"answer_text": "hit", "score": 0.05},
            {"answer_text": "miss", "score": 0.9},
        ]
        results = surreal_cache.search_rag_cache_hnsw("user-1", [0.1] * 8, threshold=0.15)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["answer_text"], "hit")
        _, params = mock_run.call_args[0]
        self.assertEqual(params["user_id"], "user-1")
        self.assertEqual(params["limit"], 1)

    @patch("extractor.surreal_db.first_result", return_value=[])
    @patch("extractor.surreal_db.run")
    def test_semantic_cache_search_is_model_strict(self, mock_run, _mock_first):
        """A cross-space semantic hit serves a wrong cached answer — worse than
        a miss. The cache HNSW must filter to the current embedding model, or a
        model rotation would compare query vectors against incomparable spaces."""
        surreal_cache.search_rag_cache_hnsw("user-1", [0.1] * 768, threshold=0.15)
        sql, params = mock_run.call_args[0]
        self.assertIn("embedding_model = $emb_model", sql)
        self.assertIn("emb_model", params)

    @patch("extractor.surreal_db.first_result", return_value=[])
    @patch("extractor.surreal_db.run")
    def test_semantic_cache_write_stamps_model(self, mock_run, _mock_first):
        """Strict reads can only serve vectors the write path stamps."""
        surreal_cache.upsert_rag_cache(
            user_id="user-1", query_text="q", query_embedding=[0.1] * 768, answer_text="a", sources=[]
        )
        sql, params = mock_run.call_args[0]
        self.assertIn("embedding_model", sql)
        self.assertIn("embedding_model", params)

    @patch("extractor.surreal_db.first_result")
    @patch("extractor.surreal_db.run")
    def test_knn_k_clamped_by_limit(self, mock_run, mock_first):
        mock_first.return_value = []
        surreal_cache.search_rag_cache_hnsw("u", [0.0], limit=100)
        sql = mock_run.call_args[0][0]
        self.assertIn("<|50,40|>", sql)

    @patch("extractor.surreal_db.first_result")
    @patch("extractor.surreal_db.run")
    def test_missing_score_defaults_high_and_is_filtered(self, mock_run, mock_first):
        mock_first.return_value = [{"answer_text": "no-score"}]
        results = surreal_cache.search_rag_cache_hnsw("u", [0.0], threshold=0.15)
        # score defaults to 1.0 -> filtered out by threshold
        self.assertEqual(results, [])
