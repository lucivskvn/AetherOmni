import os
import tempfile
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase

try:
    import google.genai  # noqa: F401
    from google.genai import types  # noqa: F401
except ImportError:
    pass


class LLMGatewayBackoffTestCase(TestCase):
    """Verifies that the LLM gateway exponential and dynamic backoff works properly."""

    def test_extract_retry_delay_from_error_msg(self):
        from extractor.llm.llm_gateway import extract_retry_delay

        # Test "Please retry in X.XXs" pattern
        msg1 = "ClientError: 429 RESOURCE_EXHAUSTED. Please retry in 14.059141309s."
        self.assertEqual(extract_retry_delay(Exception(msg1)), 14.059141309)

        # Test json-like "retryDelay": "XXs" pattern
        msg2 = "{'error': {'code': 429, 'details': [{'@type': 'RetryInfo', 'retryDelay': '14s'}]}}"
        self.assertEqual(extract_retry_delay(Exception(msg2)), 14.0)

        # Test json-like "retryDelay": "XX" (without s)
        msg3 = '{"error": {"code": 429, "details": [{"retryDelay": "15"}]}}'
        self.assertEqual(extract_retry_delay(Exception(msg3)), 15.0)

        # Test no delay info
        msg4 = "429 Resource exhausted: Quota exceeded."
        self.assertIsNone(extract_retry_delay(Exception(msg4)))

    @patch("time.sleep")
    def test_execute_with_backoff_handles_429_suggested_delay(self, mock_sleep):
        from extractor.llm.llm_gateway import execute_with_backoff

        mock_func = MagicMock()
        # Simulate rate limit on first call, success on second call
        err = Exception("429 RESOURCE_EXHAUSTED. Please retry in 12.5s.")
        mock_func.side_effect = [err, "Success Response"]

        res = execute_with_backoff(mock_func, max_retries=3, initial_delay=2)

        self.assertEqual(res, "Success Response")
        self.assertEqual(mock_func.call_count, 2)
        # Verify it slept for suggested delay (12.5) + safety margin (1.5) = 14.0s
        mock_sleep.assert_called_once_with(14.0)

    @patch("time.sleep")
    def test_execute_with_backoff_fallback_to_exponential(self, mock_sleep):
        from extractor.llm.llm_gateway import execute_with_backoff

        mock_func = MagicMock()
        # Simulate rate limit without delay info, then success
        err = Exception("429 RESOURCE_EXHAUSTED. Quota exceeded.")
        mock_func.side_effect = [err, "Success Response"]

        res = execute_with_backoff(mock_func, max_retries=3, initial_delay=5)

        self.assertEqual(res, "Success Response")
        self.assertEqual(mock_func.call_count, 2)
        # Verify it slept for the initial_delay = 5s
        mock_sleep.assert_called_once_with(5)

    def test_execute_with_backoff_raises_non_rate_limit(self):
        from extractor.llm.llm_gateway import execute_with_backoff

        mock_func = MagicMock()
        # Simulate a 400 Bad Request error
        err = Exception("400 Bad Request. Invalid prompt.")
        mock_func.side_effect = [err]

        with self.assertRaises(Exception) as context:
            execute_with_backoff(mock_func, max_retries=3)

        self.assertEqual(str(context.exception), "400 Bad Request. Invalid prompt.")
        self.assertEqual(mock_func.call_count, 1)


