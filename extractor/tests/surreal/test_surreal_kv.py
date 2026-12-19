"""Direct tests for extractor.surreal.surreal_kv KV-cache adapter."""

import json
from unittest.mock import patch

from django.test import SimpleTestCase

from extractor.surreal import surreal_kv


class KvCacheGetTests(SimpleTestCase):
    @patch("extractor.surreal_db.first_result")
    @patch("extractor.surreal_db.run")
    def test_hit_deserializes_json_string(self, mock_run, mock_first):
        mock_first.return_value = [{"cache_value": json.dumps({"a": 1})}]
        self.assertEqual(surreal_kv.kv_cache_get("k"), {"a": 1})
        _, params = mock_run.call_args[0]
        self.assertEqual(params["cache_key"], "k")
        # Expiry predicate is part of the query contract.
        self.assertIn("expires_at > time::now()", mock_run.call_args[0][0])

    @patch("extractor.surreal_db.first_result")
    @patch("extractor.surreal_db.run")
    def test_unparseable_value_reads_as_clean_miss(self, mock_run, mock_first):
        # kv_cache_set always JSON-encodes, so a non-JSON cache_value is a
        # corrupt/legacy entry: it must read as a miss, not leak a truthy
        # wrong-typed string to callers (13efdd7 contract).
        mock_first.return_value = [{"cache_value": "plain-string"}]
        self.assertIsNone(surreal_kv.kv_cache_get("k"))

    @patch("extractor.surreal_db.first_result")
    @patch("extractor.surreal_db.run")
    def test_cache_value_key(self, mock_run, mock_first):
        mock_first.return_value = [{"cache_value": 42}]
        self.assertEqual(surreal_kv.kv_cache_get("k"), 42)

    @patch("extractor.surreal_db.first_result", return_value=[])
    @patch("extractor.surreal_db.run")
    def test_miss_returns_none(self, _mock_run, _mock_first):
        self.assertIsNone(surreal_kv.kv_cache_get("missing"))

    @patch("extractor.surreal_db.first_result", return_value=[{}])
    @patch("extractor.surreal_db.run")
    def test_empty_row_returns_none(self, _mock_run, _mock_first):
        self.assertIsNone(surreal_kv.kv_cache_get("k"))


class KvCacheSetTests(SimpleTestCase):
    @patch("extractor.surreal_db.run")
    def test_ttl_produces_datetime_expiry(self, mock_run):
        surreal_kv.kv_cache_set("k", {"x": 1}, ttl_seconds=60)
        _, params = mock_run.call_args[0]
        # Server-clock expiry: the write carries the window, never a
        # client-clock expires_at timestamp (clock-skew class).
        self.assertEqual(params["window_sec"], 60)
        self.assertNotIn("expires_at", params)
        self.assertEqual(json.loads(params["cache_value"]), {"x": 1})
        sql = mock_run.call_args[0][0]
        self.assertIn("time::now() + type::duration", sql)
        self.assertIn("DELETE FROM kv_cache", sql)
        self.assertIn("BEGIN TRANSACTION", sql)

    @patch("extractor.surreal_db.run")
    def test_no_ttl_writes_none_expiry(self, mock_run):
        surreal_kv.kv_cache_set("k", "v")
        sql = mock_run.call_args[0][0]
        self.assertIn("expires_at: NONE", sql)
        self.assertNotIn("time::now() + type::duration", sql)

    @patch("extractor.surreal_db.run", side_effect=RuntimeError("db down"))
    def test_failure_swallowed_best_effort(self, _mock_run):
        # AUD-373/AUD-328: cache writes degrade silently.
        surreal_kv.kv_cache_set("k", "v")

    @patch("extractor.surreal.surreal_kv.logger")
    @patch("extractor.surreal_db.run", return_value=[{"status": "ERR", "detail": "rejected"}])
    def test_err_entry_degrades_to_logged_skip(self, _mock_run, mock_logger):
        # ERR entries return without raising; they must still reach the
        # best-effort handler so the skipped write is logged, not silent.
        surreal_kv.kv_cache_set("k", "v")
        mock_logger.debug.assert_called()

    @patch("extractor.surreal_db.run")
    def test_non_serializable_value_swallowed(self, mock_run):
        surreal_kv.kv_cache_set("k", object())
        mock_run.assert_not_called()


