"""Unit tests for extractor.surreal.surreal_memory user-memory adapter."""

import hashlib
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from extractor.surreal import surreal_memory


class MemoryTtlTests(SimpleTestCase):
    def test_ttl_days_default(self):
        self.assertEqual(surreal_memory._memory_ttl_days(), 180)

    def test_ttl_days_settings_override(self):
        # Round-11 D3: the lane reads through the Django settings layer, not
        # os.environ directly — runtime overrides now govern memory retention
        # uniformly with every other consumer of the setting.
        with override_settings(USER_MEMORY_TTL_DAYS=30):
            self.assertEqual(surreal_memory._memory_ttl_days(), 30)

    def test_ttl_days_clamped_at_settings_layer(self):
        # The clamp/tolerant-parse contract lives in core/settings.py and is
        # pinned in test_round8_config; the lane trusts the single owner.
        with override_settings(USER_MEMORY_TTL_DAYS=1):
            self.assertEqual(surreal_memory._memory_ttl_days(), 1)


class UserMemoryWriteTests(SimpleTestCase):
    def test_add_user_memory_is_idempotent_per_content(self):
        """Same user+text must produce the same deterministic record key (AUD-370)."""
        calls = []

        def fake_run(sql, params=None):
            calls.append((sql, params))
            return []

        with patch("extractor.surreal_db.run", side_effect=fake_run):
            surreal_memory.add_user_memory("user-1", "likes green tea", [0.1] * 768)
            surreal_memory.add_user_memory("user-1", "likes green tea", [0.1] * 768)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1]["mem_key"], calls[1][1]["mem_key"])
        self.assertIn("UPSERT", calls[0][0])
        # Expiry is computed on the server clock from the ttl_days param; a
        # client-clock expires_at param must never be sent (clock-skew class).
        self.assertIn("ttl_days", calls[0][1])
        self.assertNotIn("expires_at", calls[0][1])
        self.assertIn("time::now()", calls[0][0])

    def test_add_user_memory_different_text_different_key(self):
        keys = []

        def fake_run(sql, params=None):
            keys.append(params["mem_key"])
            return []

        with patch("extractor.surreal_db.run", side_effect=fake_run):
            surreal_memory.add_user_memory("user-1", "likes green tea", [0.1] * 768)
            surreal_memory.add_user_memory("user-1", "likes coffee", [0.1] * 768)

        self.assertNotEqual(keys[0], keys[1])

    def test_dedupe_seed_stabilizes_key_across_distillate_drift(self):
        """R11-T4: a redelivered memory task re-distills to different wording —
        keying on the delivery-stable seed must converge both writes onto one
        record, while distinct seeds still key apart."""
        keys = []

        def fake_run(sql, params=None):
            keys.append(params["mem_key"])
            return []

        with patch("extractor.surreal_db.run", side_effect=fake_run):
            surreal_memory.add_user_memory("user-1", "User prefers terse output", [0.1] * 768, dedupe_seed="be brief")
            surreal_memory.add_user_memory("user-1", "User wants concise answers", [0.1] * 768, dedupe_seed="be brief")
            surreal_memory.add_user_memory("user-1", "User prefers terse output", [0.1] * 768, dedupe_seed="be verbose")

        self.assertEqual(keys[0], keys[1], "same seed must key identically despite distillate drift")
        self.assertNotEqual(keys[0], keys[2], "distinct seeds must key apart")

    @patch("extractor.surreal_db.run")
    def test_upsert_clears_embedding_pending_marker(self, mock_run):
        """A fresh write carries a current-model vector, so the row is
        definitionally not pending: without the explicit clear, re-stating an
        adoption-cleared memory (same deterministic record id) would leave
        embedding_pending=true stale on a row that already has its vector."""
        surreal_memory.add_user_memory("user-1", "likes tea", [0.1] * 768)
        sql = mock_run.call_args[0][0]
        self.assertIn("embedding_pending = false", sql)

    @patch("extractor.surreal_db.execute_write_transaction", return_value=[])
    def test_upsert_routes_through_conflict_retrying_primitive(self, mock_txn):
        """Round-10: memory upserts must route through the conflict-retrying
        write primitive — the write is idempotent by deterministic key, so a
        bare run() converts engine write conflicts into spurious failures
        despite safe retryability (the mainline CI flake of the live pin was
        exactly this vocabulary gap)."""
        surreal_memory.add_user_memory("user-1", "likes tea", [0.1] * 768)
        mock_txn.assert_called_once()
        sql = mock_txn.call_args[0][0]
        self.assertIn("UPSERT", sql)

    @patch("extractor.surreal_db.execute_write_transaction", return_value=[])
    def test_clear_routes_through_conflict_retrying_primitive(self, mock_txn):
        """Round-10: the DELETE leg shares the vocabulary — idempotent writes
        retry conflicts rather than failing spuriously."""
        surreal_memory.clear_user_memories("user-1")
        mock_txn.assert_called_once()
        self.assertIn("DELETE FROM user_memories", mock_txn.call_args[0][0])

    @patch("extractor.surreal_db.run")
    def test_deterministic_idempotent_key(self, mock_run):
        # Round-21 VEC-F2: the write boundary validates dimension now — the
        # key-derivation pin must exercise it with a genuinely-shaped vector.
        surreal_memory.add_user_memory("user-1", "likes tea", [0.1, 0.2] + [0.0] * 766)
        sql, params = mock_run.call_args[0]
        expected_key = hashlib.sha256(b"user-1\x00likes tea").hexdigest()
        self.assertEqual(params["mem_key"], expected_key)
        self.assertIn("UPSERT", sql)
        self.assertIn("type::record('user_memories'", sql)
        self.assertNotIn("expires_at", params)
        self.assertEqual(params["ttl_days"], surreal_memory._memory_ttl_days())


