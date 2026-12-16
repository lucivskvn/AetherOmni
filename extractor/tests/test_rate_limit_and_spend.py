from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.test import RequestFactory, SimpleTestCase, override_settings

from extractor.surreal import surreal_documents
from extractor.views import view_common, view_exports, view_rag


class DistributedRateLimitAndSpendTestCase(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @override_settings(DEBUG=False, SURREALDB_OFFLINE=False)
    def test_production_rag_rate_limit_uses_surrealdb_not_locmem(self):
        request = self.factory.post("/rag-search/")
        request.user = MagicMock(id=42, is_authenticated=True, email="u@example.com")
        request.session = {}

        with patch("extractor.surreal_db.consume_rate_limit_slot_atomic", return_value=False) as mock_rl:
            resp = view_rag._enforce_rag_query_limits(request, view_common.get_request_actor_id(request), "rag")
        mock_rl.assert_called_once()
        self.assertIsNotNone(resp)
        self.assertEqual(resp.status_code, 429)

    @override_settings(DEBUG=False, SURREALDB_OFFLINE=False)
    def test_production_export_rate_limit_fails_closed_on_surreal_error(self):
        request = self.factory.get("/export/", REMOTE_ADDR="198.51.100.10")
        request.user = MagicMock(id=42, is_authenticated=True, email="u@example.com")
        request.session = {}

        with patch("extractor.surreal_db.consume_rate_limit_slot_pair_atomic", side_effect=RuntimeError("db down")):
            allowed = view_exports._consume_export_rate_limit(request)
        self.assertFalse(allowed)

    @override_settings(DEBUG=False, SURREALDB_OFFLINE=False)
    def test_production_export_rate_limit_uses_single_pair_transaction(self):
        request = self.factory.get("/export/", REMOTE_ADDR="198.51.100.11")
        request.user = MagicMock(id=43, is_authenticated=True, email="v@example.com")
        request.session = {}

        with patch("extractor.surreal_db.consume_rate_limit_slot_pair_atomic", return_value=True) as mock_rl:
            allowed = view_exports._consume_export_rate_limit(request)
        self.assertTrue(allowed)
        mock_rl.assert_called_once()
        kwargs = mock_rl.call_args.kwargs
        self.assertEqual(kwargs["max_requests1"], 1)
        self.assertEqual(kwargs["max_requests2"], 1)
        self.assertTrue(all("export:export_ratelimit_" in key for key in (kwargs["key1"], kwargs["key2"])))

    @override_settings(SURREALDB_OFFLINE=False)
    def test_get_user_total_spend_uses_aggregate_query(self):
        since = datetime(2026, 11, 1, tzinfo=UTC)
        with patch("extractor.surreal_db.run", return_value=[{"total": 4.25}]) as mock_run:
            total = surreal_documents.get_user_total_spend(user_id="user-123", since=since)

        self.assertEqual(total, Decimal("4.25"))
        sql_sent = mock_run.call_args[0][0]
        self.assertIn("math::sum(cost_usd)", sql_sent)
        self.assertNotIn("SELECT *", sql_sent)

    @override_settings(SURREALDB_OFFLINE=False)
    def test_get_user_total_spend_serializes_since_with_z_suffix(self):
        # SurrealDB datetime casts require RFC 3339; the param must carry the
        # Z suffix format_datetime emits, not a bare isoformat offset shape.
        since = datetime(2026, 11, 1, tzinfo=UTC)
        with patch("extractor.surreal_db.run", return_value=[{"total": 0}]) as mock_run:
            surreal_documents.get_user_total_spend(user_id="u", since=since)
        sent = mock_run.call_args[0][1]["since"]
        self.assertTrue(sent.endswith("Z"), sent)

    @override_settings(SURREALDB_OFFLINE=False)
    def test_get_user_total_spend_naive_since_does_not_emit_offsetless_string(self):
        # A naive datetime previously serialized via isoformat() without any
        # offset, which SurrealDB's type::datetime rejects with an ERR envelope
        # — taking down the live-spend budget leg. The shared format_datetime
        # contract treats naive as UTC and always emits the Z suffix.
        naive_since = datetime(2026, 11, 1, 0, 0, 0)
        with patch("extractor.surreal_db.run", return_value=[{"total": 0}]) as mock_run:
            surreal_documents.get_user_total_spend(user_id="u", since=naive_since)
        sent = mock_run.call_args[0][1]["since"]
        self.assertTrue(sent.endswith("Z"), sent)
