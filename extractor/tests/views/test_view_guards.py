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


class SingleFlightSlotTests(SimpleTestCase):
    """Round-10 token-ownership contract: the crash-backstop TTL means an
    expired slot can be reclaimed while the original work still finishes —
    release must compare ownership or a stale holder deletes the replacement
    owner's live slot, converting a bounded overlap into perpetual
    concurrency."""

    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.kv_cache_add", return_value=True)
    def test_production_acquire_returns_token(self, mock_add, _mock):
        with override_settings(DEBUG=False):
            token = view_guards.acquire_single_flight_slot(key="k", ttl_seconds=900)
        self.assertIsNotNone(token)
        # The token itself must be the persisted ownership value — anything
        # else cannot anchor the compare-delete release.
        self.assertEqual(mock_add.call_args.args[1], token)
        self.assertEqual(mock_add.call_args.kwargs.get("ttl_seconds"), 900)

    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.kv_cache_add", return_value=False)
    def test_production_busy_returns_none(self, _mock_add, _mock):
        with override_settings(DEBUG=False):
            self.assertIsNone(view_guards.acquire_single_flight_slot(key="k", ttl_seconds=900))

    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.kv_cache_add", side_effect=RuntimeError("backend down"))
    def test_production_backend_error_fails_closed(self, _mock_add, _mock):
        # Indeterminate backend must never open a paid-work duplication channel.
        with override_settings(DEBUG=False):
            self.assertIsNone(view_guards.acquire_single_flight_slot(key="k", ttl_seconds=900))

    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.kv_cache_delete_if_value")
    def test_production_release_is_compare_delete(self, mock_del, _mock):
        # THE discriminating pin: release must route through the ownership-
        # comparing primitive — an unconditional key delete is the round-10
        # stale-release race this redesign eliminates.
        with override_settings(DEBUG=False):
            view_guards.release_single_flight_slot(key="k", token="tok-stale")
        mock_del.assert_called_once_with("k", "tok-stale")

    @patch("extractor.views.view_guards.is_offline", return_value=False)
    @patch("extractor.surreal_db.kv_cache_delete_if_value")
    def test_production_release_without_token_is_noop(self, mock_del, _mock):
        with override_settings(DEBUG=False):
            view_guards.release_single_flight_slot(key="k", token=None)
        mock_del.assert_not_called()

    def test_offline_stale_owner_release_preserves_replacement(self):
        # Expired-slot reclamation simulation: owner A acquires, the slot is
        # overwritten by replacement owner B (the expired-reclaim path), then
        # A's late release fires. The replacement owner's slot must survive.
        from django.core.cache import cache

        with override_settings(DEBUG=True):
            cache.clear()
            token_a = view_guards.acquire_single_flight_slot(key="flight-x", ttl_seconds=900)
            self.assertIsNotNone(token_a)
            # Reclaim: the expired row is gone, owner B installs its own token.
            cache.delete("flight-x")
            token_b = view_guards.acquire_single_flight_slot(key="flight-x", ttl_seconds=900)
            self.assertIsNotNone(token_b)
            self.assertNotEqual(token_a, token_b)
            # Stale owner A releases — B's live slot must survive the compare.
            view_guards.release_single_flight_slot(key="flight-x", token=token_a)
            self.assertEqual(cache.get("flight-x"), token_b)
            # Genuine owner release frees the slot for immediate retry.
            view_guards.release_single_flight_slot(key="flight-x", token=token_b)
            self.assertIsNone(cache.get("flight-x"))

    def test_offline_busy_returns_none(self):
        from django.core.cache import cache

        with override_settings(DEBUG=True):
            cache.clear()
            first = view_guards.acquire_single_flight_slot(key="flight-y", ttl_seconds=900)
            self.assertIsNotNone(first)
            self.assertIsNone(view_guards.acquire_single_flight_slot(key="flight-y", ttl_seconds=900))

    def test_verdict_distinguishes_unreadable_from_cap_hit(self):
        # BILLING-F3: the fail-closed denial during a store outage decided the
        # same bare bool as a genuine cap hit, and callers rendered budget
        # copy for an infrastructure failure. The atomic verdict must carry
        # the cause — and a two-call split would race, so the pin also proves
        # the cause is decided inside one evaluation.
        from unittest.mock import patch as _patch

        from extractor.views import view_guards

        class _IncompleteSnapshot:
            complete = False
            budget_exceeded = False

        class _CapHitSnapshot:
            complete = True
            budget_exceeded = True

        user = self._gate_user()
        with (
            _patch("extractor.views.view_guards.is_offline", return_value=False),
            _patch("extractor.surreal_db.monthly_spend_snapshot", return_value=_IncompleteSnapshot()),
        ):
            verdict = view_guards.budget_gate_verdict(user)
        self.assertTrue(verdict.exceeded)
        self.assertTrue(verdict.unreadable)
        self.assertTrue(bool(verdict))

        with (
            _patch("extractor.views.view_guards.is_offline", return_value=False),
            _patch("extractor.surreal_db.monthly_spend_snapshot", return_value=_CapHitSnapshot()),
        ):
            verdict = view_guards.budget_gate_verdict(user)
        self.assertTrue(verdict.exceeded)
        self.assertFalse(verdict.unreadable)

    def test_is_budget_exceeded_compat_delegates_to_verdict(self):
        from unittest.mock import patch as _patch

        from extractor.views import view_guards

        class _OpenSnapshot:
            complete = True
            budget_exceeded = False

        with (
            _patch("extractor.views.view_guards.is_offline", return_value=False),
            _patch("extractor.surreal_db.monthly_spend_snapshot", return_value=_OpenSnapshot()),
        ):
            self.assertFalse(view_guards.is_budget_exceeded(self._gate_user()))

    def _gate_user(self):
        # SimpleTestCase forbids ORM access; the gate only inspects the
        # staff/admin flags, so a namespace user carries the shape.
        import types

        return types.SimpleNamespace(is_staff=False, is_superuser=False, is_authenticated=True)
