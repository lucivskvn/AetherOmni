# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.

"""CSP violation report ingestion endpoint tests."""

from __future__ import annotations

import json
from unittest import mock

from django.test import TestCase
from django.urls import reverse


def _legacy_payload(**overrides):
    report = {
        "document-uri": "https://korda.example.com/",
        "referrer": "https://korda.example.com/login/",
        "violated-directive": "style-src-attr",
        "effective-directive": "style-src-attr",
        "original-policy": "default-src 'self'",
        "disposition": "enforce",
        "blocked-uri": "inline",
        "line-number": 42,
        "source-file": "https://korda.example.com/",
        "status-code": 200,
        "script-sample": "color: red",
    }
    report.update(overrides)
    return {"csp-report": report}


class CspReportViewTests(TestCase):
    def _post(self, payload, content_type="application/csp-report", **extra):
        body = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
        return self.client.post(reverse("csp_report"), data=body, content_type=content_type, **extra)

    def test_legacy_report_logged_and_accepted(self):
        with self.assertLogs("extractor.views", level="WARNING") as captured:
            response = self._post(_legacy_payload())
        self.assertEqual(response.status_code, 204)
        self.assertIn("[CSPViolation]", captured.output[0])
        self.assertIn("style-src-attr", captured.output[0])

    def test_reporting_api_batch_shape_accepted(self):
        batch = [
            {
                "age": 1,
                "type": "csp-violation",
                "url": "https://korda.example.com/dashboard/",
                "user_agent": "Mozilla/5.0",
                "body": {
                    "documentURL": "https://korda.example.com/dashboard/",
                    "blockedURL": "inline",
                    "effectiveDirective": "script-src-elem",
                    "disposition": "enforce",
                    "sourceFile": "https://korda.example.com/static/js/app.js",
                    "lineNumber": 7,
                    "sample": "eval()",
                },
            }
        ]
        with self.assertLogs("extractor.views", level="WARNING") as captured:
            response = self._post(batch, content_type="application/reports+json")
        self.assertEqual(response.status_code, 204)
        self.assertIn("script-src-elem", captured.output[0])

    def test_query_strings_stripped_from_logged_uris(self):
        payload = _legacy_payload(
            **{
                "document-uri": "https://korda.example.com/?token=SECRET123&next=/x",
                "blocked-uri": "https://evil.example.com/pixel.png?track=abc",
                "source-file": "https://korda.example.com/app.js?v=9#frag",
            }
        )
        with self.assertLogs("extractor.views", level="WARNING") as captured:
            response = self._post(payload)
        self.assertEqual(response.status_code, 204)
        line = captured.output[0]
        self.assertNotIn("SECRET123", line)
        self.assertNotIn("track=abc", line)
        self.assertNotIn("v=9", line)
        self.assertIn("https://korda.example.com/", line)
        self.assertIn("https://evil.example.com/pixel.png", line)

    def test_extension_noise_dropped(self):
        payload = _legacy_payload(
            **{
                "blocked-uri": "chrome-extension://abcdefgh/inject.js",
                "source-file": "chrome-extension://abcdefgh/inject.js",
            }
        )
        with mock.patch("extractor.views.view_csp_report.logger") as mock_logger:
            response = self._post(payload)
        self.assertEqual(response.status_code, 204)
        mock_logger.warning.assert_not_called()

    def test_malformed_json_rejected(self):
        response = self._post(b"{not json", content_type="application/csp-report")
        self.assertEqual(response.status_code, 400)

    def test_oversized_body_rejected(self):
        big = json.dumps(_legacy_payload()).encode() + b" " * (17 * 1024)
        response = self.client.post(
            reverse("csp_report"),
            data=big,
            content_type="application/csp-report",
        )
        self.assertEqual(response.status_code, 400)

    def test_non_violation_entries_yield_empty_success(self):
        response = self._post([{"type": "deprecation", "body": {}}], content_type="application/reports+json")
        self.assertEqual(response.status_code, 204)

    def test_get_rejected(self):
        response = self.client.get(reverse("csp_report"))
        self.assertEqual(response.status_code, 405)

    def test_rate_limit_drops_silently(self):
        with (
            mock.patch("extractor.views.view_common.consume_distributed_rate_limit_slot", return_value=False) as rl,
            mock.patch("extractor.views.view_csp_report.logger") as mock_logger,
        ):
            response = self._post(_legacy_payload())
        self.assertEqual(response.status_code, 204)
        mock_logger.warning.assert_not_called()
        rl.assert_called_once()

    def test_rate_limit_key_scoped_per_ip(self):
        with mock.patch("extractor.views.view_common.consume_distributed_rate_limit_slot", return_value=True) as rl:
            self._post(_legacy_payload())
        kwargs = rl.call_args.kwargs
        self.assertTrue(kwargs["surreal_key"].startswith("csp-report:"))
        self.assertEqual(kwargs["max_requests"], 60)

    def test_batch_cap_bounds_processed_entries(self):
        batch = [
            {
                "type": "csp-violation",
                "url": "https://korda.example.com/",
                "body": {"blockedURL": "inline", "effectiveDirective": "style-src-attr"},
            }
        ] * 25
        with mock.patch("extractor.views.view_csp_report.logger") as mock_logger:
            response = self._post(batch, content_type="application/reports+json")
        self.assertEqual(response.status_code, 204)
        self.assertLessEqual(mock_logger.warning.call_count, 10)

    def test_empty_directive_and_blocked_rows_skipped(self):
        payload = {"csp-report": {"document-uri": "https://korda.example.com/"}}
        with mock.patch("extractor.views.view_csp_report.logger") as mock_logger:
            response = self._post(payload)
        self.assertEqual(response.status_code, 204)
        mock_logger.warning.assert_not_called()

    def test_violated_directive_fallback_when_effective_missing(self):
        payload = _legacy_payload()
        del payload["csp-report"]["effective-directive"]
        payload["csp-report"]["violated-directive"] = "script-src-elem 'self'"
        with self.assertLogs("extractor.views", level="WARNING") as captured:
            self._post(payload)
        self.assertIn("directive=script-src-elem", captured.output[0])

    def test_malformed_uri_fails_closed_on_query_stripping(self):
        """CodeRabbit #522: a malformed URI (invalid IPv6 bracket) makes urlsplit
        raise ValueError — the error path must still strip query/fragment rather
        than returning raw attacker-influenced text into the logs."""
        payload = _legacy_payload(
            **{
                "document-uri": "https://[bad/path?token=SECRETMalformed#frag",
                "blocked-uri": "https://evil.example.com/x",
            }
        )
        with self.assertLogs("extractor.views", level="WARNING") as captured:
            response = self._post(payload)
        self.assertEqual(response.status_code, 204)
        line = captured.output[0]
        self.assertNotIn("SECRETMalformed", line)
        self.assertNotIn("frag", line.split("sample")[0])

    def test_userinfo_stripped_from_logged_uris(self):
        """CodeRabbit #522: user:password@userinfo in report URIs must never reach
        logs; host and port survive."""
        payload = _legacy_payload(
            **{
                "document-uri": "https://user:PASSWORD123@korda.example.com:8443/dash",
                "blocked-uri": "inline",
            }
        )
        with self.assertLogs("extractor.views", level="WARNING") as captured:
            response = self._post(payload)
        self.assertEqual(response.status_code, 204)
        line = captured.output[0]
        self.assertNotIn("PASSWORD123", line)
        self.assertNotIn("user@", line)
        self.assertIn("korda.example.com:8443/dash", line)

    def test_network_path_reference_userinfo_stripped(self):
        payload = _legacy_payload(
            **{
                "document-uri": "//user:PASSWORD456@korda.example.com/x?tok=1",
                "blocked-uri": "inline",
            }
        )
        with self.assertLogs("extractor.views", level="WARNING") as captured:
            response = self._post(payload)
        self.assertEqual(response.status_code, 204)
        line = captured.output[0]
        self.assertNotIn("PASSWORD456", line)
        self.assertNotIn("tok=1", line)
        self.assertIn("//korda.example.com/x", line)

    def test_control_characters_neutralized_against_log_injection(self):
        """CodeRabbit #522 CWE-117: embedded newlines in attacker-controlled
        fields must never forge additional log lines."""
        payload = _legacy_payload(
            **{
                "script-sample": "safe\n[WARNING] forged event",
                "effective-directive": "style-src-attr\nFAKE-DIRECTIVE",
            }
        )
        with self.assertLogs("extractor.views", level="WARNING") as captured:
            response = self._post(payload)
        self.assertEqual(response.status_code, 204)
        # Exactly one log record, and the record itself carries no real newline:
        # the escaped form is backslash + 'n' as two visible characters.
        self.assertEqual(len(captured.output), 1)
        line = captured.output[0]
        self.assertNotIn("\n[WARNING]", line)
        backslash = chr(92)
        self.assertIn("safe" + backslash + "n[WARNING]", line)
        self.assertIn("style-src-attr" + backslash + "nFAKE-DIRECTIVE", line)

    def test_csrf_not_required(self):
        """The test client enforces CSRF only when the check is enabled; verify
        the view processes a tokenless POST without 403 (browsers never send one)."""
        from django.test import Client

        enforcing_client = Client(enforce_csrf_checks=True)
        response = enforcing_client.post(
            reverse("csp_report"),
            data=json.dumps(_legacy_payload()),
            content_type="application/csp-report",
        )
        self.assertEqual(response.status_code, 204)
