"""Direct unit tests for extractor.llm.llm_stages_pipeline stage wrappers.

Previously these OCR/refinement stage functions were only covered
transitively through document-processing callers; these tests exercise the
client-selection, polling, fallback, and result-shaping branches directly.
"""

import os
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from extractor.llm import llm_stages_pipeline as pipeline
from extractor.llm.llm_transport import GeminiProcessingError


def _response(text="markdown body", usage=None):
    return SimpleNamespace(text=text, usage_metadata=usage)


def _temp_media_file(testcase, suffix=".pdf"):
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(b"%PDF-fake")
        path = tmp.name
    testcase.addCleanup(os.unlink, path)
    return path


class InitOcrClientTests(SimpleTestCase):
    @override_settings(GEMINI_API_KEY="test-key")
    @patch("extractor.llm.llm_stages_pipeline.genai.Client")
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_api_key_client_returned_offline(self, mock_vertex, mock_genai):
        mock_genai.return_value = MagicMock(name="studio-client")
        client, is_vertex = pipeline.init_ocr_client_handle()
        self.assertIs(client, mock_genai.return_value)
        self.assertFalse(is_vertex)
        mock_vertex.assert_not_called()

    @override_settings(GEMINI_API_KEY="")
    @patch("extractor.llm.llm_stages_pipeline.genai.Client")
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_vertex_fallback_when_no_api_key(self, mock_vertex, mock_genai):
        vertex = MagicMock(name="vertex-client")
        mock_vertex.return_value = vertex
        client, is_vertex = pipeline.init_ocr_client_handle()
        self.assertIs(client, vertex)
        self.assertTrue(is_vertex)
        mock_genai.assert_not_called()

    @override_settings(GEMINI_API_KEY="")
    @patch("extractor.llm.llm_gateway.get_vertex_client", return_value=None)
    def test_unavailable_raises_when_no_backend(self, _mock_vertex):
        with self.assertRaises(ValueError) as ctx:
            pipeline.init_ocr_client_handle()
        self.assertIn("GEMINI_API_KEY", str(ctx.exception))

    @override_settings(GEMINI_API_KEY="test-key")
    @patch.dict(os.environ, {"K_SERVICE": "korda-worker"})
    @patch("extractor.llm.llm_stages_pipeline.genai.Client")
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_cloud_run_prefers_vertex_adc(self, mock_vertex, mock_genai):
        vertex = MagicMock(name="vertex-client")
        mock_vertex.return_value = vertex
        client, is_vertex = pipeline.init_ocr_client_handle()
        self.assertIs(client, vertex)
        self.assertTrue(is_vertex)
        mock_genai.assert_not_called()

    @override_settings(GEMINI_API_KEY="test-key")
    @patch.dict(os.environ, {"K_SERVICE": "korda-worker"})
    @patch("extractor.llm.llm_stages_pipeline.genai.Client")
    @patch("extractor.llm.llm_gateway.get_vertex_client", return_value=None)
    def test_cloud_run_falls_back_to_api_key_when_vertex_missing(self, _mock_vertex, mock_genai):
        mock_genai.return_value = MagicMock(name="studio-client")
        client, is_vertex = pipeline.init_ocr_client_handle()
        self.assertIs(client, mock_genai.return_value)
        self.assertFalse(is_vertex)

    @override_settings(GEMINI_API_KEY="test-key")
    @patch("extractor.llm.llm_stages_pipeline.genai.Client", side_effect=RuntimeError("bad key"))
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_genai_init_failure_falls_back_to_vertex(self, mock_vertex, _mock_genai):
        vertex = MagicMock(name="vertex-client")
        mock_vertex.return_value = vertex
        client, is_vertex = pipeline.init_ocr_client_handle()
        self.assertIs(client, vertex)
        self.assertTrue(is_vertex)


class InitRefinementClientTests(SimpleTestCase):
    @override_settings(GEMINI_API_KEY="")
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_returns_vertex_client(self, mock_vertex):
        vertex = MagicMock()
        mock_vertex.return_value = vertex
        self.assertIs(pipeline.init_refinement_client(), vertex)

    @override_settings(GEMINI_API_KEY="")
    @patch("extractor.llm.llm_gateway.get_vertex_client", return_value=None)
    def test_raises_when_unavailable(self, _mock_vertex):
        with self.assertRaises(ValueError):
            pipeline.init_refinement_client()

    @override_settings(GEMINI_API_KEY="test-key")
    @patch("extractor.llm.llm_stages_pipeline.genai.Client")
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_api_key_client_preferred_offline(self, mock_vertex, mock_genai):
        mock_genai.return_value = MagicMock()
        self.assertIs(pipeline.init_refinement_client(), mock_genai.return_value)
        mock_vertex.assert_not_called()


