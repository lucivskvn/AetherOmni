"""Direct tests for the pure helpers in extractor.llm.llm_stages."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from django.test import SimpleTestCase

from extractor.llm import llm_stages, llm_stages_anchors


class GetMimeTypeTests(SimpleTestCase):
    def test_video_extensions_take_priority(self):
        self.assertEqual(llm_stages.get_mime_type("clip.MP4"), "video/mp4")

    def test_video_mime_types_resolve_for_gemini(self):
        self.assertEqual(llm_stages.get_mime_type("/tmp/clip.mp4"), "video/mp4")
        self.assertEqual(llm_stages.get_mime_type("/tmp/clip.mov"), "video/quicktime")
        self.assertEqual(llm_stages.get_mime_type("/tmp/clip.m4v"), "video/mp4")
        self.assertEqual(llm_stages.get_mime_type("/tmp/clip.webm"), "video/webm")

    def test_pdf_fallback(self):
        self.assertEqual(llm_stages.get_mime_type("paper.pdf"), "application/pdf")

    def test_image_fallback_normalizes_jpg(self):
        self.assertEqual(llm_stages.get_mime_type("photo.jpg"), "image/jpeg")

    def test_unknown_extension_is_octet_stream(self):
        self.assertEqual(llm_stages.get_mime_type("blob.xyz123"), "application/octet-stream")


class IsFileRefTests(SimpleTestCase):
    def test_object_with_uri_is_file_ref(self):
        self.assertTrue(llm_stages._is_file_ref(SimpleNamespace(uri="gs://bucket/obj")))

    def test_plain_string_is_not_file_ref(self):
        self.assertFalse(llm_stages._is_file_ref("just a string"))

    def test_none_is_not_file_ref(self):
        self.assertFalse(llm_stages._is_file_ref(None))


class CoerceOptionalNumberTests(SimpleTestCase):
    def test_none_passthrough(self):
        self.assertIsNone(llm_stages_anchors._coerce_optional_number(None, int))

    def test_numeric_string_coerced(self):
        self.assertEqual(llm_stages_anchors._coerce_optional_number("42", int), 42)

    def test_float_caster(self):
        self.assertAlmostEqual(llm_stages_anchors._coerce_optional_number("1.5", float), 1.5)

    def test_unparseable_returns_none(self):
        self.assertIsNone(llm_stages_anchors._coerce_optional_number("abc", int))


class NormalizeAnchorEntryTests(SimpleTestCase):
    def test_non_dict_rejected(self):
        self.assertIsNone(llm_stages_anchors._normalize_anchor_entry("nope"))

    def test_missing_quote_rejected(self):
        self.assertIsNone(llm_stages_anchors._normalize_anchor_entry({"page_num": 1}))

    def test_model_supplied_anchor_id_is_stripped(self):
        # AUD-263: model-supplied anchor_id would collide on UNIQUE index.
        result = llm_stages_anchors._normalize_anchor_entry({"quote": "text", "anchor_id": "fixed"})
        self.assertIsNotNone(result)
        self.assertNotIn("anchor_id", result)

    def test_numeric_fields_coerced(self):
        result = llm_stages_anchors._normalize_anchor_entry(
            {"quote": "q", "page_num": "3", "start_sec": "1.5", "end_sec": None}
        )
        self.assertEqual(result["page_num"], 3)
        self.assertAlmostEqual(result["start_sec"], 1.5)
        self.assertIsNone(result["end_sec"])

    def test_non_finite_seconds_coerced_to_none(self):
        # json.loads admits 1e999 -> inf and the NaN/Infinity literals; a
        # non-finite timestamp must not reach schemafull anchor writes.
        result = llm_stages_anchors._normalize_anchor_entry({"quote": "q", "start_sec": "nan", "end_sec": "inf"})
        self.assertIsNone(result["start_sec"])
        self.assertIsNone(result["end_sec"])


class ParseAnchorExtractionResponseTests(SimpleTestCase):
    def _response(self, payload, usage=None):
        resp = MagicMock()
        resp.text = json.dumps(payload) if not isinstance(payload, str) else payload
        resp.usage_metadata = usage
        return resp

    def test_invalid_json_returns_empty_result(self):
        result = llm_stages_anchors._parse_anchor_extraction_response(
            self._response("{not json"), "model-x", "doc-slug", "gs://b/o"
        )
        self.assertEqual(result["title"], "doc-slug")
        self.assertEqual(result["anchors"], [])
        self.assertEqual(result["model_used"], "model-x")

    def test_non_dict_json_returns_empty_result(self):
        result = llm_stages_anchors._parse_anchor_extraction_response(
            self._response('["a", "b"]'), "model-x", "", "gs://b/o"
        )
        self.assertEqual(result["title"], "Untitled")
        self.assertEqual(result["anchors"], [])

    def test_anchors_normalized_and_invalid_dropped(self):
        result = llm_stages_anchors._parse_anchor_extraction_response(
            self._response(
                {
                    "title": "My Doc",
                    "anchors": [
                        {"quote": "valid quote", "page_num": "2"},
                        {"no_quote": True},
                        "not-a-dict",
                    ],
                }
            ),
            "model-x",
            "",
            "gs://b/o",
        )
        self.assertEqual(result["title"], "My Doc")
        self.assertEqual(len(result["anchors"]), 1)
        self.assertEqual(result["anchors"][0]["quote"], "valid quote")
        self.assertEqual(result["anchors"][0]["page_num"], 2)

    def test_title_falls_back_to_slug_then_untitled(self):
        result = llm_stages_anchors._parse_anchor_extraction_response(
            self._response({"anchors": []}), "m", "slug-name", "gs://b/o"
        )
        self.assertEqual(result["title"], "slug-name")
