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
            model_name="gemini-3.8-flash",
            contents=["Hello world"],
        )

        self.assertEqual(response, mock_vertex_response)
        self.assertEqual(model_used, "gemini-3.8-flash")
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


class FlexTierTransportTests(SimpleTestCase):
    """Flex inference lane pins (live-probe-verified mechanism, 2026-12-21:
    global-endpoint header lane serves ON_DEMAND_FLEX on gemini-3.5-flash-lite)."""

    def test_flex_client_binds_global_endpoint_with_flex_header(self):
        from extractor.llm import llm_transport

        captured = {}

        def fake_client(**kwargs):
            captured.update(kwargs)
            return object()

        with (
            patch.dict("os.environ", {"GCP_PROJECT": "proj-1"}),
            patch("extractor.llm.llm_transport.genai.Client", side_effect=fake_client),
        ):
            client = llm_transport.get_vertex_flex_client()
        self.assertIsNotNone(client)
        self.assertEqual(captured["location"], "global")
        headers = captured["http_options"].headers
        self.assertEqual(headers[llm_transport.FLEX_REQUEST_TYPE_HEADER], "flex")

    def test_flex_client_refuses_when_operator_removed_global_from_chain(self):
        """Residency contract: an operator who removed global from
        VERTEX_REGION_FALLBACK_CHAIN made a placement decision the flex lane
        must not override — generation-pinned object URLs, OCR bytes, and
        refinement text submitted to global cannot be retracted by falling
        back afterward."""
        from extractor.llm import llm_transport

        with (
            patch.dict("os.environ", {"GCP_PROJECT": "proj-1"}),
            patch(
                "extractor.llm.llm_transport.vertex_region_fallback_chain",
                return_value=["asia-southeast1", "europe-west9"],
            ),
        ):
            self.assertIsNone(llm_transport.get_vertex_flex_client())

    def test_flex_client_constructible_when_global_in_chain(self):
        from extractor.llm import llm_transport

        with (
            patch.dict("os.environ", {"GCP_PROJECT": "proj-1"}),
            patch(
                "extractor.llm.llm_transport.vertex_region_fallback_chain",
                return_value=["asia-southeast1", "global"],
            ),
            patch("extractor.llm.llm_transport.genai.Client", side_effect=lambda **kw: object()),
        ):
            self.assertIsNotNone(llm_transport.get_vertex_flex_client())

    def test_flex_client_none_without_project(self):
        from extractor.llm import llm_transport

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("extractor.llm.llm_transport.settings") as mock_settings,
        ):
            mock_settings.GCP_PROJECT = None
            self.assertIsNone(llm_transport.get_vertex_flex_client())

    def test_usage_traffic_type_reads_enum_value_not_qualified_str(self):
        """The SDK enum str() is 'TrafficType.ON_DEMAND_FLEX' — comparing it
        directly never matches, which would silently bill flex lanes at full
        price in the ledger exactly where the discount lands."""
        from google.genai import types as genai_types

        from extractor.llm import llm_transport

        response = MagicMock()
        response.usage_metadata.traffic_type = genai_types.TrafficType.ON_DEMAND_FLEX
        self.assertEqual(llm_transport.usage_traffic_type(response), "ON_DEMAND_FLEX")
        response.usage_metadata.traffic_type = "ON_DEMAND"
        self.assertEqual(llm_transport.usage_traffic_type(response), "ON_DEMAND")
        response.usage_metadata.traffic_type = None
        self.assertEqual(llm_transport.usage_traffic_type(response), "")
        del response.usage_metadata
        self.assertEqual(llm_transport.usage_traffic_type(response), "")

    def test_flex_served_cost_is_half_of_standard(self):
        from extractor.llm.llm_pricing import calculate_gemini_cost

        standard = calculate_gemini_cost("gemini-3.5-flash-lite", 1000000, 100000)
        flexed = calculate_gemini_cost("gemini-3.5-flash-lite", 1000000, 100000, served_flex=True)
        self.assertEqual(flexed * 2, standard)
        self.assertGreater(standard, 0)

    def test_flex_multiplier_applies_to_realtime_rates_in_per_token_units(self):
        """Realtime rates are per-token; the flex halving must survive the
        per-million normalization (unit-conflation regression pin)."""
        from decimal import Decimal

        from extractor.llm.llm_pricing import calculate_gemini_cost

        # $0.30/1M input == 3e-7 per token; $2.50/1M output == 2.5e-6 per token.
        rt = (Decimal("0.0000003"), Decimal("0.0000025"))
        with patch("extractor.llm.llm_pricing.resolve_realtime_pricing", return_value=rt):
            standard = calculate_gemini_cost("gemini-3.5-flash-lite", 1000000, 100000)
            flexed = calculate_gemini_cost("gemini-3.5-flash-lite", 1000000, 100000, served_flex=True)
        # 1M in * 3e-7 + 100k out * 2.5e-6 = 0.30 + 0.25 = 0.55
        self.assertAlmostEqual(float(standard), 0.55, places=6)
        self.assertAlmostEqual(float(flexed), 0.275, places=6)


