from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse


class DeploymentControllerViewTestCase(TestCase):
    """Verifies DeploymentControllerView behaviour under various roles and scaling options."""

    def setUp(self):
        # The deployment console caches GCP reads for ~60s; reset between tests.
        from extractor.views import view_deployment

        view_deployment._GCP_CONSOLE_CACHE.clear()
        self.admin = User.objects.create_superuser(username="depadmin", password="password123")
        self.staff = User.objects.create_user(username="depstaff", password="password123", is_staff=True)
        self.user = User.objects.create_user(username="depuser", password="password123")
        self.client.force_login(self.admin)

        # Class-wide mocks for deployment helpers
        self.patchers = [
            patch("extractor.views.DeploymentControllerView.test_func", return_value=True),
            patch("extractor.gcp.deployment.get_gcp_project_details"),
            patch("extractor.gcp.deployment.get_service_config"),
            patch("extractor.gcp.deployment.get_service_logs"),
            patch("extractor.gcp.deployment.update_service_scale"),
            patch("extractor.views.view_common.consume_distributed_rate_limit_slot", return_value=True),
        ]
        self.mocks = [p.start() for p in self.patchers]

        self.mocks[1].return_value = {"project_id": "test-project-123", "region": "us-central1"}
        self.mocks[2].return_value = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "autoscaling.knative.dev/minScale": "0",
                            "autoscaling.knative.dev/maxScale": "0",
                        }
                    }
                }
            }
        }
        self.mocks[3].return_value = []
        self.mocks[4].return_value = {"status": "success"}

    def tearDown(self):
        for p in self.patchers:
            p.stop()

    def test_anonymous_redirect(self):
        self.client.logout()
        # Temporarily stop the test_func override to test redirection
        self.patchers[0].stop()
        try:
            response = self.client.get(reverse("deployment_controller"))
            self.assertEqual(response.status_code, 302)
        finally:
            self.patchers[0].start()

    def test_non_staff_forbidden(self):
        self.client.force_login(self.user)
        # Temporarily stop the test_func override to test forbidden status
        self.patchers[0].stop()
        try:
            response = self.client.get(reverse("deployment_controller"), follow=True)
            self.assertRedirects(response, reverse("dashboard"))
            self.assertContains(response, "Access restricted to system administrators.")
        finally:
            self.patchers[0].start()

    def test_staff_get_renders_console_without_logs(self):
        # Staff pass the is_staff_or_admin gate but container logs can carry
        # document content — the panels stay empty and no log fetch runs.
        self.client.force_login(self.staff)
        self.mocks[3].return_value = [{"timestamp": "2026-06-20", "message": "secret", "severity": "INFO"}]
        self.patchers[0].stop()
        try:
            response = self.client.get(reverse("deployment_controller"))
        finally:
            self.patchers[0].start()

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["can_view_logs"])
        self.assertEqual(response.context["worker_logs"], [])
        self.assertEqual(response.context["web_logs"], [])
        self.mocks[3].assert_not_called()

    def test_staff_post_scaling_forbidden(self):
        self.client.force_login(self.staff)
        self.patchers[0].stop()
        try:
            response = self.client.post(reverse("deployment_controller"), {"mode": "hibernate"})
        finally:
            self.patchers[0].start()

        self.assertEqual(response.status_code, 403)
        self.mocks[4].assert_not_called()

    def test_get_dashboard_gcp_active(self):
        # Configure mocks specifically for this test
        self.mocks[2].side_effect = lambda service: {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "autoscaling.knative.dev/minScale": "1" if service == "korda-web" else "0",
                            "autoscaling.knative.dev/maxScale": "5" if service == "korda-web" else "3",
                        }
                    }
                }
            }
        }
        self.mocks[3].return_value = [{"timestamp": "2026-06-20", "message": "Log msg", "severity": "INFO"}]

        response = self.client.get(reverse("deployment_controller"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "test-project-123")
        self.assertContains(response, "us-central1")
        self.assertEqual(response.context["worker_min"], 0)
        self.assertEqual(response.context["worker_max"], 3)
        self.assertEqual(response.context["web_min"], 1)
        self.assertEqual(response.context["web_max"], 5)
        self.assertEqual(response.context["current_mode"], "on-demand")

    def test_get_dashboard_gcp_inactive_fallback(self):
        self.mocks[1].return_value = {"project_id": "fallback-project", "region": "asia-southeast1"}
        self.mocks[2].side_effect = Exception("GCP connection error")

        with self.assertLogs("extractor.views", level="WARNING") as log_capture:
            response = self.client.get(reverse("deployment_controller"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["worker_min"], 0)
        self.assertEqual(response.context["worker_max"], 5)
        self.assertEqual(response.context["web_min"], 1)
        self.assertEqual(response.context["web_max"], 5)
        self.assertEqual(response.context["current_mode"], "on-demand")
        self.assertTrue(any("Could not load korda-worker config from GCP" in message for message in log_capture.output))
        self.assertTrue(any("Could not load korda-web config from GCP" in message for message in log_capture.output))

    @override_settings(WORKER_SERVICE_NAME="")
    def test_get_invalid_worker_service_name_shows_defaults(self):
        # An empty/invalid WORKER_SERVICE_NAME must not let the sanitizer's
        # "korda-web" default pull the web service into the worker panel.
        response = self.client.get(reverse("deployment_controller"))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["gcp_active"])
        self.assertEqual(response.context["worker_min"], 0)
        self.assertEqual(response.context["worker_max"], 5)
        # Only the web service config/log fetches run; the worker panel keeps
        # its local defaults instead of displaying the web service's scaling.
        self.mocks[2].assert_called_once_with("korda-web")
        self.mocks[3].assert_called_once_with("korda-web", limit=50)

    @override_settings(WORKER_SERVICE_NAME="")
    def test_invalid_worker_name_warning_is_persistent(self):
        # Round-13 class pin: warnings that report persistent conditions must
        # carry the persistent tag — the misconfiguration explains the local
        # defaults for the whole page lifetime and outlives a 5s dismissal.
        response = self.client.get(reverse("deployment_controller"))
        self.assertEqual(response.status_code, 200)
        import re

        cards = re.findall(
            r'class="alert-card[^"]*"[^>]*>.*?worker scaling shows local defaults', response.content.decode(), re.DOTALL
        )
        self.assertTrue(cards, "expected the worker-name warning inside an alert card")
        self.assertIn("persistent", cards[0])

    def test_post_hibernate(self):
        response = self.client.post(reverse("deployment_controller"), {"mode": "hibernate"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[4].assert_called_once_with("korda-worker", 0, 1)

    def test_post_on_demand(self):
        response = self.client.post(reverse("deployment_controller"), {"mode": "on-demand"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[4].assert_called_once_with("korda-worker", 0, 5)

    def test_post_always_on(self):
        response = self.client.post(reverse("deployment_controller"), {"mode": "always-on"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[4].assert_called_once_with("korda-worker", 1, 5)

    def test_post_invalid(self):
        response = self.client.post(reverse("deployment_controller"), {"mode": "invalid-mode"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[4].assert_not_called()

    def test_post_rate_limited_skips_mutation(self):
        # A throttled scaling POST must never reach the Cloud Run control plane.
        self.mocks[5].return_value = False
        response = self.client.post(reverse("deployment_controller"), {"mode": "hibernate"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[4].assert_not_called()

    def test_post_invalid_mode_does_not_consume_rate_slot(self):
        # Validation failures reject before the slot check: a fat-fingered
        # operator must not burn their own mutation allowance on typos.
        self.mocks[5].reset_mock()
        response = self.client.post(reverse("deployment_controller"), {"mode": "not-a-mode"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[5].assert_not_called()

    def test_post_valid_mode_consumes_rate_slot(self):
        self.mocks[5].reset_mock()
        response = self.client.post(reverse("deployment_controller"), {"mode": "hibernate"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[5].assert_called_once()
        _args, kwargs = self.mocks[5].call_args
        self.assertEqual(kwargs.get("max_requests"), 5)
        self.assertIn("deployment_scale_ratelimit_", kwargs.get("surreal_key", ""))

    def test_post_scaling_permission_denied_shows_actionable_error(self):
        import httpx
        from django.contrib.messages import get_messages

        req = httpx.Request("PUT", "https://korda-worker-123.us-central1.run.app")
        resp = httpx.Response(403, request=req)
        self.mocks[4].side_effect = httpx.HTTPStatusError("Forbidden", request=req, response=resp)

        response = self.client.post(reverse("deployment_controller"), {"mode": "hibernate"})
        self.assertRedirects(response, reverse("deployment_controller"))
        texts = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("cannot modify Cloud Run scaling" in t for t in texts))
        self.assertFalse(any("try again later" in t for t in texts))
