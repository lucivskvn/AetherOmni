"""Unit tests for surreal_memory.py helpers."""

import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import SimpleTestCase

from extractor import surreal_memory


class MemoryTtlTests(SimpleTestCase):
    def test_ttl_days_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(surreal_memory._memory_ttl_days(), 180)

    def test_ttl_days_env_override(self):
        with patch.dict(os.environ, {"USER_MEMORY_TTL_DAYS": "30"}):
            self.assertEqual(surreal_memory._memory_ttl_days(), 30)

    def test_ttl_days_invalid_falls_back(self):
        with patch.dict(os.environ, {"USER_MEMORY_TTL_DAYS": "not-a-number"}):
            self.assertEqual(surreal_memory._memory_ttl_days(), 180)

    def test_ttl_days_clamped_to_minimum_one(self):
        with patch.dict(os.environ, {"USER_MEMORY_TTL_DAYS": "0"}):
            self.assertEqual(surreal_memory._memory_ttl_days(), 1)

    def test_expires_at_is_future_bounded_by_ttl(self):
        before = datetime.now(UTC)
        expires = surreal_memory._memory_expires_at()
        after = datetime.now(UTC)
        expected_min = before + timedelta(days=1)
        expected_max = after + timedelta(days=180)
        self.assertGreaterEqual(expires, expected_min)
        self.assertLessEqual(expires, expected_max)


class UserMemoryWriteTests(SimpleTestCase):
    def test_add_user_memory_is_idempotent_per_content(self):
        """Same user+text must produce the same deterministic record key (AUD-370)."""
        calls = []

        def fake_run(sql, params=None):
            calls.append((sql, params))
            return []

        with patch("extractor.surreal_db._run", side_effect=fake_run):
            surreal_memory.add_user_memory("user-1", "likes green tea", [0.1] * 768)
            surreal_memory.add_user_memory("user-1", "likes green tea", [0.1] * 768)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1]["mem_key"], calls[1][1]["mem_key"])
        self.assertIn("UPSERT", calls[0][0])
        self.assertIsInstance(calls[0][1]["expires_at"], datetime)

    def test_add_user_memory_different_text_different_key(self):
        keys = []

        def fake_run(sql, params=None):
            keys.append(params["mem_key"])
            return []

        with patch("extractor.surreal_db._run", side_effect=fake_run):
            surreal_memory.add_user_memory("user-1", "likes green tea", [0.1] * 768)
            surreal_memory.add_user_memory("user-1", "likes coffee", [0.1] * 768)

        self.assertNotEqual(keys[0], keys[1])


class UserMemoryQueryTests(SimpleTestCase):
    def test_count_user_memories_returns_n(self):
        with (
            patch("extractor.surreal_db._run", return_value=[]),
            patch("extractor.surreal_db._first_result", return_value=[{"n": 7}]),
        ):
            self.assertEqual(surreal_memory.count_user_memories("user-1"), 7)

    def test_count_user_memories_empty_result(self):
        with (
            patch("extractor.surreal_db._run", return_value=[]),
            patch("extractor.surreal_db._first_result", return_value=[]),
        ):
            self.assertEqual(surreal_memory.count_user_memories("user-1"), 0)

    def test_purge_expired_user_memories_counts_then_deletes(self):
        run_calls = []

        def fake_first(sql_result):
            return [{"n": 3}]

        def fake_run(sql, params=None):
            run_calls.append(sql)
            return []

        with (
            patch("extractor.surreal_db._run", side_effect=fake_run),
            patch("extractor.surreal_db._first_result", side_effect=fake_first),
        ):
            deleted = surreal_memory.purge_expired_user_memories()

        self.assertEqual(deleted, 3)
        self.assertEqual(len(run_calls), 2)
        self.assertIn("DELETE FROM user_memories", run_calls[1])

    def test_clear_user_memories_scopes_delete_to_user(self):
        with patch("extractor.surreal_db._run", return_value=[]) as mock_run:
            surreal_memory.clear_user_memories("user-42")
        sql, params = mock_run.call_args[0]
        self.assertIn("user_id = $user_id", sql)
        self.assertEqual(params["user_id"], "user-42")
