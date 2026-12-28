"""Direct tests for extractor.views.view_admin (SaveSettingsView)."""

import uuid
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from extractor.llm.llm_routing import KNOWN_GEMINI_MODELS
from extractor.models import SystemSettings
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


class SaveSettingsPersistenceTests(TestCase):
    """Real offline-persistence coverage for SaveSettingsView (no save mock)."""

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="persistadmin", email="persistadmin@example.com", password="password123"
        )
        self.client.force_login(self.user)

    def test_save_settings_view_post_success(self):
        response = self.client.post(
            reverse("save_settings"),
            {
                "monthly_budget_usd": "25.50",
                "selected_model": "auto",
                "csrf_trusted_origins": "https://my-good-domain.com, https://my-second-domain.com",
            },
        )
        self.assertEqual(response.status_code, 302)
        settings_refreshed = SystemSettings.get_or_create_settings()
        self.assertEqual(settings_refreshed.monthly_budget_usd, Decimal("25.50"))
        self.assertEqual(
            settings_refreshed.csrf_trusted_origins, "https://my-good-domain.com, https://my-second-domain.com"
        )

    def test_save_settings_view_post_invalid_budget(self):
        response = self.client.post(reverse("save_settings"), {"monthly_budget_usd": "-10.00"})
        self.assertEqual(response.status_code, 302)
        # Verify it didn't change to negative
        settings_refreshed = SystemSettings.get_or_create_settings()
        self.assertGreaterEqual(settings_refreshed.monthly_budget_usd, 0)


