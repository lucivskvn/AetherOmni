# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.

"""Round-13 auth-hardening pins: forwarded-port stripping, the caching OIDC
cert transport, and the secure-transport fail-closed guard."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

from django.test import SimpleTestCase


class ForwardedPortStripTests(SimpleTestCase):
    """Untrusted peers must not keep X-Forwarded-Port: USE_X_FORWARDED_PORT is
    enabled for the proxy chain, so the port header needs the same strip
    treatment its host/proto siblings already had."""

    def test_untrusted_peer_loses_forwarded_port(self):
        from core.middleware import TrustedProxyForwardedHeadersMiddleware

        request = MagicMock()
        request.META = {
            "REMOTE_ADDR": "203.0.113.9",
            "HTTP_X_FORWARDED_HOST": "evil.example",
            "HTTP_X_FORWARDED_PROTO": "https",
            "HTTP_X_FORWARDED_PORT": "1234",
        }
        middleware = TrustedProxyForwardedHeadersMiddleware(lambda r: r)
        middleware(request)
        self.assertNotIn("HTTP_X_FORWARDED_PORT", request.META)
        self.assertNotIn("HTTP_X_FORWARDED_HOST", request.META)
        self.assertNotIn("HTTP_X_FORWARDED_PROTO", request.META)

    def test_trusted_proxy_keeps_forwarded_port(self):
        from core.middleware import TrustedProxyForwardedHeadersMiddleware

        request = MagicMock()
        # 127.0.0.0/8 is in the default TRUSTED_PROXY_CIDRS.
        request.META = {"REMOTE_ADDR": "127.0.0.1", "HTTP_X_FORWARDED_PORT": "8443"}
        middleware = TrustedProxyForwardedHeadersMiddleware(lambda r: r)
        middleware(request)
        self.assertEqual(request.META.get("HTTP_X_FORWARDED_PORT"), "8443")


class CachingCertRequestTests(SimpleTestCase):
    """The OIDC cert transport must cache 200 GET responses within their
    max-age freshness (capped), never cache failures, and never let a cache
    internal failure break verification."""

    def _make_response(self, status=200, max_age=24000):
        response = MagicMock()
        response.status = status
        response.headers = {"cache-control": f"public, max-age={max_age}"}
        return response

    def test_second_get_serves_from_cache(self):
        from extractor.gcp.oidc import _CachingCertRequest

        delegate = MagicMock(return_value=self._make_response())
        caching = _CachingCertRequest(delegate)
        caching("https://www.googleapis.com/oauth2/v1/certs")
        caching("https://www.googleapis.com/oauth2/v1/certs")
        self.assertEqual(delegate.call_count, 1)

    def test_non_200_never_cached(self):
        from extractor.gcp.oidc import _CachingCertRequest

        delegate = MagicMock(return_value=self._make_response(status=503))
        caching = _CachingCertRequest(delegate)
        caching("https://x.example/certs")
        caching("https://x.example/certs")
        self.assertEqual(delegate.call_count, 2)

    def test_ttl_cap_bounds_freshness(self):
        from extractor.gcp.oidc import _CachingCertRequest

        delegate = MagicMock(return_value=self._make_response(max_age=999999))
        caching = _CachingCertRequest(delegate)
        caching("https://x.example/certs")
        with caching._lock:
            expiry = caching._cache["https://x.example/certs"][0]
        self.assertLessEqual(expiry - time.time(), 301)

    def test_missing_max_age_not_cached(self):
        from extractor.gcp.oidc import _CachingCertRequest

        response = MagicMock()
        response.status = 200
        response.headers = {"cache-control": "no-store"}
        delegate = MagicMock(return_value=response)
        caching = _CachingCertRequest(delegate)
        caching("https://x.example/certs")
        caching("https://x.example/certs")
        self.assertEqual(delegate.call_count, 2)


class SecureTransportGuardTests(SimpleTestCase):
    """The fail-closed guard: transport-security envs explicitly weakened on
    Cloud Run must refuse settings construction, exactly like DJANGO_DEBUG."""

    def _import_settings_subprocess(self, extra_env):
        import os
        import subprocess  # nosec B404 -- fixed interpreter/module args below
        import sys

        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "PYTHONPATH": os.getcwd(),
            "DJANGO_SECRET_KEY": "pin-key",
            "DATABASE_URL": "postgres://pin:pin@localhost/pin",
            "SUPABASE_DATABASE_URL": "postgres://pin:pin@localhost/pin",
            "SURREAL_USER": "pin",
            "SURREAL_PASS": "pin",
            "SURREAL_URL": "wss://db.example/rpc",
            # Round-20 MIDW-F3: the production fail-closed baseline now includes
            # the Supabase auth pair — the simulated Cloud Run boot must carry
            # them exactly as a real deploy does.
            "SUPABASE_URL": "https://pin.supabase.co",
            "SUPABASE_PUBLIC_KEY": "pin-anon-key",
            "K_SERVICE": "korda-web",
            **extra_env,
        }
        return subprocess.run(  # nosec B603 -- constant args, no shell
            [sys.executable, "-c", "import core.settings"],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

    def test_insecure_session_cookie_env_refused_on_cloud_run(self):
        result = self._import_settings_subprocess({"SESSION_COOKIE_SECURE": "false"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SESSION_COOKIE_SECURE", result.stderr)

    def test_insecure_ssl_redirect_env_refused_on_cloud_run(self):
        result = self._import_settings_subprocess({"SECURE_SSL_REDIRECT": "False"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SECURE_SSL_REDIRECT", result.stderr)

    def test_secure_defaults_boot_on_cloud_run(self):
        # Absent the explicit insecure override the managed runtime must boot
        # — the guard fires on operator action, not on the defaults.
        result = self._import_settings_subprocess({})
        self.assertEqual(result.returncode, 0, msg=result.stderr[-600:])
