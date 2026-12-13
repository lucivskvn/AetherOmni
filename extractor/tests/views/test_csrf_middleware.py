"""DynamicCsrfTrustedOriginsMiddleware tests split from test_views.py."""

from __future__ import annotations

import time
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.test import RequestFactory, TestCase

from extractor.models import SystemSettings


def _extras(request) -> tuple[str, ...]:
    return getattr(request, "_korda_csrf_trusted_origins", ())


class DynamicCsrfMiddlewareTestCase(TestCase):
    """Verifies per-request CSRF origin extras and DB-host admission."""

    def _middleware(self):
        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        return DynamicCsrfTrustedOriginsMiddleware(lambda req: None)

    def _clear_db_origins(self):
        settings_obj = SystemSettings.get_or_create_settings()
        settings_obj.csrf_trusted_origins = ""
        settings_obj.save()

    def test_dynamic_csrf_middleware_adds_origin(self):
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)

        try:
            factory = RequestFactory()
            request = factory.post(
                "/",
                HTTP_HOST="custom-tunnel-domain.example.com",
                HTTP_ORIGIN="https://custom-tunnel-domain.example.com",
            )

            with self.settings(
                DEBUG=True, ALLOWED_HOSTS=["custom-tunnel-domain.example.com", "localhost", "127.0.0.1"]
            ):
                self._middleware()(request)

                # Extras are stashed on the request; settings stay read-only.
                self.assertIn("https://custom-tunnel-domain.example.com", _extras(request))
                self.assertIn("http://custom-tunnel-domain.example.com", _extras(request))
                self.assertEqual(list(settings.CSRF_TRUSTED_ORIGINS), original_origins)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins

    def test_dynamic_csrf_middleware_database_origins(self):
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)

        try:
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = "https://db-configured-domain.com, http://another-db-domain.com"
            settings_obj.save()

            factory = RequestFactory()
            request = factory.post("/")

            # HTTPS database origins are trusted in production; legacy insecure
            # HTTP entries must not remain trusted merely because they predate
            # the admin-side HTTPS validation.
            with self.settings(DEBUG=False):
                self._middleware()(request)

                self.assertIn("https://db-configured-domain.com", _extras(request))
                self.assertNotIn("http://another-db-domain.com", _extras(request))
                self.assertEqual(list(settings.CSRF_TRUSTED_ORIGINS), original_origins)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            self._clear_db_origins()

    def test_dynamic_csrf_middleware_database_origins_parse_multiline_and_reject_malformed(self):
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)
        try:
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = (
                "https://first.example.com, https://second.example.com\n"
                "https://third.example.com\n"
                "https://user@bad.example.com\n"
                "https://path.example.com/bad"
            )
            settings_obj.save()

            request = RequestFactory().post("/")
            self._middleware()(request)

            for origin in (
                "https://first.example.com",
                "https://second.example.com",
                "https://third.example.com",
            ):
                self.assertIn(origin, _extras(request))
            self.assertNotIn("https://user@bad.example.com", _extras(request))
            self.assertNotIn("https://path.example.com/bad", _extras(request))
            self.assertEqual(list(settings.CSRF_TRUSTED_ORIGINS), original_origins)
        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            self._clear_db_origins()

    def test_dynamic_csrf_middleware_rejects_shared_service_wildcard_db_origins(self):
        """Registerable shared-suffix wildcards must be ignored even when persisted."""
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)
        original_hosts = list(settings.ALLOWED_HOSTS)
        try:
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = (
                "https://*.cloudflareaccess.com\n"
                "https://*.run.app\n"
                "https://team.cloudflareaccess.com\n"
                "https://service-abc.a.run.app"
            )
            settings_obj.save()

            request = RequestFactory().post("/")
            self._middleware()(request)

            # Wildcards over claimable shared suffixes are dropped entirely.
            self.assertNotIn("https://*.cloudflareaccess.com", _extras(request))
            self.assertNotIn("https://*.run.app", _extras(request))
            self.assertNotIn(".cloudflareaccess.com", settings.ALLOWED_HOSTS)
            # Exact deployment-owned hosts on the same suffixes stay trusted.
            self.assertIn("https://team.cloudflareaccess.com", _extras(request))
            self.assertIn("https://service-abc.a.run.app", _extras(request))
            self.assertEqual(list(settings.CSRF_TRUSTED_ORIGINS), original_origins)
            self.assertEqual(list(settings.ALLOWED_HOSTS), original_hosts)
        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings.ALLOWED_HOSTS = original_hosts
            self._clear_db_origins()

    def test_dynamic_csrf_middleware_db_hosts_admitted_without_settings_mutation(self):
        """DB-derived hosts resolve via get_host fallback; ALLOWED_HOSTS stays read-only."""
        original_hosts = list(settings.ALLOWED_HOSTS)
        try:
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = "https://temporary-domain.com"
            settings_obj.save()

            factory = RequestFactory()
            middleware = self._middleware()

            with self.settings(ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"]):
                host_request = factory.post("/", HTTP_HOST="temporary-domain.com")
                middleware(host_request)
                self.assertEqual(host_request.get_host(), "temporary-domain.com")
                self.assertNotIn("temporary-domain.com", settings.ALLOWED_HOSTS)

                # Removing the origin from settings must evict the host on the next reload.
                self._clear_db_origins()
                middleware._last_query_time = time.time() - 61.0
                gone_request = factory.post("/", HTTP_HOST="temporary-domain.com")
                middleware(gone_request)
                with self.assertRaises(DisallowedHost):
                    gone_request.get_host()
        finally:
            settings.ALLOWED_HOSTS = original_hosts
            self._clear_db_origins()

    def test_dynamic_csrf_middleware_adds_loopback_in_production(self):
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)

        try:
            factory = RequestFactory()
            # Port 9999 is absent from the static localhost origins, so trust
            # must come through the per-request extras stash.
            request = factory.post(
                "/",
                HTTP_HOST="127.0.0.1:9999",
                HTTP_ORIGIN="http://127.0.0.1:9999",
                HTTP_REFERER="http://127.0.0.1:9999/login/",
            )

            with self.settings(DEBUG=False, ALLOWED_HOSTS=["127.0.0.1", "testserver", "localhost"]):
                self._middleware()(request)

                # Loopback header origins are trusted for loopback request hosts
                # even in production; settings lists remain untouched.
                self.assertIn("http://127.0.0.1:9999", _extras(request))
                self.assertEqual(list(settings.CSRF_TRUSTED_ORIGINS), original_origins)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins

    def test_dynamic_csrf_middleware_ignores_loopback_origin_for_remote_host(self):
        # Remote clients must not be able to grow the trusted set by
        # presenting loopback Origin/Referer headers in production.
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)

        try:
            factory = RequestFactory()
            request = factory.post(
                "/",
                HTTP_HOST="app.example.com",
                HTTP_ORIGIN="http://127.0.0.1:9999",
                HTTP_REFERER="http://localhost:1234/login/",
            )

            with self.settings(DEBUG=False, ALLOWED_HOSTS=["app.example.com"]):
                self._middleware()(request)

                self.assertNotIn("http://127.0.0.1:9999", _extras(request))
                self.assertNotIn("http://localhost:1234", _extras(request))
                self.assertEqual(list(settings.CSRF_TRUSTED_ORIGINS), original_origins)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins

    def test_dynamic_csrf_middleware_db_cooldown(self):
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)
        try:
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = "https://initial-origin.com"
            settings_obj.save()

            factory = RequestFactory()
            request = factory.post("/")
            middleware = self._middleware()

            # First execution loads initial settings
            middleware(request)
            self.assertIn("https://initial-origin.com", _extras(request))

            # Update settings in DB
            settings_obj.csrf_trusted_origins = "https://initial-origin.com, https://updated-origin.com"
            settings_obj.save()

            # Second execution immediately after should NOT load because of 60s cooldown
            request2 = factory.post("/")
            middleware(request2)
            self.assertNotIn("https://updated-origin.com", _extras(request2))

            # Manually simulate time passing beyond cooldown
            middleware._last_query_time = time.time() - 61.0

            # Third execution should now reload and pick up the new origin
            request3 = factory.post("/")
            middleware(request3)
            self.assertIn("https://updated-origin.com", _extras(request3))
            self.assertEqual(list(settings.CSRF_TRUSTED_ORIGINS), original_origins)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            self._clear_db_origins()

    def test_dynamic_csrf_middleware_db_error_path(self):
        """Verify middleware gracefully handles database query errors without throwing exceptions."""
        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        factory = RequestFactory()
        request = factory.get("/")
        middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: "ok")

        with patch(
            "extractor.models.SystemSettings.get_or_create_settings",
            side_effect=__import__("django.db", fromlist=["OperationalError"]).OperationalError("DB unreachable"),
        ):
            response = middleware(request)
            self.assertEqual(response, "ok")

    def test_csrf_middleware_malformed_referer(self):
        """Verify KordaCsrfViewMiddleware handles malformed referer URLs without crashing."""
        from core.middleware import KordaCsrfViewMiddleware

        factory = RequestFactory()
        request = factory.post("/", HTTP_REFERER="http://[invalid-ipv6-host")
        csrf_mw = KordaCsrfViewMiddleware(lambda req: None)

        def dummy_view(req):
            return None

        # Should not raise exception
        csrf_mw.process_view(request, dummy_view, (), {})

    @patch("core.middleware.urllib.parse.urlparse", side_effect=ValueError("malformed origin"))
    @patch("core.middleware.logger")
    def test_origin_parse_failure_does_not_log_origin_or_error(self, logger, _parse):
        from core.middleware import _extract_host_from_origin

        self.assertIsNone(_extract_host_from_origin("https://secret.example.test"))
        logger.debug.assert_called_once_with("[Middleware] Could not parse host from origin")

    def test_is_safe_db_host_accepts_dns_wildcards_and_ip_literals(self):
        from core.middleware import _is_safe_db_host

        for host in (
            "example.com",
            "sub.example.com",
            ".example.com",
            "localhost",
            "127.0.0.1",
            "::1",
            "[::1]",
        ):
            with self.subTest(host=host):
                self.assertTrue(_is_safe_db_host(host))

    def test_is_safe_db_host_rejects_malformed_or_unsafe_hosts(self):
        from core.middleware import _is_safe_db_host

        for host in (
            "",
            "*",
            ".",
            "bad..example.com",
            "evil.example.com/path",
            "evil.example.com\\path",
            "-example.com",
            "example-.com",
            "exa_mple.com",
            "exämple.com",
            "[::1",
            "not:an:ip",
            "white space.example.com",
            "a" * 64 + ".example.com",
        ):
            with self.subTest(host=host):
                self.assertFalse(_is_safe_db_host(host))

    def test_csrf_middleware_is_loopback_variations(self):
        """Verify _is_loopback_origin handles empty, IPv6, and non-loopback inputs."""
        from core.middleware import _is_loopback_origin

        self.assertFalse(_is_loopback_origin(""))
        self.assertFalse(_is_loopback_origin("https://attacker.example.com"))
        self.assertTrue(_is_loopback_origin("localhost:8000"))
        self.assertTrue(_is_loopback_origin("127.0.0.1:8000"))
        self.assertTrue(_is_loopback_origin("http://[::1]:8000"))
