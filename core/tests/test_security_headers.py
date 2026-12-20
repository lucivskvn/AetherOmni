from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from core.middleware import build_content_security_policy
from core.url_security import is_cloudflare_access_wildcard, is_shared_service_wildcard


class ContentSecurityPolicyTests(SimpleTestCase):
    def test_cloudflare_access_registerable_wildcard_detection(self):
        for value in (".cloudflareaccess.com", "*.cloudflareaccess.com", "https://*.cloudflareaccess.com"):
            self.assertTrue(is_cloudflare_access_wildcard(value))
        for value in ("team.cloudflareaccess.com", "https://team.cloudflareaccess.com", "example.com"):
            self.assertFalse(is_cloudflare_access_wildcard(value))

    def test_shared_service_wildcard_detection(self):
        for value in (
            "*.cloudflareaccess.com",
            ".cloudflareaccess.com",
            "https://*.cloudflareaccess.com",
            "*.run.app",
            ".run.app",
            "https://*.run.app",
            "https://*.a.run.app",
        ):
            self.assertTrue(is_shared_service_wildcard(value), value)
        for value in (
            "team.cloudflareaccess.com",
            "https://team.cloudflareaccess.com",
            "service-abc.a.run.app",
            "example.com",
            "https://*.example.com",
            "cloudflareaccess.com",
            "notcloudflareaccess.com",
        ):
            self.assertFalse(is_shared_service_wildcard(value), value)

    def test_policy_restricts_active_content_and_embedding(self):
        policy = build_content_security_policy(debug=False)

        self.assertIn("default-src 'self'", policy)
        self.assertIn("object-src 'none'", policy)
        self.assertIn("base-uri 'self'", policy)
        self.assertIn("form-action 'self'", policy)
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertIn("frame-src https://challenges.cloudflare.com", policy)
        self.assertIn("upgrade-insecure-requests", policy)
        connect_directive = next(d for d in policy.split("; ") if d.startswith("connect-src "))
        self.assertNotIn("https:", connect_directive.split()[1:])

    def test_script_src_excludes_public_cdn_host_sources(self):
        # unpkg/jsdelivr serve arbitrary attacker-published npm packages: as
        # script-src host-sources they would defeat strict-CSP against any
        # HTML-injection primitive. Lucide, Chart.js, and supabase-js are
        # vendored same-origin in static/vendor/ — only the inherently
        # vendor-hosted Turnstile loader remains.
        policy = build_content_security_policy(debug=False)

        script_directive = next(d for d in policy.split("; ") if d.startswith("script-src "))
        for cdn_host in ("unpkg.com", "cdnjs.cloudflare.com", "cdn.jsdelivr.net"):
            self.assertNotIn(cdn_host, script_directive)
        self.assertIn("https://challenges.cloudflare.com", script_directive)

    def test_img_and_media_src_carry_no_cross_origin_network_scheme(self):
        # Regression pin for the dead-allowance removal: no application code
        # path embeds remote media (the sanitizer strips img tags and signed
        # GCS URLs are navigation links outside CSP scope), so an https:
        # wildcard would exist solely as an exfiltration channel for injected
        # markup. data:/blob: remain because they are non-network schemes.
        policy = build_content_security_policy(debug=False)
        for name in ("img-src", "media-src"):
            directive = next(d for d in policy.split("; ") if d.startswith(name))
            self.assertNotIn("https:", directive.split())
            self.assertIn("'self'", directive.split())

    def test_script_src_drops_unsafe_inline_for_the_hashed_bootstrap(self):
        policy = build_content_security_policy(debug=False)

        script_directive = next(d for d in policy.split("; ") if d.startswith("script-src "))
        self.assertNotIn("'unsafe-inline'", script_directive)
        self.assertIn("'sha256-", script_directive)
        # style-src legitimately keeps unsafe-inline as the legacy fallback
        # for pre-CSP3 browsers only: the split directives below fully govern
        # modern browsers, which ignore the unsplit directive entirely once
        # either split directive is present.
        style_directive = next(d for d in policy.split("; ") if d.startswith("style-src "))
        self.assertIn("'unsafe-inline'", style_directive)

    def test_style_src_elem_and_attr_are_both_strict(self):
        policy = build_content_security_policy(debug=False)

        # Style elements are fully extracted into static stylesheets — the
        # inventory gate fails any template <style> block — so elements strict.
        elem_directive = next(d for d in policy.split("; ") if d.startswith("style-src-elem "))
        self.assertNotIn("'unsafe-inline'", elem_directive)
        # Fonts are vendored same-origin — the directive must be exactly
        # style-src-elem + 'self': substring assertions alone would pass a
        # wildcard (*) or schemeless host-source regression (CodeRabbit #533).
        self.assertEqual(elem_directive.split(), ["style-src-elem", "'self'"])
        # Attributes are fully migrated to classes and extracted rules — the
        # inventory gate fails any template style attribute and any JS
        # cssText/setAttribute('style') write — so the directive is 'none',
        # the strictest possible posture. Unsafe-hashes was rejected: it
        # requires enumerating every attribute value's hash, and the
        # churn-rate of display-toggle attributes makes that catalog fictional.
        # Dynamic styling survives through property-level CSSOM (el.style.x),
        # which the CSP3 spec explicitly exempts from inline checks.
        attr_directive = next(d for d in policy.split("; ") if d.startswith("style-src-attr "))
        self.assertIn("'none'", attr_directive)
        self.assertNotIn("'unsafe-inline'", attr_directive)

    def test_font_src_is_strictly_same_origin(self):
        # Regression pin for the font self-hosting migration: every woff2 is
        # vendored under static/vendor/fonts/, so font-src needs no third-party
        # host-source. Removal of fonts.gstatic.com means a visitor's browser
        # never discloses their IP to Google for font delivery; data: is
        # unused by any application asset (verified by inventory) and dropped.
        policy = build_content_security_policy(debug=False)
        font_directive = next(d for d in policy.split("; ") if d.startswith("font-src "))
        self.assertEqual(font_directive.split(), ["font-src", "'self'"])
        # Defence in depth across the whole policy: neither font host may
        # survive in ANY directive — a stray reintroduction in style-src or
        # the legacy fallback would re-couple rendering to Google.
        self.assertNotIn("fonts.googleapis.com", policy)
        self.assertNotIn("fonts.gstatic.com", policy)

    def test_script_src_hash_matches_the_template_bootstrap_bytes(self):
        import base64
        import hashlib
        from pathlib import Path

        from django.conf import settings

        from scripts.checks.verify_templates_and_assets import iter_inline_script_blocks

        template = (Path(settings.BASE_DIR) / "extractor" / "templates" / "extractor" / "base.html").read_text(
            encoding="utf-8"
        )
        # Single extraction implementation shared with the inventory gate: the
        # linear scanner cannot silently diverge from what the gate counts.
        blocks = list(iter_inline_script_blocks(template))
        self.assertEqual(len(blocks), 1)
        digest = "sha256-" + base64.b64encode(hashlib.sha256(blocks[0].encode("utf-8")).digest()).decode()
        policy = build_content_security_policy(debug=False)
        self.assertIn(f"'{digest}'", policy)

    def test_policy_derives_supabase_realtime_origin(self):
        policy = build_content_security_policy("https://tenant.supabase.co/path", debug=True)

        self.assertIn("https://tenant.supabase.co", policy)
        self.assertIn("wss://tenant.supabase.co", policy)
        self.assertNotIn("upgrade-insecure-requests", policy)

    def test_policy_does_not_allow_insecure_websockets(self):
        policy = build_content_security_policy("http://localhost:54321", debug=True)

        self.assertIn("http://localhost:54321", policy)
        plaintext_ws_scheme = "ws://"  # nosemgrep: javascript.lang.security.detect-insecure-websocket.detect-insecure-websocket -- Test fixture asserts plaintext websocket schemes are absent; no socket is opened.
        self.assertNotIn(plaintext_ws_scheme, policy)
        self.assertNotIn("wss://", policy)

    @override_settings(SUPABASE_URL="https://tenant.supabase.co")
    def test_response_includes_content_security_policy(self):
        response = self.client.get("/livez")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Content-Security-Policy", response)
        self.assertIn("default-src 'self'", response["Content-Security-Policy"])

    def test_policy_telemeters_violations_to_the_same_origin_endpoint(self):
        """Strict enforcement without telemetry is silent breakage: both report
        shapes must target the ingestion endpoint so violations surface."""
        policy = build_content_security_policy(debug=False)

        self.assertIn("report-uri /csp-report/", policy)
        self.assertIn("report-to csp-endpoint", policy)

    def test_response_includes_reporting_endpoints_header(self):
        response = self.client.get("/livez")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Reporting-Endpoints"], 'csp-endpoint="/csp-report/"')


class BaselineSecurityHeaderTests(SimpleTestCase):
    def test_permissions_policy_scopes_down_powerful_features(self):
        from core.middleware import ContentSecurityPolicyMiddleware

        middleware = ContentSecurityPolicyMiddleware(lambda req: HttpResponse("ok"))
        response = middleware(RequestFactory().get("/"))

        policy = response.headers["Permissions-Policy"]
        for feature in ("camera", "microphone", "geolocation", "payment", "usb"):
            self.assertIn(f"{feature}=()", policy)

    def test_cross_origin_opener_policy_is_same_origin(self):
        # OAuth/recovery are full-page redirects, so no opener relationship is
        # ever legitimate — anything weaker than same-origin leaves the
        # reverse-tabnabbing surface open for cross-origin window references.
        from core.middleware import ContentSecurityPolicyMiddleware

        middleware = ContentSecurityPolicyMiddleware(lambda req: HttpResponse("ok"))
        response = middleware(RequestFactory().get("/"))

        self.assertEqual(response.headers["Cross-Origin-Opener-Policy"], "same-origin")