class LLMGatewayVertexFallbackTestCase(TestCase):
    """Verifies that the LLM gateway successfully and gracefully falls back to Vertex AI upon AI Studio quota exhaustion."""

    def test_is_rate_limit_error(self):
        from extractor.llm.llm_gateway import is_rate_limit_error

        # APIError with 429
        err1 = Exception("Some message")
        err1.status_code = 429
        self.assertTrue(is_rate_limit_error(err1))

        # APIError with code = 429
        err2 = Exception("Some message")
        err2.code = 429
        self.assertTrue(is_rate_limit_error(err2))

        # Error message containing "resource_exhausted"
        self.assertTrue(is_rate_limit_error(Exception("Error: resource_exhausted")))
        self.assertTrue(is_rate_limit_error(Exception("Quota exceeded")))
        self.assertTrue(is_rate_limit_error(Exception("429 RESOURCE_EXHAUSTED")))

        # Normal non-rate-limit error
        self.assertFalse(is_rate_limit_error(Exception("400 Bad Request")))
        self.assertFalse(is_rate_limit_error(Exception("500 Internal Server Error")))

    @patch("extractor.llm.llm_transport.settings")
    @patch("extractor.llm.llm_gateway.os.getenv")
    @patch("google.genai.Client")
    def test_get_vertex_client_success(self, mock_client_init, mock_getenv, mock_settings):
        from extractor.llm.llm_gateway import get_vertex_client

        # Mock settings and env to provide project and location
        mock_settings.GCP_PROJECT = "my-test-project"
        mock_settings.GCP_REGION = "us-east4"
        mock_settings.VERTEX_API_KEY = None
        mock_getenv.side_effect = lambda key: None

        client = get_vertex_client()
        self.assertIsNotNone(client)
        mock_client_init.assert_called_once_with(vertexai=True, project="my-test-project", location="us-east4")

    @patch("extractor.llm.llm_transport.settings")
    @patch("extractor.llm.llm_gateway.os.getenv")
    @patch("google.genai.Client")
    def test_get_vertex_client_success_with_api_key(self, mock_client_init, mock_getenv, mock_settings):
        from extractor.llm.llm_gateway import get_vertex_client

        # Mock settings and env to provide project and location
        mock_settings.GCP_PROJECT = "my-test-project"
        mock_settings.GCP_REGION = "us-east4"
        mock_settings.VERTEX_API_KEY = "my-vertex-api-key"
        mock_getenv.side_effect = lambda key: None

        client = get_vertex_client()
        self.assertIsNotNone(client)
        mock_client_init.assert_called_once_with(vertexai=True, project="my-test-project", location="us-east4")

    @patch("extractor.llm.llm_transport.settings")
    @patch("extractor.llm.llm_gateway.os.getenv")
    def test_get_vertex_client_missing_config(self, mock_getenv, mock_settings):
        from extractor.llm.llm_gateway import get_vertex_client

        # Mock settings and env to not provide project
        mock_settings.GCP_PROJECT = None
        mock_getenv.return_value = None

        client = get_vertex_client()
        self.assertIsNone(client)

    @patch("extractor.llm.llm_transport.settings")
    @patch("extractor.llm.llm_gateway.os.getenv")
    @patch("google.genai.Client")
    def test_get_vertex_client_uses_gcp_project_id(self, mock_client_init, mock_getenv, mock_settings):
        from extractor.llm.llm_gateway import get_vertex_client

        mock_settings.GCP_PROJECT = None
        mock_settings.GCP_REGION = "asia-southeast1"
        mock_getenv.side_effect = lambda key: "project-from-gcp-id" if key == "GCP_PROJECT_ID" else None

        client = get_vertex_client()

        self.assertIsNotNone(client)
        mock_client_init.assert_called_once_with(
            vertexai=True, project="project-from-gcp-id", location="asia-southeast1"
        )

    @patch("extractor.llm.llm_gateway.get_vertex_client_for_location")
    @patch("time.sleep")
    def test_execute_generate_content_with_fallback_cascades_to_vertex(
        self, mock_sleep, mock_get_vertex_client_for_location
    ):
        from extractor.llm.llm_stages import execute_generate_content_with_fallback

        # Mock AI Studio client to raise a 429 Rate Limit error
        mock_ai_studio_client = MagicMock()
        err_429 = Exception("429 RESOURCE_EXHAUSTED")
        mock_ai_studio_client.models.generate_content.side_effect = err_429

        # Mock Vertex Client to succeed
        mock_vertex_client = MagicMock()
        mock_vertex_response = MagicMock()
        mock_vertex_client.models.generate_content.return_value = mock_vertex_response
        mock_get_vertex_client_for_location.return_value = mock_vertex_client

        response, model_used = execute_generate_content_with_fallback(
            client=mock_ai_studio_client,
            model_name="gemini-2.5-flash",
            contents=["Hello world"],
        )

        self.assertEqual(response, mock_vertex_response)
        self.assertEqual(model_used, "gemini-2.5-flash")
        self.assertEqual(mock_ai_studio_client.models.generate_content.call_count, 5)
        mock_vertex_client.models.generate_content.assert_called_once()

    @patch("extractor.llm.llm_gateway.get_vertex_client_for_location")
    @patch("time.sleep")
    def test_execute_generate_content_with_fallback_translates_files_for_vertex(
        self, mock_sleep, mock_get_vertex_client_for_location
    ):
        from extractor.llm.llm_stages import execute_generate_content_with_fallback

        class File:
            def __init__(self, uri, name):
                self.uri = uri
                self.name = name

        mock_file = File(uri="https://api.studio.google/files/123", name="test-file")

        # Mock AI Studio client to fail with 429
        mock_ai_studio_client = MagicMock()
        mock_ai_studio_client.models.generate_content.side_effect = Exception("429 RESOURCE_EXHAUSTED")

        mock_vertex_client = MagicMock()
        mock_vertex_response = MagicMock()
        mock_vertex_client.models.generate_content.return_value = mock_vertex_response
        mock_get_vertex_client_for_location.return_value = mock_vertex_client

        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as f:
            f.write(b"PDF-1.5 mock data")
            temp_path = f.name

        try:
            with patch("google.genai.types.Part.from_bytes") as mock_from_bytes:
                from google.genai import types

                mock_part = types.Part(inline_data=types.Blob(data=b"PDF-1.5 mock data", mime_type="application/pdf"))
                mock_from_bytes.return_value = mock_part

                response, _ = execute_generate_content_with_fallback(
                    client=mock_ai_studio_client,
                    model_name="gemini-2.5-flash",
                    contents=[mock_file, "Explain this pdf"],
                    file_path_for_vertex=temp_path,
                )

                self.assertEqual(response, mock_vertex_response)
                mock_from_bytes.assert_called_once_with(data=b"PDF-1.5 mock data", mime_type="application/pdf")

                called_args, called_kwargs = mock_vertex_client.models.generate_content.call_args
                sent_contents = called_kwargs.get("contents") or called_args[1]
                self.assertEqual(sent_contents[0], mock_part)
                self.assertEqual(sent_contents[1], "Explain this pdf")

        finally:
            os.unlink(temp_path)

    @patch("extractor.llm.llm_transport.settings")
    @patch("extractor.llm.llm_transport.get_vertex_client_for_location")
    @patch("google.genai.Client")
    @patch("time.sleep")
    def test_execute_embed_content_with_fallback_cascades(
        self, mock_sleep, mock_client_init, mock_get_vertex_client_for_location, mock_settings
    ):
        mock_settings.GEMINI_API_KEY = "valid-api-key"
        mock_settings.VERTEX_REGION_FALLBACK_CHAIN = ["r1", "r2", "r3", "r4"]
        from extractor.llm.llm_gateway import execute_embed_content_with_fallback

        # Mock Vertex Client to fail with 429 (forces fallback to AI Studio)
        mock_vertex_client = MagicMock()
        mock_vertex_client.models.embed_content.side_effect = Exception("429 RESOURCE_EXHAUSTED")
        mock_get_vertex_client_for_location.return_value = mock_vertex_client

        # Mock AI Studio client to succeed
        mock_ai_studio_client = MagicMock()
        mock_ai_studio_response = MagicMock()
        mock_ai_studio_client.models.embed_content.return_value = mock_ai_studio_response
        mock_client_init.return_value = mock_ai_studio_client

        # Execute embedding content
        response = execute_embed_content_with_fallback(
            model_name="text-embedding-004",
            contents=["some text to embed"],
        )

        self.assertEqual(response, mock_ai_studio_response)
        # regions in fallback chain * 5 retry attempts per region — the count
        # must derive from the MOCKED chain: reading the real settings here
        # passed only while the production default happened to be 4 entries.
        self.assertEqual(
            mock_vertex_client.models.embed_content.call_count, len(mock_settings.VERTEX_REGION_FALLBACK_CHAIN) * 5
        )
        mock_ai_studio_client.models.embed_content.assert_called_once()

    @patch("extractor.llm.llm_transport.settings")
    @patch("extractor.llm.llm_transport.get_vertex_client_for_location")
    @patch("google.genai.Client")
    @patch("time.sleep")
    def test_embed_cascade_stops_region_iteration_on_quota_cap(
        self, mock_sleep, mock_client_init, mock_get_vertex_client_for_location, mock_settings
    ):
        """Quota caps are project-wide: every region shares the budget, so the
        cascade must stop after the first region instead of burning the whole
        region x backoff matrix — while still reaching AI Studio, whose key
        quota is independent."""
        mock_settings.GEMINI_API_KEY = "valid-api-key"
        mock_settings.VERTEX_REGION_FALLBACK_CHAIN = ["r1", "r2", "r3", "r4"]
        from extractor.llm.llm_gateway import execute_embed_content_with_fallback

        mock_vertex_client = MagicMock()
        mock_vertex_client.models.embed_content.side_effect = Exception("429 daily quota exhausted for this project")
        mock_get_vertex_client_for_location.return_value = mock_vertex_client

        mock_ai_studio_client = MagicMock()
        mock_ai_studio_response = MagicMock()
        mock_ai_studio_client.models.embed_content.return_value = mock_ai_studio_response
        mock_client_init.return_value = mock_ai_studio_client

        response = execute_embed_content_with_fallback(model_name="text-embedding-004", contents=["text"])

        self.assertEqual(response, mock_ai_studio_response)
        # One region, one attempt (backoff re-raises quota caps immediately),
        # never the full region x backoff matrix.
        self.assertEqual(mock_vertex_client.models.embed_content.call_count, 1)
        mock_ai_studio_client.models.embed_content.assert_called_once()

    @patch("extractor.llm.llm_transport.settings")
    @patch("extractor.llm.llm_transport.get_vertex_client_for_location")
    @patch("google.genai.Client")
    @patch("time.sleep")
    def test_embed_cascade_stops_region_iteration_on_terminal_client_error(
        self, mock_sleep, mock_client_init, mock_get_vertex_client_for_location, mock_settings
    ):
        """Terminal 4xx input errors cannot heal across regions; iterating the
        matrix multiplies latency per embed call with zero recovery chance."""
        mock_settings.GEMINI_API_KEY = ""
        mock_settings.VERTEX_REGION_FALLBACK_CHAIN = ["r1", "r2", "r3", "r4"]
        from extractor.llm.llm_gateway import execute_embed_content_with_fallback

        terminal_err = Exception("bad input")
        terminal_err.status_code = 400
        mock_vertex_client = MagicMock()
        mock_vertex_client.models.embed_content.side_effect = terminal_err
        mock_get_vertex_client_for_location.return_value = mock_vertex_client

        with self.assertRaises(RuntimeError):
            execute_embed_content_with_fallback(model_name="text-embedding-004", contents=["text"])

        self.assertEqual(mock_vertex_client.models.embed_content.call_count, 1)


class VertexChainCompositionTestCase(SimpleTestCase):
    """Production default chain shape invariants (env override replaces wholesale)."""

    def test_default_chain_terminates_with_global_backstop(self):
        """The gemini-3.x successor family is global-endpoint-only in most
        geographies (live-probed 2026-12-20: 3.8-flash and 3.5-flash-lite 404
        in asia-southeast1/europe-west9/europe-west4/us-central1/us-east1).
        Once configured models migrate to 3.x, a chain without a terminal
        "global" entry fails extraction terminally after all regional legs
        404. The backstop must stay LAST: residency-preferred regions must be
        exhausted before accepting unconstrained processing location."""
        from django.conf import settings

        chain = settings.VERTEX_REGION_FALLBACK_CHAIN
        self.assertEqual(chain[-1], "global")
        self.assertEqual(chain.count("global"), 1)