class SettingsViewRegressionTests(TestCase):
    def setUp(self):
        self.username = "test_user_hardening"
        self.email = "test_hardening@example.com"
        self.password = uuid.uuid4().hex
        self.user = User.objects.create_user(username=self.username, email=self.email, password=self.password)
        self.client.force_login(self.user)

    def test_system_settings_has_no_persisted_provider_credential(self):
        field_names = {field.name for field in SystemSettings._meta.get_fields()}
        self.assertNotIn("openrouter_api_key", field_names)
        settings_obj = SystemSettings.get_or_create_settings()
        self.assertFalse(hasattr(settings_obj, "openrouter_api_key"))
        self.assertFalse(hasattr(settings_obj, "openrouter_api_key_masked"))

    def test_save_settings_view_ignores_retired_provider_credential_field(self):
        """The settings endpoint accepts no persisted provider credentials."""
        # Global settings are restricted to superusers, not merely Django staff.
        self.user.is_staff = True
        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(
            reverse("save_settings"),
            {
                "monthly_budget_usd": "100.00",
                "selected_model": "auto",
                "openrouter_api_key": "a-retired-value",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(hasattr(SystemSettings.get_or_create_settings(), "openrouter_api_key"))

    def test_save_settings_csrf_origin_format_validation(self):
        """Verify SaveSettingsView rejects origins without http:// or https:// scheme."""
        user = User.objects.create_superuser(
            username="settings_admin", password="Password123!", email="admin@example.com"
        )
        self.client.force_login(user)
        # Invalid origin without scheme
        response = self.client.post(
            reverse("save_settings"),
            {
                "csrf_trusted_origins": "example.com, https://valid.com",
                "monthly_budget_usd": "20.00",
                "currency": "USD",
                "selected_model": "auto",
            },
        )
        self.assertEqual(response.status_code, 302)
        # Verify invalid origin was rejected and settings remain default
        settings_obj = SystemSettings.get_or_create_settings()
        self.assertNotEqual(settings_obj.csrf_trusted_origins, "example.com, https://valid.com")

        # Valid HTTPS origins (multiline and comma-separated)
        response = self.client.post(
            reverse("save_settings"),
            {
                "csrf_trusted_origins": "https://example.com, https://localhost:3000\nhttps://sub.domain.org",
                "monthly_budget_usd": "25.00",
                "currency": "USD",
                "selected_model": "auto",
            },
        )
        self.assertEqual(response.status_code, 302)
        settings_obj = SystemSettings.get_or_create_settings()
        self.assertEqual(
            settings_obj.csrf_trusted_origins,
            "https://example.com, https://localhost:3000\nhttps://sub.domain.org",
        )

    def test_save_settings_rejects_malformed_https_origins(self):
        user = User.objects.create_superuser(username="strict-settings-admin", password="Password123!")
        self.client.force_login(user)
        for origin in ("https:///missing-host", "https://example.com/path", "https://user@example.com"):
            response = self.client.post(
                reverse("save_settings"),
                {
                    "csrf_trusted_origins": origin,
                    "monthly_budget_usd": "20.00",
                    "currency": "USD",
                    "selected_model": "auto",
                },
            )
            self.assertEqual(response.status_code, 302)
            self.assertNotEqual(SystemSettings.get_or_create_settings().csrf_trusted_origins, origin)

    def test_save_settings_rejects_shared_service_wildcard_origins(self):
        """Shared-service wildcards are dropped by the middleware at read time;
        the settings form must reject them instead of persisting dead config."""
        user = User.objects.create_superuser(username="wildcard-settings-admin", password="Password123!")
        self.client.force_login(user)
        for origin in ("https://*.run.app", "https://*.cloudflareaccess.com", "https://*.a.run.app"):
            response = self.client.post(
                reverse("save_settings"),
                {
                    "csrf_trusted_origins": origin,
                    "monthly_budget_usd": "20.00",
                    "currency": "USD",
                    "selected_model": "auto",
                },
            )
            self.assertEqual(response.status_code, 302)
            self.assertNotEqual(SystemSettings.get_or_create_settings().csrf_trusted_origins, origin)

        # Custom-domain wildcards and exact team origins remain valid
        # (AUD-426 contract; only registerable shared-service wildcards drop).
        response = self.client.post(
            reverse("save_settings"),
            {
                "csrf_trusted_origins": "https://*.customer-example.com, https://team.cloudflareaccess.com",
                "monthly_budget_usd": "20.00",
                "currency": "USD",
                "selected_model": "auto",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            SystemSettings.get_or_create_settings().csrf_trusted_origins,
            "https://*.customer-example.com, https://team.cloudflareaccess.com",
        )

    def test_staff_user_cannot_change_global_settings(self):
        user = User.objects.create_user(username="settings-staff", password="Password123!", is_staff=True)
        self.client.force_login(user)
        response = self.client.post(reverse("save_settings"), {"monthly_budget_usd": "99.00"})
        self.assertEqual(response.status_code, 403)


class SettingsSurfaceGateTests(TestCase):
    """Round-16 APICON-F1: SaveSettingsView rejects every non-superuser save,
    so rendering the settings trigger/modal to staff was a dead-end editor —
    open, edit, submit, bare 403. The surface now gates on the same predicate
    the server enforces."""

    def test_staff_user_sees_no_settings_trigger(self):
        user = User.objects.create_user(username="staff-viewer", password="Password123!", is_staff=True)
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="settings-trigger-btn"')
        self.assertNotContains(response, 'id="settings-modal"')

    def test_superuser_sees_settings_trigger(self):
        user = User.objects.create_superuser(username="su-viewer", password="Password123!")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="settings-trigger-btn"')

    def test_staff_budget_banner_reads_administrator_copy_not_settings_link(self):
        # The billing-cap banner two-tiers its copy: the settings-link tier
        # must match exactly the population that can actually save settings —
        # a staff user reading 'adjust in Console Settings' was pointed at a
        # dead-end editor (and post-F1, a trigger whose modal no longer
        # exists). They now read the honest administrator-resolution copy.
        user = User.objects.create_user(username="staff-banner", password="Password123!", is_staff=True)
        self.client.force_login(user)
        with patch("extractor.views.view_dashboard.surreal_db.monthly_spend_snapshot") as snap:
            snap.return_value = type(
                "Snap",
                (),
                {"total_spent": 99.0, "complete": True, "cap": 10.0, "budget_exceeded": True},
            )()
            response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "error-settings-trigger")
        self.assertContains(response, "administrator adjusts the platform budget")
