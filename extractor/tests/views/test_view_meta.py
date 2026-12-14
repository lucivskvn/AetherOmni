"""Direct tests for extractor.views.view_meta liveness/release/sentry endpoints."""

from django.test import TestCase
from django.urls import reverse

from extractor.views import view_meta


class FaviconViewTests(TestCase):
    def test_favicon_returns_204_without_content(self):
        response = self.client.get(reverse("favicon"))
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["Content-Type"], "image/x-icon")

    def test_favicon_rejects_post(self):
        response = self.client.post(reverse("favicon"))
        self.assertEqual(response.status_code, 405)


class HealthzContractTests(TestCase):
    def test_healthz_stays_public_and_dependency_free(self):
        response = self.client.get(reverse("healthz"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_healthz_rejects_post(self):
        response = self.client.post(reverse("healthz"))
        self.assertEqual(response.status_code, 405)


class SentryDebugViewTests(TestCase):
    def test_anonymous_user_forbidden_when_debug_off(self):
        response = self.client.get(reverse("sentry_debug"))
        self.assertEqual(response.status_code, 403)

    def test_non_superuser_forbidden_when_debug_off(self):
        from django.contrib.auth.models import User

        user = User.objects.create_user(username="sentry_viewer", password="Password123!")
        self.client.force_login(user)
        response = self.client.get(reverse("sentry_debug"))
        self.assertEqual(response.status_code, 403)

    def test_superuser_triggers_verification_error(self):
        """The endpoint deliberately raises ZeroDivisionError for Sentry ingestion tests."""
        from django.contrib.auth.models import User

        user = User.objects.create_superuser(username="sentry_admin", password="Password123!")
        self.client.force_login(user)
        with self.assertRaises(ZeroDivisionError):
            self.client.get(reverse("sentry_debug"))

    def test_view_module_importable(self):
        self.assertTrue(callable(view_meta.sentry_debug_view))
        self.assertTrue(callable(view_meta.favicon_view))
