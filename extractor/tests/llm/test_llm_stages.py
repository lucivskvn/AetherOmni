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

    def test_model_supplied_embedding_fields_are_stripped(self):
        # Document-shaped model output must not inject vectors into the
        # HNSW-indexed field (arbitrary width, unvalidated) or desynchronize
        # the sweep's pending marker — only the pipeline's own inline pass,
        # downstream of normalization, may attach them.
        result = llm_stages_anchors._normalize_anchor_entry(
            {"quote": "text", "embedding": [0.0, 0.1], "embedding_pending": True}
        )
        self.assertIsNotNone(result)
        self.assertNotIn("embedding", result)
        self.assertNotIn("embedding_pending", result)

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


class VertexFallbackCascadeTests(SimpleTestCase):
    """Terminal client errors must not burn the full region×model matrix."""

    def test_terminal_error_exits_without_cascading(self):
        from unittest.mock import patch

        from extractor.llm import llm_stages

        terminal = RuntimeError("400 INVALID_ARGUMENT: payload malformed")
        terminal.status_code = 400
        attempts = []

        def fake_attempt(client, region, model, contents, config):
            attempts.append(model)
            raise terminal

        with (
            patch.object(llm_stages._llm, "vertex_region_fallback_chain", return_value=["r1", "r2"]),
            patch.object(llm_stages._llm, "get_vertex_client_for_location", return_value=object()),
            patch.object(llm_stages, "_attempt_vertex_model", side_effect=fake_attempt),
            self.assertRaises(RuntimeError),
        ):
            llm_stages._execute_vertex_fallback(["m1", "m2"], None, [])

        # A 400 fails identically in every region and model — exactly one
        # attempt, no matrix burn.
        self.assertEqual(attempts, ["m1"])

    def test_cascadable_error_still_uses_matrix(self):
        from unittest.mock import patch

        from extractor.llm import llm_stages

        cascadable = RuntimeError("404 model not found in region")
        cascadable.status_code = 404
        attempts = []

        def fake_attempt(client, region, model, contents, config):
            attempts.append((region, model))
            raise cascadable

        with (
            patch.object(llm_stages._llm, "vertex_region_fallback_chain", return_value=["r1", "r2"]),
            patch.object(llm_stages._llm, "get_vertex_client_for_location", return_value=object()),
            patch.object(llm_stages, "_attempt_vertex_model", side_effect=fake_attempt),
            self.assertRaises(RuntimeError),
        ):
            llm_stages._execute_vertex_fallback(["m1", "m2"], None, [])

        self.assertEqual(len(attempts), 4)


class AnchorStandardTierValidationTests(SimpleTestCase):
    """Round-10: standard-tier extraction legs must reject abnormal finishes
    exactly as the flex leg does — an unvalidated MAX_TOKENS/SAFETY outcome
    otherwise commits empty or partial provenance that the redelivery witness
    then seals as the complete extraction for the generation permanently."""

    @staticmethod
    def _truncated_response(reason_name: str):
        from types import SimpleNamespace

        return SimpleNamespace(
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name=reason_name))],
            usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=40),
            text='{"anchors": [{"anchor_id": "a1"',
        )

    def test_max_tokens_outcome_raises_abnormal_finish(self):
        from unittest.mock import patch

        from extractor.llm import llm_stages_anchors, llm_transport

        client = SimpleNamespace()
        with (
            patch.object(
                llm_stages_anchors._llm,
                "execute_with_backoff",
                return_value=self._truncated_response("MAX_TOKENS"),
            ),
            self.assertRaises(llm_transport.AbnormalFinishError) as ctx,
        ):
            llm_stages_anchors._attempt_extraction(client, "gemini-x", object(), "prompt", {})

        # The rejection must carry provider-observed usage so the spend the
        # truncated generation already billed can still be accounted.
        self.assertEqual(ctx.exception.input_tokens, 100)
        self.assertEqual(ctx.exception.output_tokens, 40)

    def test_normal_stop_outcome_passes_through(self):
        from unittest.mock import patch

        from extractor.llm import llm_stages_anchors

        response = self._truncated_response("STOP")
        with patch.object(llm_stages_anchors._llm, "execute_with_backoff", return_value=response):
            self.assertIs(llm_stages_anchors._attempt_extraction(object(), "gemini-x", object(), "p", {}), response)

    def test_abnormal_finish_is_terminal_in_region_cascade(self):
        # The rejection is model+config+content-determined: rebilling it in
        # every region is pure waste, so the cascade must treat it as terminal.
        from extractor.llm import llm_stages_anchors, llm_transport

        err = llm_transport.AbnormalFinishError("extraction terminated abnormally")
        self.assertTrue(llm_stages_anchors._extraction_error_is_terminal(err))