class GetOcrVertexClientTests(SimpleTestCase):
    @override_settings(GEMINI_API_KEY="test-key")
    @patch("extractor.llm.llm_stages_pipeline.genai.Client")
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_returns_none_for_studio_client(self, _mock_vertex, mock_genai):
        mock_genai.return_value = MagicMock()
        self.assertIsNone(pipeline.get_ocr_vertex_client())

    @override_settings(GEMINI_API_KEY="")
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_returns_vertex_client(self, mock_vertex):
        vertex = MagicMock()
        mock_vertex.return_value = vertex
        self.assertIs(pipeline.get_ocr_vertex_client(), vertex)


class PollGeminiFileTests(SimpleTestCase):
    def test_active_file_returned_immediately(self):
        client = MagicMock()
        file_ref = SimpleNamespace(name="f1", state=SimpleNamespace(name="ACTIVE"))
        self.assertIs(pipeline._poll_gemini_file(client, file_ref, "doc.pdf"), file_ref)
        client.files.get.assert_not_called()

    def test_failed_state_raises_processing_error(self):
        client = MagicMock()
        file_ref = SimpleNamespace(name="f1", state=SimpleNamespace(name="FAILED"))
        with self.assertRaises(GeminiProcessingError):
            pipeline._poll_gemini_file(client, file_ref, "doc.pdf")

    @patch("extractor.llm.llm_stages_pipeline.time.sleep")
    def test_processing_polls_until_ready(self, _mock_sleep):
        client = MagicMock()
        states = iter(
            [
                SimpleNamespace(name="f1", state=SimpleNamespace(name="PROCESSING")),
                SimpleNamespace(name="f1", state=SimpleNamespace(name="PROCESSING")),
                SimpleNamespace(name="f1", state=SimpleNamespace(name="ACTIVE")),
            ]
        )
        client.files.get.side_effect = lambda name: next(states)
        initial = SimpleNamespace(name="f1", state=SimpleNamespace(name="PROCESSING"))
        result = pipeline._poll_gemini_file(client, initial, "doc.pdf")
        self.assertEqual(result.state.name, "ACTIVE")
        self.assertEqual(client.files.get.call_count, 3)

    @patch("extractor.llm.llm_stages_pipeline.time.sleep")
    def test_processing_timeout_deletes_remote_file(self, _mock_sleep):
        client = MagicMock()
        stuck = SimpleNamespace(name="f1", state=SimpleNamespace(name="PROCESSING"))
        client.files.get.return_value = stuck
        with self.assertRaises(GeminiProcessingError) as ctx:
            pipeline._poll_gemini_file(client, stuck, "doc.pdf")
        self.assertIn("timed out", str(ctx.exception))
        client.files.delete.assert_called_once_with(name="f1")


class RunOcrVertexTests(SimpleTestCase):
    def setUp(self):
        self.tmp_path = _temp_media_file(self)

    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.llm.llm_stages.get_mime_type", return_value="application/pdf")
    def test_inline_bytes_path(self, _mock_mime, mock_fallback):
        response = _response("ocr text")
        mock_fallback.return_value = (response, "gemini-2.5-flash-lite")
        client = MagicMock()
        result, model = pipeline.run_ocr_vertex(client, self.tmp_path, "gemini-2.5-flash-lite", "prompt")
        self.assertIs(result, response)
        self.assertEqual(model, "gemini-2.5-flash-lite")
        call = mock_fallback.call_args
        self.assertIs(call.args[0], client)
        self.assertEqual(call.args[1], "gemini-2.5-flash-lite")
        self.assertEqual(call.kwargs["file_path_for_vertex"], self.tmp_path)
        contents = call.kwargs["contents"]
        self.assertEqual(len(contents), 2)
        self.assertEqual(contents[1], "prompt")


