"""Direct tests for extractor.views.view_admin (SaveSettingsView)."""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from extractor.llm.llm_routing import KNOWN_GEMINI_MODELS
from extractor.views import view_admin


class AllowedModelsTests(SimpleTestCase):
    def test_whitelist_contains_defaults_and_gemini_variants(self):
        allowed = view_admin.SaveSettingsView._allowed_models()
        self.assertIn("auto", allowed)
        self.assertIn("openrouter/free", allowed)
        self.assertIn("openrouter/auto", allowed)
        for model in KNOWN_GEMINI_MODELS:
            self.assertIn(model, allowed)
            self.assertIn(f"google/{model}", allowed)

    def test_whitelist_rejects_arbitrary_models(self):
        allowed = view_admin.SaveSettingsView._allowed_models()
        self.assertNotIn("gpt-4-turbo", allowed)
        self.assertNotIn("anthropic/claude-opus", allowed)
        self.assertNotIn("", allowed)


class InvalidCsrfOriginsTests(SimpleTestCase):
    def test_empty_and_valid_https_origins_accepted(self):
        validate = view_admin.SaveSettingsView._invalid_csrf_origins
        self.assertEqual(validate(""), [])
        self.assertEqual(validate("https://example.com"), [])
        self.assertEqual(validate("https://example.com:8443"), [])
        self.assertEqual(
            validate("https://a.com, https://b.com\nhttps://c.com:3000"),
            [],
        )

    def test_non_https_and_schemeless_origins_rejected(self):
        validate = view_admin.SaveSettingsView._invalid_csrf_origins
        self.assertEqual(validate("http://insecure.example.com"), ["http://insecure.example.com"])
        self.assertEqual(validate("example.com"), ["example.com"])
        self.assertEqual(validate("//example.com"), ["//example.com"])

    def test_origins_with_components_rejected(self):
        validate = view_admin.SaveSettingsView._invalid_csrf_origins
        bad = [
            "https://user:pass@example.com",
            "https://example.com/path",
            "https://example.com?q=1",
            "https://example.com#frag",
            "https:///missing-host",
        ]
        self.assertEqual(validate(", ".join(bad)), bad)

    def test_shared_service_wildcards_rejected(self):
        validate = view_admin.SaveSettingsView._invalid_csrf_origins
        self.assertEqual(
            validate("https://*.run.app"),
            ["https://*.run.app"],
        )
        self.assertEqual(
            validate("https://*.cloudflareaccess.com"),
            ["https://*.cloudflareaccess.com"],
        )


class SaveSettingsViewValidationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username="admin-settings", password="Password123!", email="admin@example.com"
        )
        self.client.force_login(self.user)

    def _post(self, **overrides):
        data = {
            "monthly_budget_usd": "20.00",
            "selected_model": "auto",
            "currency": "USD",
            "csrf_trusted_origins": "https://example.com",
        }
        data.update(overrides)
        return self.client.post(reverse("save_settings"), data)

    @patch("extractor.surreal_db.save_system_settings")
    def test_unknown_model_rejected_before_persist(self, mock_save):
        response = self._post(selected_model="gpt-4-turbo")
        self.assertEqual(response.status_code, 302)
        mock_save.assert_not_called()

    @patch("extractor.surreal_db.save_system_settings")
    def test_invalid_currency_rejected_before_persist(self, mock_save):
        response = self._post(currency="EUR")
        self.assertEqual(response.status_code, 302)
        mock_save.assert_not_called()

    @patch("extractor.surreal_db.save_system_settings")
    def test_budget_above_ceiling_rejected_before_persist(self, mock_save):
        response = self._post(monthly_budget_usd="100000.01")
        self.assertEqual(response.status_code, 302)
        mock_save.assert_not_called()

    @patch("extractor.surreal_db.save_system_settings")
    def test_non_numeric_budget_rejected_before_persist(self, mock_save):
        response = self._post(monthly_budget_usd="not-a-number")
        self.assertEqual(response.status_code, 302)
        mock_save.assert_not_called()

    @patch("extractor.surreal_db.save_system_settings")
    def test_valid_post_persists_float_budget_and_origins(self, mock_save):
        response = self._post(
            monthly_budget_usd="42.50",
            selected_model="auto",
            currency="IDR",
            csrf_trusted_origins="https://a.example.com\nhttps://b.example.com",
        )
        self.assertEqual(response.status_code, 302)
        mock_save.assert_called_once_with(
            {
                "monthly_budget_usd": 42.5,
                "selected_model": "auto",
                "currency": "IDR",
                "csrf_trusted_origins": "https://a.example.com\nhttps://b.example.com",
            }
        )

    def test_anonymous_user_redirected_to_login(self):
        self.client.logout()
        response = self.client.post(reverse("save_settings"), {"monthly_budget_usd": "5.00"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.url)