class FlexFirstGenerationTests(SimpleTestCase):
    """Flex-first ordering pins for the async generation lanes."""

    def _run_lane(self, flex_first, flex_behavior="success"):
        from extractor.llm import llm_stages

        calls = []

        class _FlexModels:
            def generate_content(self, model=None, contents=None, config=None):
                calls.append(("flex", model))
                if flex_behavior == "shed":
                    raise RuntimeError("429 resource exhausted: flex capacity shed")
                resp = MagicMock()
                resp.text = "flex-output"
                return resp

        flex_client = MagicMock()
        flex_client.models = _FlexModels()

        primary = MagicMock()

        def primary_generate(model=None, contents=None, config=None):
            calls.append(("primary", model))
            resp = MagicMock()
            resp.text = "primary-output"
            return resp

        primary.models.generate_content = primary_generate
        return calls, flex_client, primary, llm_stages

    def test_flex_first_precedes_standard_for_async_lanes(self):
        calls, flex_client, primary, llm_stages = self._run_lane(flex_first=True)
        with (
            patch("extractor.llm.llm_gateway.get_vertex_flex_client", return_value=flex_client),
            patch.object(llm_stages, "_llm") as mock_llm,
        ):
            mock_llm.get_vertex_flex_client.return_value = flex_client
            mock_llm.resolve_model_name.side_effect = lambda m: m
            mock_llm.MODEL_GEMINI_FLASH = "gemini-3.8-flash"
            mock_llm.MODEL_GEMINI_FLASH_LITE = "gemini-3.5-flash-lite"
            mock_llm.is_cascadable_error.return_value = False
            with patch.object(llm_stages, "_attempt_generate_content") as mock_primary:
                outcome = llm_stages.execute_generate_content_with_fallback(
                    primary, "gemini-3.5-flash-lite", contents=["x"], flex_first=True
                )
        self.assertEqual(calls[0][0], "flex", f"flex did not lead: {calls}")
        self.assertEqual(outcome.response.text, "flex-output")
        mock_primary.assert_not_called()

    def test_flex_shedding_falls_through_to_standard_path(self):
        calls, flex_client, primary, llm_stages = self._run_lane(flex_first=True, flex_behavior="shed")
        with patch.object(llm_stages, "_llm") as mock_llm:
            mock_llm.get_vertex_flex_client.return_value = flex_client
            mock_llm.resolve_model_name.side_effect = lambda m: m
            mock_llm.MODEL_GEMINI_FLASH = "gemini-3.8-flash"
            mock_llm.MODEL_GEMINI_FLASH_LITE = "gemini-3.5-flash-lite"
            mock_llm.is_cascadable_error.return_value = True
            with patch.object(llm_stages, "_attempt_generate_content") as mock_primary:
                from extractor.llm.llm_results import GenerateContentOutcome

                primary_resp = MagicMock()
                primary_resp.text = "primary-output"
                mock_primary.return_value = GenerateContentOutcome(primary_resp, "gemini-3.5-flash-lite")
                outcome = llm_stages.execute_generate_content_with_fallback(
                    primary, "gemini-3.5-flash-lite", contents=["x"], flex_first=True
                )
        self.assertEqual(calls[0][0], "flex")
        mock_primary.assert_called_once()
        self.assertEqual(outcome.response.text, "primary-output")

    def test_interactive_default_never_constructs_flex_client(self):
        """Interactive lanes (RAG, quiz) must not pay flex latency: without the
        explicit opt-in the flex client is never even constructed."""
        _, flex_client, primary, llm_stages = self._run_lane(flex_first=False)
        with patch.object(llm_stages, "_llm") as mock_llm:
            mock_llm.get_vertex_flex_client.return_value = flex_client
            mock_llm.resolve_model_name.side_effect = lambda m: m
            mock_llm.MODEL_GEMINI_FLASH = "gemini-3.8-flash"
            mock_llm.MODEL_GEMINI_FLASH_LITE = "gemini-3.5-flash-lite"
            with patch.object(llm_stages, "_attempt_generate_content") as mock_primary:
                from extractor.llm.llm_results import GenerateContentOutcome

                primary_resp = MagicMock()
                primary_resp.text = "primary-output"
                mock_primary.return_value = GenerateContentOutcome(primary_resp, "gemini-3.5-flash-lite")
                llm_stages.execute_generate_content_with_fallback(primary, "gemini-3.5-flash-lite", contents=["x"])
        mock_llm.get_vertex_flex_client.assert_not_called()

    def test_abnormal_finish_propagates_instead_of_standard_fallthrough(self):
        """Fq (round-1 on #577): an input-shaped rejection must not convert
        into a second billed generation at standard tier — same model and
        config deterministically reproduce the termination."""
        from extractor.llm.llm_transport import AbnormalFinishError

        calls, flex_client, primary, llm_stages = self._run_lane(flex_first=True)

        class _RejectingModels:
            def generate_content(self, model=None, contents=None, config=None):
                calls.append(("flex", model))
                raise AbnormalFinishError(
                    "flex truncated", input_tokens=10, output_tokens=5, finish_reason="MAX_TOKENS"
                )

        flex_client.models = _RejectingModels()
        with patch.object(llm_stages, "_llm") as mock_llm:
            mock_llm.get_vertex_flex_client.return_value = flex_client
            mock_llm.resolve_model_name.side_effect = lambda m: m
            mock_llm.MODEL_GEMINI_FLASH = "gemini-3.8-flash"
            mock_llm.MODEL_GEMINI_FLASH_LITE = "gemini-3.5-flash-lite"
            with (
                patch.object(llm_stages, "_attempt_generate_content") as mock_primary,
                self.assertRaises(AbnormalFinishError),
            ):
                llm_stages.execute_generate_content_with_fallback(
                    primary, "gemini-3.5-flash-lite", contents=["x"], flex_first=True
                )
        mock_primary.assert_not_called()