class RunOcrWithUploadTests(SimpleTestCase):
    def setUp(self):
        self.tmp_path = _temp_media_file(self)

    def _client_with_ready_file(self):
        client = MagicMock()
        ready = SimpleNamespace(name="files/abc", state=SimpleNamespace(name="ACTIVE"))
        client.files.upload.return_value = ready
        client.files.get.return_value = ready
        return client, ready

    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.llm.llm_stages.get_mime_type", return_value="application/pdf")
    def test_upload_poll_generate_and_cleanup(self, _mock_mime, mock_fallback):
        client, ready = self._client_with_ready_file()
        response = _response("ocr")
        mock_fallback.return_value = (response, "model-x")
        result, _model = pipeline._run_ocr_with_upload(client, self.tmp_path, "model-x", "prompt")
        self.assertIs(result, response)
        client.files.upload.assert_called_once()
        client.files.delete.assert_called_once_with(name="files/abc")
        contents = mock_fallback.call_args.kwargs["contents"]
        self.assertIs(contents[0], ready)

    @patch("extractor.llm.llm_stages_pipeline.run_ocr_vertex")
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_upload_failure_falls_back_to_vertex(self, mock_vertex, mock_vertex_ocr):
        client = MagicMock()
        client.files.upload.side_effect = RuntimeError("quota exceeded")
        vertex = MagicMock(name="vertex")
        mock_vertex.return_value = vertex
        mock_vertex_ocr.return_value = (_response("v"), "vertex-model")
        _result, model = pipeline._run_ocr_with_upload(client, self.tmp_path, "model-x", "prompt")
        self.assertEqual(model, "vertex-model")
        mock_vertex_ocr.assert_called_once_with(vertex, self.tmp_path, "model-x", "prompt")
        client.files.delete.assert_not_called()

    @patch("extractor.llm.llm_stages_pipeline.run_ocr_vertex", side_effect=RuntimeError("vertex down"))
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_reraises_original_when_vertex_fallback_fails(self, mock_vertex, _mock_vertex_ocr):
        client = MagicMock()
        client.files.upload.side_effect = RuntimeError("quota exceeded")
        mock_vertex.return_value = MagicMock()
        with self.assertRaises(RuntimeError) as ctx:
            pipeline._run_ocr_with_upload(client, self.tmp_path, "model-x", "prompt")
        self.assertIn("quota exceeded", str(ctx.exception))

    @patch("extractor.llm.llm_stages_pipeline.run_ocr_vertex")
    @patch("extractor.llm.llm_gateway.get_vertex_client")
    def test_vertex_fallback_rejection_propagates_over_upload_error(self, mock_vertex, mock_vertex_ocr):
        """Round-2 on #577 (T2): when the upload fails and the direct-Vertex
        fallback then rejects with an abnormal finish, the REJECTION must
        propagate — re-raising the original upload error strips the
        billed-usage carriage and misclassifies a deterministic rejection as
        a transient failure."""
        from extractor.llm.llm_transport import AbnormalFinishError

        client = MagicMock()
        client.files.upload.side_effect = RuntimeError("upload transport died")
        mock_vertex.return_value = MagicMock()
        mock_vertex_ocr.side_effect = AbnormalFinishError(
            "truncated", input_tokens=10, output_tokens=800, finish_reason="MAX_TOKENS", billed_model="model-x"
        )
        with self.assertRaises(AbnormalFinishError) as ctx:
            pipeline._run_ocr_with_upload(client, self.tmp_path, "model-x", "prompt")
        self.assertEqual(ctx.exception.input_tokens, 10)
        self.assertEqual(ctx.exception.billed_model, "model-x")


