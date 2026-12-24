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
        topic = payload["messages"][0]["topic"]
        # Round-11 F1: topics must be opaque keyed digests — the raw owner
        # subject-UUID in the topic name let any anon-key holder who learned
        # an identity subscribe to that victim's activity-timing channel.
        self.assertTrue(topic.startswith("document-updates:o-"), topic)
        self.assertNotIn("owner-uuid-1", topic)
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

    def test_owner_topic_derivation_is_stable_distinct_and_keyed(self):
        from extractor.utils import realtime_owner_topic

        first = realtime_owner_topic("owner-uuid-1")
        # Stability across calls is a hard requirement: clients subscribe by
        # the template-injected token and must land on the publisher's topic.
        self.assertEqual(first, realtime_owner_topic("owner-uuid-1"))
        # Distinct owners must never collide onto one timing channel.
        self.assertNotEqual(first, realtime_owner_topic("owner-uuid-2"))
        self.assertTrue(first.startswith("o-"))
        # Unsalted digests would be recomputable by anyone holding the UUID —
        # the token must not be a plain hash of the identity.
        import hashlib

        self.assertNotIn(hashlib.sha256(b"owner-uuid-1").hexdigest()[:32], first)
        # Empty inputs collapse to the shared public-corpus token.
        self.assertEqual(realtime_owner_topic(None), "shared")
        self.assertEqual(realtime_owner_topic("   "), "shared")


class ParseDatetimeTestCase(TestCase):
    """Verifies robustness of parse_datetime utility function to prevent regressions."""

    def test_parse_datetime_iso_string(self):
        from datetime import datetime

        from django.utils import timezone

        from extractor.utils import parse_datetime

        val = "2026-07-13T10:00:00Z"
        parsed = parse_datetime(val)
        self.assertIsInstance(parsed, datetime)
        self.assertEqual(parsed.year, 2026)
        self.assertEqual(parsed.month, 7)
        self.assertEqual(parsed.day, 13)
        self.assertEqual(parsed.hour, 10)
        self.assertEqual(parsed.tzinfo, timezone.UTC)

    def test_parse_datetime_naive_object_is_normalized_to_utc(self):
        from datetime import datetime

        from extractor.utils import parse_datetime

        # Naive datetime objects must not pass through unnormalized — every
        # string path forces UTC, and mixed naive/aware comparisons downstream
        # (dashboard sort keys, projection epoch sentinels) raise TypeError.
        naive = datetime(2026, 11, 1, 12, 0, 0)
        result = parse_datetime(naive)
        self.assertIsNotNone(result.tzinfo)
        self.assertEqual(result.replace(tzinfo=None), naive)

    def test_parse_datetime_aware_object_passes_through(self):
        from datetime import UTC, datetime

        from extractor.utils import parse_datetime

        aware = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)
        self.assertIs(parse_datetime(aware), aware)

    def test_parse_datetime_fallback_on_invalid(self):
        from extractor.utils import parse_datetime

        # Malformed or missing input must surface as None, not "now" —
        # callers choose their own fallback so corrupt timestamps cannot be
        # silently attributed to the current time.
        self.assertIsNone(parse_datetime("invalid-date-format-string"))
        self.assertIsNone(parse_datetime(None))

    def test_parse_datetime_variations(self):
        from django.utils import timezone

        from extractor.views import parse_datetime

        now = timezone.now()
        # datetime object returned directly
        self.assertEqual(parse_datetime(now), now)

        # None/empty returns None so callers pick an explicit fallback
        self.assertIsNone(parse_datetime(None))
        self.assertIsNone(parse_datetime(""))

        # ISO format
        dt_str = "2026-08-15T12:00:00Z"
        parsed = parse_datetime(dt_str)
        self.assertEqual(parsed.year, 2026)
        self.assertEqual(parsed.month, 8)
        self.assertEqual(parsed.day, 15)

        # Django parse alternative format
        alt_str = "2026-08-15 14:30:00"
        parsed_alt = parse_datetime(alt_str)
        self.assertEqual(parsed_alt.hour, 14)

        # Completely invalid string returns None
        self.assertIsNone(parse_datetime("invalid-date-string-xyz"))