class FinishReasonValidationTests(TestCase):
    """Round-9 R9-5 / lens B2: truncated generations must never be consumed as
    complete — response.text concatenates partial output, and permanent OCR /
    refinement caches would otherwise freeze the truncation forever."""

    @staticmethod
    def _response_with_reason(reason_name):
        from unittest.mock import MagicMock

        response = MagicMock()
        candidate = MagicMock()
        if reason_name is None:
            candidate.finish_reason = None
        else:
            import types as _t

            candidate.finish_reason = _t.SimpleNamespace(name=reason_name)
        response.candidates = [candidate]
        return response

    def test_stop_and_absent_reasons_pass(self):
        from extractor.llm.llm_transport import raise_if_truncated

        raise_if_truncated(self._response_with_reason("STOP"), "lane")
        raise_if_truncated(self._response_with_reason(None), "lane")

    def test_max_tokens_raises(self):
        from extractor.llm.llm_transport import GeminiProcessingError, raise_if_truncated

        with self.assertRaises(GeminiProcessingError) as ctx:
            raise_if_truncated(self._response_with_reason("MAX_TOKENS"), "lane")
        self.assertIn("MAX_TOKENS", str(ctx.exception))

    def test_safety_and_malformed_raise(self):
        from extractor.llm.llm_transport import GeminiProcessingError, raise_if_truncated

        for reason in ("SAFETY", "RECITATION", "MALFORMED_FUNCTION_CALL"):
            with self.assertRaises(GeminiProcessingError, msg=reason):
                raise_if_truncated(self._response_with_reason(reason), "lane")

    def test_extraction_tolerates_broken_shapes(self):
        from extractor.llm.llm_transport import extract_finish_reason

        self.assertEqual(extract_finish_reason(None), "")
        self.assertEqual(extract_finish_reason(object()), "")

    def test_real_enum_shape_extracts(self):
        from google.genai import types

        from extractor.llm.llm_transport import extract_finish_reason

        self.assertEqual(extract_finish_reason(self._response_with_reason("MAX_TOKENS")), "MAX_TOKENS")
        # The SDK enum exposes .name — confirm the attribute contract the
        # extraction relies on actually exists on the real type.
        self.assertEqual(types.FinishReason.MAX_TOKENS.name, "MAX_TOKENS")


