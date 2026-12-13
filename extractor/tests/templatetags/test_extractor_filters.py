import os
from unittest.mock import patch

from django.test import TestCase


class TemplateFiltersTestCase(TestCase):
    """Verifies custom template filters."""

    def test_pct_of_total_success(self):
        from extractor.templatetags.extractor_filters import pct_of_total

        self.assertEqual(pct_of_total(30, 100), 30)
        self.assertEqual(pct_of_total(0, 100), 0)
        self.assertEqual(pct_of_total(50, 0), 100)
        self.assertEqual(pct_of_total(None, None), 100)
        self.assertEqual(pct_of_total("invalid", "total"), 0)

    def test_format_compact_tokens(self):
        from extractor.templatetags.extractor_filters import format_compact_tokens

        self.assertEqual(format_compact_tokens(1500000), "1.5M")
        self.assertEqual(format_compact_tokens(45200), "45.2K")
        self.assertEqual(format_compact_tokens(350), "350")
        self.assertEqual(format_compact_tokens(-5000), "-5.0K")
        self.assertEqual(format_compact_tokens(-1500000), "-1.5M")
        self.assertEqual(format_compact_tokens(None), "0")
        self.assertEqual(format_compact_tokens("invalid"), "0")

    def test_normalize_language(self):
        from extractor.templatetags.extractor_filters import normalize_language

        self.assertEqual(normalize_language("ar"), "Arabic")
        self.assertEqual(normalize_language("id"), "Indonesian")
        self.assertEqual(normalize_language("bahasa"), "Indonesian")
        self.assertEqual(normalize_language("english"), "English")
        self.assertEqual(normalize_language("Unknown"), "Unknown")
        self.assertEqual(normalize_language("xyz"), "Xyz")
        self.assertEqual(normalize_language(""), "Unknown")
        self.assertEqual(normalize_language(None), "Unknown")

    @patch("time.time")
    def test_cache_bust_fallback_time(self, mock_time):
        from extractor.templatetags import extractor_filters

        extractor_filters._CACHE_BUST_VAL = None
        mock_time.return_value = 123456789

        with patch.dict(os.environ, {}, clear=True), self.settings(BASE_DIR="/nonexistent-dir-for-cache-bust-test"):
            # Test empty URLs
            self.assertEqual(extractor_filters.cache_bust(""), "")
            self.assertEqual(extractor_filters.cache_bust(None), "")

            # Test path without query param
            res = extractor_filters.cache_bust("/static/css/main.css")
            self.assertEqual(res, "/static/css/main.css?v=123456789")

            # Test path with existing query param
            res_with_q = extractor_filters.cache_bust("/static/css/main.css?theme=dark")
            self.assertEqual(res_with_q, "/static/css/main.css?theme=dark&v=123456789")

            # Test path with existing v= query param to verify replacement without duplicate &v=
            res_with_v = extractor_filters.cache_bust("/static/css/main.css?v=1.0.0")
            self.assertEqual(res_with_v, "/static/css/main.css?v=123456789")

        # Clean up
        extractor_filters._CACHE_BUST_VAL = None

    @patch.dict(os.environ, {"RELEASE_VERSION": "v1.2.3_test"})
    def test_cache_bust_release_version(self):
        from extractor.templatetags import extractor_filters

        extractor_filters._CACHE_BUST_VAL = None

        # Test path without query param (v prefix stripped cleanly)
        res = extractor_filters.cache_bust("/static/js/app.js")
        self.assertEqual(res, "/static/js/app.js?v=1.2.3_test")

        # Test path with existing query param
        res_with_q = extractor_filters.cache_bust("/static/js/app.js?debug=true")
        self.assertEqual(res_with_q, "/static/js/app.js?debug=true&v=1.2.3_test")

        # Clean up
        extractor_filters._CACHE_BUST_VAL = None


# AdminTestCase removed since DocumentChunk model has been retired.