class SearchUserMemoriesTests(SimpleTestCase):
    @patch("extractor.surreal_db.first_result", return_value=[{"memory_text": "m", "score": 0.1}])
    @patch("extractor.surreal_db.run")
    def test_knn_bounded_and_expiry_filtered(self, mock_run, _mock_first):
        results = surreal_memory.search_user_memories("user-1", [0.0] * 4, limit=100)
        sql = mock_run.call_args[0][0]
        self.assertIn("<|50,40|>", sql)  # knn_k clamped
        self.assertIn("expires_at > time::now()", sql)
        self.assertIn("embedding != NONE", sql)
        _, params = mock_run.call_args[0]
        self.assertEqual(params["user_id"], "user-1")
        self.assertEqual(params["limit"], 100)
        self.assertEqual(len(results), 1)

    @patch("extractor.surreal_db.first_result", return_value=[])
    @patch("extractor.surreal_db.run")
    def test_miss_returns_empty(self, _mock_run, _mock_first):
        self.assertEqual(surreal_memory.search_user_memories("u", []), [])


class UserMemoryQueryTests(SimpleTestCase):
    def test_count_user_memories_returns_n(self):
        with (
            patch("extractor.surreal_db.run", return_value=[]),
            patch("extractor.surreal_db.first_result", return_value=[{"n": 7}]),
        ):
            self.assertEqual(surreal_memory.count_user_memories("user-1"), 7)

    def test_count_user_memories_empty_result(self):
        with (
            patch("extractor.surreal_db.run", return_value=[]),
            patch("extractor.surreal_db.first_result", return_value=[]),
        ):
            self.assertEqual(surreal_memory.count_user_memories("user-1"), 0)

    @patch("extractor.surreal_db.first_result", return_value=[{"n": 3}])
    @patch("extractor.surreal_db.run")
    def test_count_filters_expired(self, mock_run, _mock_first):
        surreal_memory.count_user_memories("u1")
        sql = mock_run.call_args[0][0]
        self.assertIn("expires_at > time::now()", sql)

    @patch("extractor.surreal_db.check_surreal_error")
    @patch("extractor.surreal_db.run")
    def test_purge_expired_user_memories_counts_then_deletes(self, mock_run, _mock_check):
        # AUD-375 parity: count + delete run in one transaction via the shared
        # purge_expired_table helper, with NULL expires_at reaped as expired.
        mock_run.return_value = [{"result": [{"n": 3}]}]

        deleted = surreal_memory.purge_expired_user_memories()

        self.assertEqual(deleted, 3)
        self.assertEqual(mock_run.call_count, 1)
        sql = mock_run.call_args[0][0]
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("DELETE FROM user_memories", sql)
        self.assertIn("expires_at IS NONE", sql)

    def test_clear_user_memories_scopes_delete_to_user(self):
        with patch("extractor.surreal_db.run", return_value=[]) as mock_run:
            surreal_memory.clear_user_memories("user-42")
        sql, params = mock_run.call_args[0]
        self.assertIn("user_id = $user_id", sql)
        self.assertEqual(params["user_id"], "user-42")