class ModelCascadeRestorationTests(TestCase):
    """Round-13 F1: the multi-model cascade and OpenRouter failover must be
    reachable. The pre-fix shape collapsed every per-model failure into a
    plain RuntimeError wrapper, which is_cascadable_error always judged
    terminal — the cascade re-raised on the FIRST model and the OpenRouter
    leg was dead code."""

    @staticmethod
    def _cascadable_error():
        err = Exception("503 service unavailable")
        err.status_code = 503
        return err

    @staticmethod
    def _terminal_error():
        err = Exception("400 invalid argument")
        err.status_code = 400
        return err

    @patch("extractor.llm.llm_transport._try_ai_studio_fallback")
    @patch("extractor.llm.llm_transport._try_vertex_fallback_chain")
    def test_cascadable_failure_attempts_next_model(self, mock_vertex, mock_studio):
        from extractor.llm.llm_transport import _try_direct_gemini_models

        mock_vertex.return_value = (None, self._cascadable_error())
        mock_studio.return_value = (None, self._cascadable_error())

        success = MagicMock()
        call_count = {"vertex": 0}

        def vertex_side_effect(model_name, contents, config):
            call_count["vertex"] += 1
            if call_count["vertex"] >= 2:
                return success, None
            return None, self._cascadable_error()

        mock_vertex.side_effect = vertex_side_effect

        response, _err = _try_direct_gemini_models("p", None, None, ["model-a", "model-b"])
        self.assertIs(response, success)
        self.assertEqual(call_count["vertex"], 2)

    @patch("extractor.llm.llm_transport._try_ai_studio_fallback")
    @patch("extractor.llm.llm_transport._try_vertex_fallback_chain")
    def test_terminal_failure_does_not_cascade(self, mock_vertex, mock_studio):
        from extractor.llm.llm_transport import _try_direct_gemini_models

        mock_vertex.return_value = (None, self._terminal_error())
        mock_studio.return_value = (None, self._terminal_error())

        with self.assertRaises(Exception) as ctx:
            _try_direct_gemini_models("p", None, None, ["model-a", "model-b"])
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)
        # The terminal verdict stops at the first model — cascading a
        # request-deterministic rejection burns quota for nothing.
        self.assertEqual(mock_vertex.call_count, 1)

    @patch("extractor.llm.llm_transport._try_ai_studio_fallback")
    @patch("extractor.llm.llm_transport._try_vertex_fallback_chain")
    def test_all_models_exhausted_returns_last_error_for_openrouter_leg(self, mock_vertex, mock_studio):
        """When every model fails cascadably the loop must exhaust the list and
        RETURN (None, last_error) — the pre-fix shape raised instead, stranding
        the OpenRouter failover in call_gemini_with_fallback as dead code."""
        from extractor.llm.llm_transport import _try_direct_gemini_models

        mock_vertex.return_value = (None, self._cascadable_error())
        mock_studio.return_value = (None, self._cascadable_error())

        response, last_error = _try_direct_gemini_models("p", None, None, ["model-a", "model-b"])
        self.assertIsNone(response)
        self.assertIsNotNone(last_error)
        self.assertEqual(mock_vertex.call_count, 2)

    @patch("extractor.llm.llm_transport._try_ai_studio_fallback")
    @patch("extractor.llm.llm_transport._try_vertex_fallback_chain")
    def test_mixed_verdicts_prefer_availability(self, mock_vertex, mock_studio):
        """A terminal verdict in one pathway must not veto the cascade when the
        other pathway failed cascadably — validation differs across models, so
        one provider's 400 is not proof the next model cannot serve."""
        from extractor.llm.llm_transport import _try_direct_gemini_models

        mock_vertex.return_value = (None, self._terminal_error())
        mock_studio.return_value = (None, self._cascadable_error())

        success = MagicMock()
        state = {"n": 0}

        def vertex_side_effect(model_name, contents, config):
            state["n"] += 1
            if state["n"] >= 2:
                return success, None
            return None, self._terminal_error()

        mock_vertex.side_effect = vertex_side_effect

        response, _err = _try_direct_gemini_models("p", None, None, ["model-a", "model-b"])
        self.assertIs(response, success)
        self.assertEqual(state["n"], 2)

    @patch("extractor.llm.llm_transport._try_ai_studio_fallback")
    @patch("extractor.llm.llm_transport._try_vertex_fallback_chain")
    def test_unconfigured_pathways_still_raise_wrapper(self, mock_vertex, mock_studio):
        """No clients configured at all is a configuration failure, not a
        provider failure — the indeterminate wrapper remains correct there."""
        from extractor.llm.llm_transport import _try_direct_gemini_models

        mock_vertex.return_value = (None, None)
        mock_studio.return_value = (None, None)

        with self.assertRaises(RuntimeError) as ctx:
            _try_direct_gemini_models("p", None, None, ["model-a"])
        self.assertIn("exhausted", str(ctx.exception))


