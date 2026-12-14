"""Direct tests for extractor.views.view_json helpers."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from django.test import SimpleTestCase

from extractor.json_security import json_nesting_within_budget
from extractor.views import view_json


class ParsePositiveIntTests(SimpleTestCase):
    def test_none_returns_default(self):
        self.assertEqual(view_json.parse_positive_int(None, default=5), 5)

    def test_valid_int_clamped(self):
        self.assertEqual(view_json.parse_positive_int(3), 3)
        self.assertEqual(view_json.parse_positive_int(0), 1)  # min_val floor
        self.assertEqual(view_json.parse_positive_int(100), 30)  # max_val ceiling

    def test_bool_rejected(self):
        self.assertIsNone(view_json.parse_positive_int(True))
        self.assertIsNone(view_json.parse_positive_int(False))

    def test_non_numeric_rejected(self):
        for bad in ("abc", "3.5x", object(), [1]):
            self.assertIsNone(view_json.parse_positive_int(bad), bad)

    def test_numeric_string_accepted(self):
        self.assertEqual(view_json.parse_positive_int("7"), 7)


class ParseJsonDictBodyTests(SimpleTestCase):
    def _request(self, body=b"", content_length=None, chunked=False):
        if chunked:
            meta = {}
        else:
            meta = {"CONTENT_LENGTH": str(len(body)) if content_length is None else content_length}
        return SimpleNamespace(META=meta, body=body, read=lambda n=-1: body[:n] if n >= 0 else body)

    def test_valid_dict_body(self):
        req = self._request(body=b'{"a": 1}')
        body, err = view_json.parse_json_dict_body(req)
        self.assertIsNone(err)
        self.assertEqual(body, {"a": 1})

    def test_empty_body_returns_empty_dict(self):
        req = self._request(body=b"")
        body, err = view_json.parse_json_dict_body(req)
        self.assertIsNone(err)
        self.assertEqual(body, {})

    def test_oversized_content_length_rejected_413(self):
        req = self._request(body=b"{}", content_length=str(view_json.MAX_JSON_BODY_BYTES + 1))
        body, err = view_json.parse_json_dict_body(req)
        self.assertIsNone(body)
        self.assertEqual(err.status_code, 413)

    def test_chunked_body_over_limit_rejected(self):
        # No Content-Length: bounded read must still enforce the cap.
        big = b" " * (view_json.MAX_JSON_BODY_BYTES + 1)
        req = self._request(body=big, chunked=True)
        body, err = view_json.parse_json_dict_body(req)
        self.assertIsNone(body)
        self.assertEqual(err.status_code, 413)

    def test_malformed_json_rejected_400(self):
        req = self._request(body=b"{not json")
        body, err = view_json.parse_json_dict_body(req)
        self.assertIsNone(body)
        self.assertEqual(err.status_code, 400)

    def test_deeply_nested_json_rejected_400(self):
        nesting = 100_000
        req = self._request(body=(b"[" * nesting) + (b"]" * nesting))
        body, err = view_json.parse_json_dict_body(req)
        self.assertIsNone(body)
        self.assertEqual(err.status_code, 400)

    def test_nesting_guard_enforces_configured_boundary(self):
        accepted = ("[" * 64) + "0" + ("]" * 64)
        rejected = ("[" * 65) + "0" + ("]" * 65)

        self.assertTrue(json_nesting_within_budget(accepted))
        self.assertFalse(json_nesting_within_budget(rejected))

    def test_nesting_guard_ignores_brackets_inside_strings(self):
        payload = json.dumps({"text": "[" * 1_000 + "{" * 1_000, "ok": True}).encode()
        req = self._request(body=payload)
        body, err = view_json.parse_json_dict_body(req)
        self.assertIsNone(err)
        self.assertEqual(body["ok"], True)

    def test_non_dict_json_rejected(self):
        req = self._request(body=b"[1, 2, 3]")
        body, err = view_json.parse_json_dict_body(req)
        self.assertIsNone(body)
        self.assertEqual(err.status_code, 400)


class KordaJsonEncoderTests(SimpleTestCase):
    def test_surreal_record_id_serialized_as_string(self):
        class FakeRecord:
            def __str__(self):
                return "documents:abc-123"

        encoder = view_json.KordaJSONEncoder()
        self.assertEqual(encoder.default(FakeRecord()), "documents:abc-123")

    def test_standard_types_unchanged(self):
        payload = {"s": "x", "n": 1, "b": True, "z": None}
        self.assertEqual(json.loads(json.dumps(payload, cls=view_json.KordaJSONEncoder)), payload)


class ParseJsonDictBodyChunkedTests(SimpleTestCase):
    def test_parse_json_dict_body_chunked_over_limit(self):
        """Missing Content-Length (chunked) bodies are still bounded by the 1 MiB cap."""
        from extractor.views import MAX_JSON_BODY_BYTES
        from extractor.views.view_common import parse_json_dict_body

        request = MagicMock()
        request.META = {"CONTENT_LENGTH": ""}
        request.read.return_value = b"x" * (MAX_JSON_BODY_BYTES + 1)
        body, err = parse_json_dict_body(request)
        self.assertIsNone(body)
        self.assertEqual(err.status_code, 413)

    def test_parse_json_dict_body_chunked_valid(self):
        """Chunked bodies within the limit parse normally."""
        from extractor.views.view_common import parse_json_dict_body

        request = MagicMock()
        request.META = {"CONTENT_LENGTH": ""}
        request.read.return_value = b'{"key": "value"}'
        body, err = parse_json_dict_body(request)
        self.assertIsNone(err)
        self.assertEqual(body, {"key": "value"})
