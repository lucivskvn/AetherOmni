"""DynamicCsrfTrustedOriginsMiddleware tests split from test_views.py."""

from __future__ import annotations

from unittest.mock import patch

from django.conf import settings
from django.test import RequestFactory, TestCase

from extractor.models import SystemSettings


class DynamicCsrfMiddlewareTestCase(TestCase):
    """Verifies that DynamicCsrfTrustedOriginsMiddleware correctly whitelists origins in DEBUG mode."""

    def setUp(self):
        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False

    def tearDown(self):
        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False

    def test_dynamic_csrf_middleware_adds_origin(self):
        # Backup the current CSRF_TRUSTED_ORIGINS
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)
        original_hosts = list(settings.ALLOWED_HOSTS)

        try:
            factory = RequestFactory()
            # Simulate a request from a custom domain
            request = factory.post(
                "/",
                HTTP_HOST="custom-tunnel-domain.example.com",
                HTTP_ORIGIN="https://custom-tunnel-domain.example.com",
            )

            # Ensure DEBUG is True and ALLOWED_HOSTS permits test domain
            with self.settings(
                DEBUG=True, ALLOWED_HOSTS=["custom-tunnel-domain.example.com", "localhost", "127.0.0.1"]
            ):
                # Call middleware
                from core.middleware import DynamicCsrfTrustedOriginsMiddleware

                middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
                middleware(request)

                # Check if the origin and host have been added to CSRF_TRUSTED_ORIGINS
                self.assertIn("https://custom-tunnel-domain.example.com", settings.CSRF_TRUSTED_ORIGINS)
                self.assertIn("http://custom-tunnel-domain.example.com", settings.CSRF_TRUSTED_ORIGINS)

        finally:
            # Restore original settings
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings.ALLOWED_HOSTS = original_hosts

    def test_dynamic_csrf_middleware_database_origins(self):
        # Backup the current CSRF_TRUSTED_ORIGINS
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)

        try:
            # Configure database trusted origins
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = "https://db-configured-domain.com, http://another-db-domain.com"
            settings_obj.save()

            factory = RequestFactory()
            request = factory.post("/")

            # Call middleware in production mode (DEBUG=False)
            with self.settings(DEBUG=False):
                from core.middleware import DynamicCsrfTrustedOriginsMiddleware

                middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
                middleware(request)

                # HTTPS database origins are trusted in production; legacy insecure
                # HTTP entries must not remain trusted merely because they predate
                # the admin-side HTTPS validation.
                self.assertIn("https://db-configured-domain.com", settings.CSRF_TRUSTED_ORIGINS)
                self.assertNotIn("http://another-db-domain.com", settings.CSRF_TRUSTED_ORIGINS)

        finally:
            # Restore original settings and clear database setting
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()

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

            from core.middleware import DynamicCsrfTrustedOriginsMiddleware

            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0
            middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
            middleware(RequestFactory().post("/"))

            for origin in (
                "https://first.example.com",
                "https://second.example.com",
                "https://third.example.com",
            ):
                self.assertIn(origin, settings.CSRF_TRUSTED_ORIGINS)
            self.assertNotIn("https://user@bad.example.com", settings.CSRF_TRUSTED_ORIGINS)
            self.assertNotIn("https://path.example.com/bad", settings.CSRF_TRUSTED_ORIGINS)
        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()
            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0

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

            from core.middleware import DynamicCsrfTrustedOriginsMiddleware

            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0
            middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
            middleware(RequestFactory().post("/"))

            # Wildcards over claimable shared suffixes are dropped entirely.
            self.assertNotIn("https://*.cloudflareaccess.com", settings.CSRF_TRUSTED_ORIGINS)
            self.assertNotIn("https://*.run.app", settings.CSRF_TRUSTED_ORIGINS)
            self.assertNotIn(".cloudflareaccess.com", settings.ALLOWED_HOSTS)
            # Exact deployment-owned hosts on the same suffixes stay trusted.
            self.assertIn("https://team.cloudflareaccess.com", settings.CSRF_TRUSTED_ORIGINS)
            self.assertIn("https://service-abc.a.run.app", settings.CSRF_TRUSTED_ORIGINS)
        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings.ALLOWED_HOSTS = original_hosts
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()
            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0

    def test_dynamic_csrf_middleware_allowed_hosts_reconciles_db_origins(self):
        """DB-configured origin hosts must leave ALLOWED_HOSTS once removed from settings."""
        original_hosts = list(settings.ALLOWED_HOSTS)
        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        try:
            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0
            DynamicCsrfTrustedOriginsMiddleware._db_allowed_hosts = set()

            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = "https://temporary-domain.com"
            settings_obj.save()

            factory = RequestFactory()
            middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
            middleware(factory.post("/"))
            self.assertIn("temporary-domain.com", settings.ALLOWED_HOSTS)

            # Removing the origin from settings must evict the host on the next reload.
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0
            import time

            DynamicCsrfTrustedOriginsMiddleware._last_query_time = time.time() - 61.0
            middleware(factory.post("/"))
            self.assertNotIn("temporary-domain.com", settings.ALLOWED_HOSTS)
        finally:
            settings.ALLOWED_HOSTS = original_hosts
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()
            DynamicCsrfTrustedOriginsMiddleware._db_allowed_hosts = set()

    def test_dynamic_csrf_middleware_adds_loopback_in_production(self):
        # Backup the current CSRF_TRUSTED_ORIGINS
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)

        try:
            factory = RequestFactory()
            # Simulate a request from localhost but with DEBUG=False
            request = factory.post(
                "/",
                HTTP_HOST="localhost:8080",
                HTTP_ORIGIN="http://localhost:8080",
                HTTP_REFERER="http://localhost:8080/login/",
            )

            with self.settings(DEBUG=False):
                from core.middleware import DynamicCsrfTrustedOriginsMiddleware

                middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
                middleware(request)

                # Check if the origin has been added to CSRF_TRUSTED_ORIGINS even in production
                self.assertIn("http://localhost:8080", settings.CSRF_TRUSTED_ORIGINS)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins

    def test_dynamic_csrf_middleware_ignores_loopback_origin_for_remote_host(self):
        # Remote clients must not be able to grow CSRF_TRUSTED_ORIGINS by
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
                from core.middleware import DynamicCsrfTrustedOriginsMiddleware

                middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
                middleware(request)

                self.assertNotIn("http://127.0.0.1:9999", settings.CSRF_TRUSTED_ORIGINS)
                self.assertNotIn("http://localhost:1234", settings.CSRF_TRUSTED_ORIGINS)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins

    def test_dynamic_csrf_middleware_db_cooldown(self):
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)
        try:
            from core.middleware import DynamicCsrfTrustedOriginsMiddleware

            # Force cache reset
            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0

            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = "https://initial-origin.com"
            settings_obj.save()

            factory = RequestFactory()
            request = factory.post("/")

            middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)

            # First execution loads initial settings
            middleware(request)
            self.assertIn("https://initial-origin.com", settings.CSRF_TRUSTED_ORIGINS)

            # Update settings in DB
            settings_obj.csrf_trusted_origins = "https://initial-origin.com, https://updated-origin.com"
            settings_obj.save()

            # Second execution immediately after should NOT load because of 60s cooldown
            middleware(request)
            self.assertNotIn("https://updated-origin.com", settings.CSRF_TRUSTED_ORIGINS)

            # Manually simulate time passing beyond cooldown
            import time

            DynamicCsrfTrustedOriginsMiddleware._last_query_time = time.time() - 61.0

            # Third execution should now reload and pick up the new origin
            middleware(request)
            self.assertIn("https://updated-origin.com", settings.CSRF_TRUSTED_ORIGINS)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()

    def test_dynamic_csrf_middleware_db_error_path(self):
        """Verify middleware gracefully handles database query errors without throwing exceptions."""
        from unittest.mock import patch

        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
        DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0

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
        """Verify _patched_process_view handles malformed referer URLs without crashing."""
        from django.middleware.csrf import CsrfViewMiddleware

        factory = RequestFactory()
        request = factory.post("/", HTTP_REFERER="http://[invalid-ipv6-host")
        csrf_mw = CsrfViewMiddleware(lambda req: None)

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