class RunStage1MultimodalOcrTests(SimpleTestCase):
    def setUp(self):
        self.tmp_path = _temp_media_file(self)

    @patch("extractor.llm.llm_stages_pipeline.run_ocr_vertex")
    @patch("extractor.llm.llm_stages_pipeline.init_ocr_client_handle")
    @patch("extractor.llm.llm_gateway.resolve_model_name", side_effect=lambda m: m)
    def test_vertex_direct_path_returns_token_accounting(self, _mock_resolve, mock_init, mock_vertex_ocr):
        client = MagicMock()
        mock_init.return_value = (client, True)
        mock_vertex_ocr.return_value = (_response("raw md"), "gemini-2.5-flash-lite")
        result = pipeline.run_stage1_multimodal_ocr(self.tmp_path, "gemini-2.5-flash-lite")
        self.assertEqual(result["raw_markdown"], "raw md")
        self.assertIn("input_tokens", result)
        self.assertIn("output_tokens", result)
        self.assertIn("cost_usd", result)
        # Document (non-video) prompt selected.
        prompt = mock_vertex_ocr.call_args.args[3]
        self.assertIn("OCR and document layout", prompt)

    @patch("extractor.llm.llm_stages_pipeline._run_ocr_with_upload")
    @patch("extractor.llm.llm_stages_pipeline.init_ocr_client_handle")
    @patch("extractor.llm.llm_gateway.resolve_model_name", side_effect=lambda m: m)
    def test_studio_upload_path_and_empty_text_warning(self, _mock_resolve, mock_init, mock_upload):
        mock_init.return_value = (MagicMock(), False)
        mock_upload.return_value = (_response(""), "gemini-2.5-flash-lite")
        result = pipeline.run_stage1_multimodal_ocr(self.tmp_path, "gemini-2.5-flash-lite")
        self.assertEqual(result["raw_markdown"], "")
        self.assertEqual(result["cost_usd"], 0)

    @patch("extractor.llm.llm_stages_pipeline.run_ocr_vertex")
    @patch("extractor.llm.llm_stages_pipeline.init_ocr_client_handle")
    @patch("extractor.llm.llm_gateway.resolve_model_name", side_effect=lambda m: m)
    def test_video_extension_selects_transcription_prompt(self, _mock_resolve, mock_init, mock_vertex_ocr):
        mock_init.return_value = (MagicMock(), True)
        mock_vertex_ocr.return_value = (_response("transcript"), "model")
        video_path = _temp_media_file(self, suffix=".mp4")
        pipeline.run_stage1_multimodal_ocr(video_path, "model")
        prompt = mock_vertex_ocr.call_args.args[3]
        self.assertIn("video transcription", prompt)

    @patch("extractor.llm.llm_stages_pipeline.run_ocr_vertex")
    @patch("extractor.llm.llm_stages_pipeline.init_ocr_client_handle")
    @patch("extractor.llm.llm_gateway.resolve_model_name", return_value="auto")
    def test_auto_model_resolves_to_flash_lite(self, _mock_resolve, mock_init, mock_vertex_ocr):
        mock_init.return_value = (MagicMock(), True)
        mock_vertex_ocr.return_value = (_response("md"), "gemini-3.5-flash-lite")
        pipeline.run_stage1_multimodal_ocr(self.tmp_path, "auto")
        self.assertEqual(mock_vertex_ocr.call_args.args[2], "gemini-3.5-flash-lite")


class RunStage2EditorialRefinementTests(SimpleTestCase):
    @patch("extractor.llm.llm_stages_pipeline.parse_refinement_output")
    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.llm.llm_stages.init_refinement_client")
    @patch("extractor.llm.llm_gateway.resolve_model_name", side_effect=lambda m: m)
    def test_returns_parsed_front_matter_and_qa(self, _mock_resolve, mock_init, mock_fallback, mock_parse):
        client = MagicMock()
        mock_init.return_value = client
        response = _response("full output")
        mock_fallback.return_value = (response, "gemini-2.5-flash")
        mock_parse.return_value = ("refined", "yaml-meta", [{"question": "q", "answer": "a"}])

        result = pipeline.run_stage2_editorial_refinement("raw markdown", "gemini-2.5-flash")

        self.assertEqual(result["refined_markdown"], "refined")
        self.assertEqual(result["yaml_metadata"], "yaml-meta")
        self.assertEqual(result["qa_dataset"], [{"question": "q", "answer": "a"}])
        call = mock_fallback.call_args
        self.assertIs(call.args[0], client)
        self.assertEqual(call.args[1], "gemini-2.5-flash")
        prompt, sent_text = call.kwargs["contents"]
        self.assertIn("YAML Front-matter", prompt)
        self.assertEqual(sent_text, "raw markdown")
        mock_parse.assert_called_once_with("full output")

    @patch("extractor.llm.llm_stages_pipeline.parse_refinement_output")
    @patch("extractor.llm.llm_stages.execute_generate_content_with_fallback")
    @patch("extractor.llm.llm_stages.init_refinement_client")
    @patch("extractor.llm.llm_gateway.resolve_model_name", return_value="auto")
    def test_auto_model_resolves_to_flash(self, _mock_resolve, mock_init, mock_fallback, mock_parse):
        mock_init.return_value = MagicMock()
        mock_fallback.return_value = (_response("out"), "gemini-3.8-flash")
        mock_parse.return_value = ("r", "y", [])
        pipeline.run_stage2_editorial_refinement("raw", "auto")
        self.assertEqual(mock_fallback.call_args.args[1], "gemini-3.8-flash")
