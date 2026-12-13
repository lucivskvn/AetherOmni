from unittest.mock import patch

from django.test import TestCase, override_settings

from extractor.tests.http_fixtures import ok_response
from extractor.utils import validate_url_scheme


class UrlSchemeValidationTestCase(TestCase):
    """Verifies URL scheme validation logic under different environments."""

    def test_url_scheme_debug_mode_https(self):
        # Under settings.DEBUG = True, https:// should validate successfully
        with self.settings(DEBUG=True):
            try:
                validate_url_scheme("https://example.com")
            except ValueError as exc:
                self.fail(f"validate_url_scheme raised ValueError unexpectedly: {exc}")

    def test_url_scheme_debug_mode_http(self):
        # Under settings.DEBUG = True, http:// should validate successfully
        with self.settings(DEBUG=True):
            try:
                validate_url_scheme("http://example.com")
            except ValueError as exc:
                self.fail(f"validate_url_scheme raised ValueError unexpectedly: {exc}")

    def test_url_scheme_production_mode_https(self):
        # Under settings.DEBUG = False, https:// should validate successfully
        with self.settings(DEBUG=False):
            try:
                validate_url_scheme("https://example.com")
            except ValueError as exc:
                self.fail(f"validate_url_scheme raised ValueError unexpectedly: {exc}")

    def test_url_scheme_production_mode_http(self):
        # Under settings.DEBUG = False, http:// is insecure and should raise ValueError
        with self.settings(DEBUG=False):
            with self.assertRaises(ValueError) as ctx:
                validate_url_scheme("http://example.com")
            self.assertEqual(str(ctx.exception), "Insecure URL scheme. Production environments require https.")

    def test_url_scheme_invalid_prefix(self):
        # Schemes other than http/https should raise ValueError in all modes
        with self.settings(DEBUG=True):
            with self.assertRaises(ValueError) as ctx:
                validate_url_scheme("ftp://example.com")
            self.assertEqual(str(ctx.exception), "Invalid URL scheme. Only http and https schemes are permitted.")

        with self.settings(DEBUG=False):
            with self.assertRaises(ValueError) as ctx:
                validate_url_scheme("ftp://example.com")
            self.assertEqual(str(ctx.exception), "Invalid URL scheme. Only http and https schemes are permitted.")


class BroadcastTopicTestCase(TestCase):
    """Realtime broadcast topics must be owner-scoped: the channel is public
    (anon key), so a shared topic would leak every tenant's document metadata."""

    @override_settings(SUPABASE_URL="https://example.supabase.co", SUPABASE_PUBLIC_KEY="anon-key")
    @patch("extractor.http_utils.request")
    def test_broadcast_topic_scoped_per_owner(self, mock_request):
        from extractor.utils import broadcast_status_change

        mock_request.return_value = ok_response()
        broadcast_status_change("doc-uuid-1", "COMPLETED", owner_id="owner-uuid-1")

        payload = mock_request.call_args.kwargs["json_body"]
        self.assertEqual(payload["messages"][0]["topic"], "document-updates:owner-uuid-1")
        # The channel is public: the payload must stay a content-free hint and
        # never carry doc UUIDs or owner identifiers to arbitrary subscribers.
        inner = payload["messages"][0]["payload"]
        self.assertNotIn("uuid", inner)
        self.assertNotIn("owner_id", inner)

    @override_settings(SUPABASE_URL="https://example.supabase.co", SUPABASE_PUBLIC_KEY="anon-key")
    @patch("extractor.http_utils.request")
    def test_broadcast_unowned_doc_uses_shared_topic(self, mock_request):
        from extractor.utils import broadcast_status_change

        mock_request.return_value = ok_response()
        broadcast_status_change("doc-uuid-2", "COMPLETED", owner_id=None)
        broadcast_status_change("doc-uuid-3", "COMPLETED", owner_id="   ")

        topics = [call.kwargs["json_body"]["messages"][0]["topic"] for call in mock_request.call_args_list]
        self.assertEqual(topics, ["document-updates:shared", "document-updates:shared"])
