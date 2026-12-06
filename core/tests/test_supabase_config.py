from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from core.settings import _validated_supabase_url


class SupabaseUrlValidationTests(SimpleTestCase):
    def test_blank_url_remains_optional(self):
        self.assertEqual(_validated_supabase_url("  ", debug=False), "")

    def test_production_requires_https_origin(self):
        self.assertEqual(
            _validated_supabase_url(" https://tenant.supabase.co ", debug=False),
            "https://tenant.supabase.co",
        )
        with self.assertRaises(ImproperlyConfigured):
            _validated_supabase_url("http://tenant.supabase.co", debug=False)

    def test_malformed_or_non_http_origins_fail_closed(self):
        for raw_url in ("javascript:alert(1)", "https://", "ftp://example.test"):
            with self.subTest(raw_url=raw_url), self.assertRaises(ImproperlyConfigured):
                _validated_supabase_url(raw_url, debug=True)

    def test_debug_allows_local_self_hosted_http(self):
        self.assertEqual(_validated_supabase_url("http://localhost:54321", debug=True), "http://localhost:54321")
