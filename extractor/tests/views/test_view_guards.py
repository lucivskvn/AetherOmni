"""Direct tests for extractor.views.view_guards request guards."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from extractor.views import view_guards


def _user(is_staff=False, is_superuser=False):
    return SimpleNamespace(is_staff=is_staff, is_superuser=is_superuser)


class IsBudgetExceededTests(SimpleTestCase):
    @patch("extractor.views.view_guards.is_offline", return_value=False)
    def test_staff_never_gated(self, _mock):
        self.assertFalse(view_guards.is_budget_exceeded(_user(is_staff=True)))
        self.assertFalse(view_guards.is_budget_exceeded(_user(is_superuser=True)))

    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.monthly_budget_evaluation")
    @patch("extractor.models.MonthlySpendLog")
    def test_zero_cap_halts_all_spend(self, mock_log, mock_eval, _mock_offline):
        # The cap resolves inside the atomic evaluation; a configured 0 halts
        # all spend before any total comparison.
        mock_log.total_for_month_detail.return_value = (0, True)
        mock_eval.return_value = SimpleNamespace(live_spent=Decimal("0"), deleted_spent=Decimal("0"), cap=Decimal("0"))
        self.assertTrue(view_guards.is_budget_exceeded(_user()))

    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.monthly_budget_evaluation")
    @patch("extractor.models.SystemSettings")
    @patch("extractor.models.MonthlySpendLog")
    def test_incomplete_spend_read_denies_in_production(self, mock_log, mock_settings, mock_eval, _mock_offline):
        # total_for_month_detail -> complete=False raises inside; fail-closed => True.
        mock_settings.get_or_create_settings.return_value.monthly_budget_usd = 100
        mock_log.total_for_month_detail.return_value = (0, False)
        mock_eval.return_value = SimpleNamespace(
            live_spent=Decimal("50"), deleted_spent=Decimal("10"), cap=Decimal("100")
        )
        self.assertTrue(view_guards.is_budget_exceeded(_user()))

    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.monthly_budget_evaluation")
    @patch("extractor.models.SystemSettings")
    @patch("extractor.models.MonthlySpendLog")
    def test_budget_exceeded_when_spend_meets_cap(self, mock_log, mock_settings, mock_eval, _mock_offline):
        mock_settings.get_or_create_settings.return_value.monthly_budget_usd = 100
        mock_log.total_for_month_detail.return_value = (50, True)  # 50 live + 10 deleted + 50 logged = 110 >= 100
        mock_eval.return_value = SimpleNamespace(
            live_spent=Decimal("50"), deleted_spent=Decimal("10"), cap=Decimal("100")
        )
        self.assertTrue(view_guards.is_budget_exceeded(_user()))

    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.monthly_budget_evaluation")
    @patch("extractor.models.SystemSettings")
    @patch("extractor.models.MonthlySpendLog")
    def test_evaluation_cap_is_authoritative_over_orm_settings(self, mock_log, mock_settings, mock_eval, _mock_offline):
        # The worker gate reads the cap inside the atomic evaluation; the
        # pre-check must compare against the same value, not the ORM mirror.
        mock_settings.get_or_create_settings.return_value.monthly_budget_usd = 1000
        mock_log.total_for_month_detail.return_value = (0, True)
        mock_eval.return_value = SimpleNamespace(
            live_spent=Decimal("50"), deleted_spent=Decimal("10"), cap=Decimal("50")
        )
        self.assertTrue(view_guards.is_budget_exceeded(_user()))

    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.monthly_budget_evaluation", side_effect=RuntimeError("surreal down"))
    @patch("extractor.models.SystemSettings")
    @patch("extractor.models.MonthlySpendLog")
    def test_evaluation_failure_denies_in_production(self, mock_log, _mock_settings, _mock_eval, _mock_offline):
        mock_log.total_for_month_detail.return_value = (0, True)
        self.assertTrue(view_guards.is_budget_exceeded(_user()))

    @patch("extractor.views.view_guards.is_offline", return_value=True)
    def test_evaluation_error_allows_offline(self, _mock):
        # Offline mode fails open for local-only requests.
        with patch("extractor.models.SystemSettings.get_or_create_settings", side_effect=RuntimeError("db")):
            self.assertFalse(view_guards.is_budget_exceeded(_user()))


class EnforceDistributedRateLimitTests(SimpleTestCase):
    @override_settings(DEBUG=False)
    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.consume_rate_limit_slot_atomic", return_value=True)
    def test_production_uses_surreal(self, mock_atomic, _mock_offline):
        self.assertTrue(
            view_guards.consume_distributed_rate_limit_slot(surreal_key="sk", cache_key="ck", max_requests=5)
        )
        mock_atomic.assert_called_once_with("sk", max_requests=5, window_seconds=60)

    @override_settings(DEBUG=False)
    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.consume_rate_limit_slot_atomic", side_effect=RuntimeError("down"))
    def test_production_surreal_error_denies(self, _mock_atomic, _mock_offline):
        self.assertFalse(
            view_guards.consume_distributed_rate_limit_slot(surreal_key="sk", cache_key="ck", max_requests=5)
        )

    @override_settings(DEBUG=True)
    @patch("django.core.cache.cache")
    def test_debug_uses_localaire_cache(self, mock_cache):
        mock_cache.add.return_value = True
        mock_cache.incr.return_value = 1
        self.assertTrue(
            view_guards.consume_distributed_rate_limit_slot(surreal_key="sk", cache_key="ck", max_requests=5)
        )
        mock_cache.add.assert_called_once_with("ck", 1, 60)

    @override_settings(DEBUG=True)
    @patch("django.core.cache.cache")
    def test_cache_incr_over_limit_denies(self, mock_cache):
        mock_cache.add.return_value = False
        mock_cache.incr.return_value = 99
        self.assertFalse(
            view_guards.consume_distributed_rate_limit_slot(surreal_key="sk", cache_key="ck", max_requests=5)
        )

    @override_settings(DEBUG=True)
    @patch("django.core.cache.cache")
    @patch("extractor.surreal_db.consume_rate_limit_slot_atomic", return_value=True)
    def test_cache_error_falls_back_to_surreal(self, mock_atomic, mock_cache):
        mock_cache.add.side_effect = RuntimeError("cache down")
        self.assertTrue(
            view_guards.consume_distributed_rate_limit_slot(surreal_key="sk", cache_key="ck", max_requests=5)
        )
        mock_atomic.assert_called_once()


class SafeMetadataSourceLinkTests(SimpleTestCase):
    def test_https_public_allowed(self):
        self.assertEqual(
            view_guards.safe_metadata_source_link("https://example.com/paper"),
            "https://example.com/paper",
        )

    def test_non_https_rejected(self):
        for bad in ("http://example.com", "javascript:alert(1)", "ftp://x", "", None, "notaurl"):
            self.assertEqual(view_guards.safe_metadata_source_link(bad), "", bad)

    def test_localhost_and_internal_rejected(self):
        for bad in (
            "https://localhost/x",
            "https://metadata.google.internal/latest",
            "https://svc.internal/x",
        ):
            self.assertEqual(view_guards.safe_metadata_source_link(bad), "", bad)

    def test_private_ip_literals_rejected(self):
        for bad in (
            "https://127.0.0.1/x",
            "https://10.0.0.5/x",
            "https://192.168.1.1/x",
            "https://169.254.169.254/latest",  # cloud metadata
            "https://[::1]/x",
        ):
            self.assertEqual(view_guards.safe_metadata_source_link(bad), "", bad)

    def test_shorthand_ip_normalization_rejected(self):
        # AUD-429: browsers resolve "127.1"/decimal/hex IP forms.
        for bad in ("https://127.1/x", "https://2130706433/x", "https://0x7f.1/x"):
            self.assertEqual(view_guards.safe_metadata_source_link(bad), "", bad)
