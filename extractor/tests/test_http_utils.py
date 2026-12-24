"""Direct unit tests for the extractor.http_utils shared outbound-HTTP helper."""

from unittest.mock import patch

import httpx
from django.test import SimpleTestCase

from extractor import http_utils
from extractor.tests import http_fixtures

_URL = "https://api.example.test/v1/resource"


class RequestForwardingTests(SimpleTestCase):
    def test_forwards_method_url_headers_and_timeout(self):
        response = http_fixtures.ok_response(method="GET", url=_URL)
        with patch("httpx.stream", return_value=http_fixtures.stream_cm(response)) as mock_stream:
            result = http_utils.request("GET", _URL, headers={"Authorization": "Bearer t"}, timeout=2.5)
        self.assertEqual(result.status_code, response.status_code)
        mock_stream.assert_called_once_with(
            "GET",
            _URL,
            headers={"Authorization": "Bearer t", "Accept-Encoding": "identity"},
            timeout=2.5,
            follow_redirects=True,
        )

    def test_redirects_are_followed_for_urllib_parity(self):
        response = http_fixtures.ok_response(method="GET", url=_URL)
        with patch("httpx.stream", return_value=http_fixtures.stream_cm(response)) as mock_stream:
            http_utils.request("GET", _URL)
        self.assertIs(mock_stream.call_args.kwargs["follow_redirects"], True)

    def test_default_timeout_is_five_seconds(self):
        response = http_fixtures.ok_response(method="GET", url=_URL)
        with patch("httpx.stream", return_value=http_fixtures.stream_cm(response)) as mock_stream:
            http_utils.request("GET", _URL)
        self.assertEqual(mock_stream.call_args.kwargs["timeout"], 5.0)

    def test_json_body_omitted_by_default(self):
        response = http_fixtures.ok_response(method="POST", url=_URL)
        with patch("httpx.stream", return_value=http_fixtures.stream_cm(response)) as mock_stream:
            http_utils.request("POST", _URL)
        self.assertNotIn("json", mock_stream.call_args.kwargs)

    def test_literal_none_json_body_is_expressed(self):
        response = http_fixtures.ok_response(method="POST", url=_URL)
        with patch("httpx.stream", return_value=http_fixtures.stream_cm(response)) as mock_stream:
            http_utils.request("POST", _URL, json_body=None)
        self.assertIsNone(mock_stream.call_args.kwargs["json"])

    def test_json_body_is_forwarded(self):
        response = http_fixtures.ok_response(method="POST", url=_URL)
        payload = {"grant_type": "refresh_token"}
        with patch("httpx.stream", return_value=http_fixtures.stream_cm(response)) as mock_stream:
            http_utils.request("POST", _URL, json_body=payload)
        self.assertEqual(mock_stream.call_args.kwargs["json"], payload)


class RequestErrorSemanticsTests(SimpleTestCase):
    def test_non_2xx_raises_http_status_error_with_response(self):
        response = httpx.Response(503, content=b'{"error":"unavailable"}', request=httpx.Request("GET", _URL))
        with (
            patch("httpx.stream", return_value=http_fixtures.stream_cm(response)),
            self.assertRaises(httpx.HTTPStatusError) as ctx,
        ):
            http_utils.request("GET", _URL)
        self.assertEqual(ctx.exception.response.status_code, 503)
        self.assertEqual(ctx.exception.response.content, b'{"error":"unavailable"}')

    def test_transport_failure_propagates_request_error(self):
        with (
            patch("httpx.stream", side_effect=http_fixtures.transport_error()),
            self.assertRaises(httpx.RequestError),
        ):
            http_utils.request("GET", _URL)


class RequestJsonTests(SimpleTestCase):
    def test_returns_decoded_json_body(self):
        payload = {"user_id": "abc", "role": "authenticated"}
        with patch(
            "httpx.stream",
            return_value=http_fixtures.stream_cm(http_fixtures.json_response(payload, method="GET", url=_URL)),
        ):
            result = http_utils.request_json("GET", _URL)
        self.assertEqual(result, payload)

    def test_forwards_kwargs_to_request(self):
        with patch(
            "httpx.stream",
            return_value=http_fixtures.stream_cm(http_fixtures.json_response({}, method="POST", url=_URL)),
        ) as mock_stream:
            http_utils.request_json("POST", _URL, headers={"apikey": "k"}, json_body={"a": 1}, timeout=1.0)
        kwargs = mock_stream.call_args.kwargs
        self.assertEqual(kwargs["headers"], {"apikey": "k", "Accept-Encoding": "identity"})
        self.assertEqual(kwargs["json"], {"a": 1})
        self.assertEqual(kwargs["timeout"], 1.0)


class BoundedDecompressionTests(SimpleTestCase):
    def test_decoded_body_exceeding_cap_aborts_as_decoding_error(self):
        """R12-D1: the decompression-bomb guard must cut oversized decoded
        bodies mid-stream (CVE-2026-142228/142229 posture)."""
        oversized = http_fixtures.ok_response(method="GET", url=_URL, content=b"x" * 4096)
        with (
            patch("httpx.stream", return_value=http_fixtures.stream_cm(oversized)),
            patch.object(http_utils, "_MAX_RESPONSE_BYTES", 2048),
            self.assertRaises(httpx.DecodingError),
        ):
            http_utils.request("GET", _URL)

    def test_body_within_cap_passes_through(self):
        content = b"x" * 4096
        response = http_fixtures.ok_response(method="GET", url=_URL, content=content)
        with patch("httpx.stream", return_value=http_fixtures.stream_cm(response)):
            result = http_utils.request("GET", _URL)
        self.assertEqual(result.content, content)

    def test_accept_encoding_identity_declared(self):
        response = http_fixtures.ok_response(method="GET", url=_URL)
        with patch("httpx.stream", return_value=http_fixtures.stream_cm(response)) as mock_stream:
            http_utils.request("GET", _URL)
        self.assertEqual(mock_stream.call_args.kwargs["headers"]["Accept-Encoding"], "identity")
