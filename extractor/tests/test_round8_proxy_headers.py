"""Round-8 audit pins (L6): X-Forwarded-Host/X-Forwarded-Proto must be honored
only when the direct peer falls inside TRUSTED_PROXY_CIDRS — the same trust
boundary get_client_ip already enforces for X-Forwarded-For."""

from django.conf import settings
from django.test import RequestFactory, SimpleTestCase

from core.middleware import TrustedProxyForwardedHeadersMiddleware

DEFAULT_CIDRS = "127.0.0.0/8|::1/128"
CLOUD_RUN_CIDRS = "169.254.0.0/16"


class TrustedProxyForwardedHeadersMiddlewareTests(SimpleTestCase):
    def _run_middleware(self, remote_addr, cidrs=DEFAULT_CIDRS, **headers):
        request = RequestFactory().post("/", REMOTE_ADDR=remote_addr, **headers)
        with self.settings(TRUSTED_PROXY_CIDRS=cidrs):
            TrustedProxyForwardedHeadersMiddleware(lambda req: None)(request)
        return request

    def test_untrusted_peer_forwarded_headers_are_stripped(self):
        request = self._run_middleware(
            "203.0.113.10",
            HTTP_X_FORWARDED_HOST="evil.example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertNotIn("HTTP_X_FORWARDED_HOST", request.META)
        self.assertNotIn("HTTP_X_FORWARDED_PROTO", request.META)

    def test_trusted_loopback_peer_forwarded_headers_survive(self):
        request = self._run_middleware(
            "127.0.0.1",
            HTTP_X_FORWARDED_HOST="tunnel.example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(request.META["HTTP_X_FORWARDED_HOST"], "tunnel.example.com")
        self.assertEqual(request.META["HTTP_X_FORWARDED_PROTO"], "https")

    def test_cloud_run_frontend_peer_forwarded_headers_survive(self):
        request = self._run_middleware(
            "169.254.8.129",
            cidrs=CLOUD_RUN_CIDRS,
            HTTP_X_FORWARDED_HOST="svc.example.run.app",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(request.META["HTTP_X_FORWARDED_HOST"], "svc.example.run.app")

    def test_rfc1918_peer_without_cidr_coverage_is_stripped(self):
        # RFC1918 membership alone is not trust: a direct client on the same
        # private network must not forge host/scheme unless its CIDR is
        # explicitly configured.
        request = self._run_middleware(
            "10.0.0.5",
            cidrs=CLOUD_RUN_CIDRS,
            HTTP_X_FORWARDED_HOST="evil.example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertNotIn("HTTP_X_FORWARDED_HOST", request.META)
        self.assertNotIn("HTTP_X_FORWARDED_PROTO", request.META)

    def test_unparseable_remote_addr_fails_closed(self):
        request = self._run_middleware(
            "",
            HTTP_X_FORWARDED_HOST="evil.example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertNotIn("HTTP_X_FORWARDED_HOST", request.META)
        self.assertNotIn("HTTP_X_FORWARDED_PROTO", request.META)

    def test_request_without_forwarded_headers_passes_through(self):
        request = self._run_middleware("203.0.113.10")
        self.assertNotIn("HTTP_X_FORWARDED_HOST", request.META)

    def test_untrusted_peer_get_host_ignores_forwarded_host(self):
        with self.settings(ALLOWED_HOSTS=["real.example.com", "evil.example.com"], USE_X_FORWARDED_HOST=True):
            request = self._run_middleware(
                "203.0.113.10",
                HTTP_HOST="real.example.com",
                HTTP_X_FORWARDED_HOST="evil.example.com",
            )
            self.assertEqual(request.get_host(), "real.example.com")

    def test_trusted_peer_get_host_uses_forwarded_host(self):
        with self.settings(ALLOWED_HOSTS=["real.example.com", "evil.example.com"], USE_X_FORWARDED_HOST=True):
            request = self._run_middleware(
                "127.0.0.1",
                HTTP_HOST="real.example.com",
                HTTP_X_FORWARDED_HOST="evil.example.com",
            )
            self.assertEqual(request.get_host(), "evil.example.com")

    def test_untrusted_peer_is_secure_ignores_forwarded_proto(self):
        with self.settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")):
            request = self._run_middleware("203.0.113.10", HTTP_X_FORWARDED_PROTO="https")
            self.assertFalse(request.is_secure())

    def test_trusted_peer_is_secure_uses_forwarded_proto(self):
        with self.settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")):
            request = self._run_middleware("127.0.0.1", HTTP_X_FORWARDED_PROTO="https")
            self.assertTrue(request.is_secure())

    def test_middleware_is_registered_first_in_chain(self):
        self.assertEqual(settings.MIDDLEWARE[0], "core.middleware.TrustedProxyForwardedHeadersMiddleware")
        self.assertLess(
            settings.MIDDLEWARE.index("core.middleware.TrustedProxyForwardedHeadersMiddleware"),
            settings.MIDDLEWARE.index("django.middleware.security.SecurityMiddleware"),
        )
