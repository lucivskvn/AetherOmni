"""Direct tests for extractor.captcha Turnstile verification."""

import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from extractor.captcha import verify_turnstile_token


def _urlopen_returning(body: bytes):
    resp = MagicMock()
    resp.read.return_value = body
    cm = MagicMock()
    cm.__enter__.return_value = resp
    cm.__exit__.return_value = False
    return cm


class VerifyTurnstileTokenTests(SimpleTestCase):
    @override_settings(CF_TURNSTILE_SECRET_KEY="")
    def test_no_secret_configured_passes(self):
        self.assertTrue(verify_turnstile_token("any-token"))

    @override_settings(CF_TURNSTILE_SECRET_KEY="secret")
    @patch("urllib.request.urlopen")
    def test_success_response_passes(self, mock_urlopen):
        mock_urlopen.return_value = _urlopen_returning(json.dumps({"success": True}).encode())
        self.assertTrue(verify_turnstile_token("tok"))

    @override_settings(CF_TURNSTILE_SECRET_KEY="secret")
    @patch("urllib.request.urlopen")
    def test_failure_response_rejected(self, mock_urlopen):
        mock_urlopen.return_value = _urlopen_returning(json.dumps({"success": False}).encode())
        self.assertFalse(verify_turnstile_token("tok"))

    @override_settings(CF_TURNSTILE_SECRET_KEY="secret")
    @patch("urllib.request.urlopen")
    def test_missing_success_key_rejected(self, mock_urlopen):
        mock_urlopen.return_value = _urlopen_returning(b'{"other": 1}')
        self.assertFalse(verify_turnstile_token("tok"))

    @override_settings(CF_TURNSTILE_SECRET_KEY="secret")
    @patch("urllib.request.urlopen", side_effect=TimeoutError("network down"))
    def test_transport_error_fails_closed(self, _mock_urlopen):
        self.assertFalse(verify_turnstile_token("tok"))

    @override_settings(CF_TURNSTILE_SECRET_KEY="secret")
    @patch("urllib.request.urlopen")
    def test_malformed_json_fails_closed(self, mock_urlopen):
        mock_urlopen.return_value = _urlopen_returning(b"not-json{")
        self.assertFalse(verify_turnstile_token("tok"))