class KvCacheAddTests(SimpleTestCase):
    @patch("extractor.surreal_db.run", return_value=[{"status": "OK"}])
    def test_insert_success_returns_true(self, _mock_run):
        self.assertTrue(surreal_kv.kv_cache_add("k", "v", ttl_seconds=10))

    def test_duplicate_key_returns_false(self):
        # Genuine contention: the holder's value differs from ours.
        responses = [
            [{"status": "ERR", "detail": "Database record already exists"}],
            [{"cache_value": json.dumps("someone-elses-token")}],
        ]
        with patch("extractor.surreal_db.run", side_effect=responses):
            self.assertFalse(surreal_kv.kv_cache_add("k", "v"))

    def test_same_value_collision_reports_ownership(self):
        # Ambiguous-commit replay: the stored value IS ours — the first attempt
        # committed with its response lost. False contention here self-lockouts
        # the lock holder for the full TTL.
        responses = [
            [{"status": "ERR", "detail": "Database record already exists"}],
            [{"cache_value": json.dumps("v")}],
        ]
        with patch("extractor.surreal_db.run", side_effect=responses):
            self.assertTrue(surreal_kv.kv_cache_add("k", "v"))

    def test_unique_index_violation_returns_false(self):
        # SurrealDB's actual unique-index wording — must not raise, or the
        # export single-flight lock fails open under real contention.
        responses = [
            [
                {
                    "status": "ERR",
                    "detail": "Database index `idx_kv_cache_key` already contains 'k', with record `kv_cache:abc`",
                }
            ],
            [{"cache_value": json.dumps("another-holders-token")}],
        ]
        with patch("extractor.surreal_db.run", side_effect=responses):
            self.assertFalse(surreal_kv.kv_cache_add("k", "v"))

    def test_unexpired_key_still_returns_false_after_expired_reclaim(self):
        # The pre-insert DELETE only removes expired rows; a live unique-index
        # rejection on INSERT must still report contention.
        responses = [
            [
                {"status": "OK"},
                {
                    "status": "ERR",
                    "detail": "Database index `idx_kv_cache_key` already contains 'k', with record `kv_cache:abc`",
                },
            ],
            [{"cache_value": json.dumps("another-holders-token")}],
        ]
        with patch("extractor.surreal_db.run", side_effect=responses):
            self.assertFalse(surreal_kv.kv_cache_add("k", "v", ttl_seconds=10))

    @patch("extractor.surreal_db.run", return_value=[{"status": "OK"}, {"status": "OK"}])
    def test_add_reclaims_expired_key_before_insert(self, mock_run):
        self.assertTrue(surreal_kv.kv_cache_add("k", "v", ttl_seconds=10))
        sql = mock_run.call_args[0][0]
        self.assertIn(
            "DELETE FROM kv_cache WHERE cache_key = $cache_key AND expires_at IS NOT NONE AND expires_at <= time::now()",
            sql,
        )
        self.assertLess(sql.index("DELETE FROM kv_cache"), sql.index("INSERT INTO kv_cache"))

    @patch("extractor.surreal_db.run", return_value=[{"status": "ERR", "detail": "permission denied"}])
    def test_non_duplicate_error_raises(self, _mock_run):
        with self.assertRaises(RuntimeError):
            surreal_kv.kv_cache_add("k", "v")

    @patch("extractor.surreal_db.run", side_effect=ConnectionError("transport"))
    def test_transport_error_propagates(self, _mock_run):
        # Callers apply their own fail-open policy — add() must not swallow.
        with self.assertRaises(ConnectionError):
            surreal_kv.kv_cache_add("k", "v")


class KvCacheDeleteIfValueTests(SimpleTestCase):
    @patch("extractor.surreal_db.run", return_value=[{"result": [{"id": "kv_cache:1"}]}])
    def test_matching_value_deletes_and_returns_true(self, mock_run):
        self.assertTrue(surreal_kv.kv_cache_delete_if_value("k", "tok-1"))
        sql, params = mock_run.call_args[0]
        self.assertIn("cache_value = $cache_value", sql)
        # Bare DELETE can return an empty result on SurrealDB 3.x; RETURN
        # BEFORE makes the deleted-row boolean contract explicit.
        self.assertIn("RETURN BEFORE", sql)
        self.assertEqual(params["cache_key"], "k")
        self.assertEqual(params["cache_value"], json.dumps("tok-1"))

    @patch("extractor.surreal_db.run", return_value=[{"result": []}])
    def test_mismatched_value_keeps_row_and_returns_false(self, _mock_run):
        # A reclaimed lock row holds the newer owner's token; the stale
        # owner's release must not match it.
        self.assertFalse(surreal_kv.kv_cache_delete_if_value("k", "old-token"))


class KvCacheDeleteTests(SimpleTestCase):
    @patch("extractor.surreal_db.check_surreal_error")
    @patch("extractor.surreal_db.run")
    def test_delete_exact_key(self, mock_run, mock_check):
        surreal_kv.kv_cache_delete("k1")
        sql, params = mock_run.call_args[0]
        self.assertIn("DELETE FROM kv_cache WHERE cache_key", sql)
        self.assertEqual(params["cache_key"], "k1")
        mock_check.assert_called_once_with(mock_run.return_value)

    @patch("extractor.surreal_db.check_surreal_error")
    @patch("extractor.surreal_db.run")
    def test_delete_pattern_uses_prefix(self, mock_run, mock_check):
        surreal_kv.kv_cache_delete_pattern("rag_search_cache:")
        sql, params = mock_run.call_args[0]
        self.assertIn("string::starts_with", sql)
        self.assertEqual(params["prefix"], "rag_search_cache:")
        mock_check.assert_called_once_with(mock_run.return_value)

    @patch("extractor.surreal_db.run", return_value=[{"status": "ERR", "detail": "delete denied"}])
    def test_delete_propagates_statement_error(self, _mock_run):
        with self.assertRaisesRegex(RuntimeError, "delete denied"):
            surreal_kv.kv_cache_delete("k1")

    def test_purge_delegates_to_shared_helper(self):
        # purge_expired_kv_cache delegates to surreal_cache's transactional
        # purge (NULL expires_at = permanent for kv_cache, no reap flag).
        with patch("extractor.surreal.surreal_cache.purge_expired_table", return_value=3) as mock_cache_purge:
            self.assertEqual(surreal_kv.purge_expired_kv_cache(), 3)
            mock_cache_purge.assert_called_once_with("kv_cache")