class StreamFinishReasonTests(TestCase):
    """Round-13 F2: a stream ending cleanly with MAX_TOKENS/SAFETY carries no
    exception — the finish reason on the chunk is the only truncation signal,
    and the sink flag is what keeps the partial answer out of the stream cache."""

    @staticmethod
    def _chunk(text, reason_name=None, usage=None):
        chunk = MagicMock()
        chunk.text = text
        candidate = MagicMock()
        if reason_name is None:
            candidate.finish_reason = None
        else:
            import types as _t

            candidate.finish_reason = _t.SimpleNamespace(name=reason_name)
        chunk.candidates = [candidate]
        chunk.usage_metadata = usage
        return chunk

    def test_abnormal_finish_marks_sink_truncated(self):
        from extractor.llm.llm_transport import _capture_stream_usage

        sink = {}
        _capture_stream_usage(sink, self._chunk("partial answer", "MAX_TOKENS"))
        self.assertTrue(sink.get("truncated"))

    def test_stop_finish_does_not_mark(self):
        from extractor.llm.llm_transport import _capture_stream_usage

        sink = {}
        _capture_stream_usage(sink, self._chunk("complete answer", "STOP"))
        self.assertFalse(sink.get("truncated", False))

    def test_absent_reason_does_not_mark(self):
        from extractor.llm.llm_transport import _capture_stream_usage

        sink = {}
        _capture_stream_usage(sink, self._chunk("intermediate"))
        self.assertFalse(sink.get("truncated", False))

    def test_safety_finish_marks_truncated(self):
        from extractor.llm.llm_transport import _capture_stream_usage

        sink = {}
        _capture_stream_usage(sink, self._chunk("blocked", "SAFETY"))
        self.assertTrue(sink.get("truncated"))
