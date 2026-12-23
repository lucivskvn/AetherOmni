from django.test import SimpleTestCase

from core.settings import _sentry_privacy_options


class SentryPrivacyOptionsTests(SimpleTestCase):
    def test_sentry_v2_uses_legacy_send_default_pii_flag(self):
        self.assertEqual(_sentry_privacy_options(False, supports_data_collection=False), {"send_default_pii": False})
        self.assertEqual(_sentry_privacy_options(True, supports_data_collection=False), {"send_default_pii": True})

    def test_sentry_v3_defaults_to_restrictive_data_collection(self):
        options = _sentry_privacy_options(False, supports_data_collection=True)

        self.assertNotIn("send_default_pii", options)
        collection = options["data_collection"]
        self.assertFalse(collection["user_info"])
        self.assertEqual(collection["http_bodies"], [])
        self.assertEqual(collection["gen_ai"], {"inputs": False, "outputs": False})
        self.assertEqual(collection["database_query_data"], False)
        self.assertEqual(collection["stack_frame_variables"], {"mode": "off"})

    def test_sentry_v3_query_strings_disabled_not_denylisted(self):
        # T13-P1: content-shaped params (`q` carries user query text) match no
        # credential denylist term — the only complete posture is absence.
        # A regression to denylist mode re-opens the capture surface even if
        # every credential term stays present.
        collection = _sentry_privacy_options(False, supports_data_collection=True)["data_collection"]

        self.assertEqual(collection["url_query_params"], {"mode": "off"})

    def test_sentry_v3_frame_variables_disabled_not_denylisted(self):
        # Pipeline frames carry full document text in content-shaped locals
        # (content/markdown/raw_markdown) that match no credential denylist
        # term — same content-surface reasoning as query params. A regression
        # to denylist mode re-opens document-content capture on every crash.
        collection = _sentry_privacy_options(False, supports_data_collection=True)["data_collection"]

        self.assertEqual(collection["stack_frame_variables"], {"mode": "off"})

    def test_sentry_v3_explicit_pii_opt_in_uses_sdk_defaults(self):
        self.assertEqual(_sentry_privacy_options(True, supports_data_collection=True), {})
