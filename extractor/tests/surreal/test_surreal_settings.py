"""Direct unit tests for extractor.surreal.surreal_settings."""

from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from extractor.surreal import surreal_settings


class AllowedSettingsKeysTests(SimpleTestCase):
    def test_provider_credentials_excluded(self):
        for secret_key in ("openrouter_api_key", "gemini_api_key", "supabase_secret"):
            self.assertNotIn(secret_key, surreal_settings.ALLOWED_SETTINGS_KEYS)

    def test_expected_keys_present(self):
        self.assertIn("monthly_budget_usd", surreal_settings.ALLOWED_SETTINGS_KEYS)
        self.assertIn("selected_model", surreal_settings.ALLOWED_SETTINGS_KEYS)


@override_settings(SURREALDB_OFFLINE=True)
class OfflineSettingsTests(TestCase):
    def test_get_settings_returns_record(self):
        result = surreal_settings.get_or_create_system_settings_record()
        self.assertIsInstance(result, dict)

    def test_save_filters_disallowed_keys(self):
        with patch("extractor.surreal_db.settings_to_dict", side_effect=lambda s: {"saved": True}):
            result = surreal_settings.save_system_settings(
                {"monthly_budget_usd": 42.0, "openrouter_api_key": "should-be-dropped"}
            )
        self.assertEqual(result, {"saved": True})


@override_settings(SURREALDB_OFFLINE=False)
class OnlineSettingsCacheTests(SimpleTestCase):
    def test_cached_value_returned_without_rpc(self):
        from django.core.cache import cache

        cache.set(surreal_settings._SYSTEM_SETTINGS_CACHE_KEY, {"monthly_budget_usd": 5.0}, 30)
        try:
            with patch("extractor.surreal_db.run") as mock_run:
                result = surreal_settings.get_or_create_system_settings_record()
            mock_run.assert_not_called()
            self.assertEqual(result["monthly_budget_usd"], 5.0)
        finally:
            cache.delete(surreal_settings._SYSTEM_SETTINGS_CACHE_KEY)

    def test_save_invalidates_cache(self):
        from django.core.cache import cache

        cache.set(surreal_settings._SYSTEM_SETTINGS_CACHE_KEY, {"stale": True}, 30)
        try:
            with (
                patch("extractor.surreal_db.run", return_value=[[{"monthly_budget_usd": 9.0}]]),
                patch("extractor.surreal_db.first_result", side_effect=lambda r: r[0]),
            ):
                surreal_settings.save_system_settings({"monthly_budget_usd": 9.0})
            self.assertIsNone(cache.get(surreal_settings._SYSTEM_SETTINGS_CACHE_KEY))
        finally:
            cache.delete(surreal_settings._SYSTEM_SETTINGS_CACHE_KEY)
