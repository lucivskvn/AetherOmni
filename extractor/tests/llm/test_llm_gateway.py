import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import httpx
from django.test import TestCase, override_settings

from extractor.llm.llm_gateway import (
    BudgetExceededException,
    GeminiProcessingError,
    UnifiedResponse,
    calculate_embedding_cost,
    calculate_gemini_cost,
    calculate_openrouter_cost,
    call_openrouter,
    enforce_monthly_budget,
    execute_embed_content_with_fallback,
    execute_with_backoff,
    extract_retry_delay,
    fetch_realtime_model_pricing,
    generate_llm_stream_unified,
    is_quota_cap_error,
    is_rate_limit_error,
    parse_refinement_output,
)
from extractor.llm.llm_pricing import _estimate_embedding_tokens
from extractor.llm.llm_stages import generate_query_embedding


class LLMGatewayTestCase(TestCase):
    """Verifies LLM Gateway helper methods, budget limits, and cost calculations."""

    def setUp(self):
        # The pricing-fetch negative-cache timestamp is module-global; reset it
        # so each test observes a clean fetch backoff window.
        import extractor.llm.llm_pricing as llm_pricing

        llm_pricing._pricing_fetch_failed_at = 0.0

    def test_unified_response_properties(self):
        resp = UnifiedResponse(
            text="Hello World",
            input_tokens=100,
            output_tokens=50,
            cost_usd=Decimal("0.0015"),
            model_used="gemini-2.5-flash",
        )
        self.assertEqual(resp.input_tokens, 100)
        self.assertEqual(resp.output_tokens, 50)
        self.assertEqual(resp.cost_usd, Decimal("0.0015"))
        self.assertEqual(resp.text, "Hello World")
        self.assertEqual(resp.model_used, "gemini-2.5-flash")

    def test_calculate_gemini_cost(self):
        cost = calculate_gemini_cost("gemini-2.5-flash", 1000, 500)
        self.assertGreater(cost, Decimal("0"))
        self.assertIsInstance(cost, Decimal)

    def test_calculate_openrouter_cost(self):
        cost = calculate_openrouter_cost("google/gemini-2.5-flash", 1000, 500)
        self.assertGreater(cost, Decimal("0"))
        self.assertIsInstance(cost, Decimal)

    @patch("extractor.llm.llm_pricing.fetch_realtime_model_pricing")
    def test_resolve_pricing_never_binds_paid_model_to_free_variant(self, mock_fetch):
        from extractor.llm.llm_gateway import resolve_realtime_pricing

        mock_fetch.return_value = {
            "google/gemma-3-27b-it:free": {"prompt": Decimal("0"), "completion": Decimal("0")},
            "google/gemma-3-27b-it": {"prompt": Decimal("0.000001"), "completion": Decimal("0.000002")},
        }
        prompt_rate, completion_rate = resolve_realtime_pricing("gemma-3-27b")
        self.assertEqual(prompt_rate, Decimal("0.000001"))
        self.assertEqual(completion_rate, Decimal("0.000002"))

    @patch("extractor.llm.llm_pricing.fetch_realtime_model_pricing")
    def test_resolve_pricing_prefers_most_specific_soft_match(self, mock_fetch):
        from extractor.llm.llm_gateway import resolve_realtime_pricing

        mock_fetch.return_value = {
            "google/gemini-3.5-flash-lite": {"prompt": Decimal("0.0000001"), "completion": Decimal("0.0000004")},
            "google/gemini-3.5-flash": {"prompt": Decimal("0.0000015"), "completion": Decimal("0.000009")},
        }
        prompt_rate, _ = resolve_realtime_pricing("gemini-3.5")
        self.assertEqual(prompt_rate, Decimal("0.0000015"))

    def test_is_rate_limit_error(self):
        err_429 = Exception("429 Too Many Requests")
        err_quota = Exception("ResourceHasBeenExhausted: quota exceeded")
        err_generic = Exception("Internal Server Error")

        self.assertTrue(is_rate_limit_error(err_429))
        self.assertTrue(is_rate_limit_error(err_quota))
        self.assertFalse(is_rate_limit_error(err_generic))

    def test_extract_retry_delay(self):
        err = Exception("Please retry in 12.5s")
        delay = extract_retry_delay(err)
        self.assertEqual(delay, 12.5)

        err_json = Exception('"retryDelay": "15s"')
        self.assertEqual(extract_retry_delay(err_json), 15.0)

        err_no_delay = Exception("Generic error with no delay")
        self.assertIsNone(extract_retry_delay(err_no_delay))

    def test_refinement_output_preserves_markdown_headings_before_qa_block(self):
        # Regression: a blanket `\n#...` strip deleted every heading line
        # before the Q&A fence even though the refinement prompt mandates
        # "# / ## / ###" hierarchy headings — curated documents lost all
        # section structure whenever a Q&A dataset was extracted.
        refined_text, yaml_block, qa_list = parse_refinement_output(
            'Introduction\n# Model-generated heading\nDetails\n```json\n[{"question": "Q", "answer": "A"}]\n```'
        )

        self.assertEqual(refined_text, "Introduction\n# Model-generated heading\nDetails")
        self.assertEqual(yaml_block, "")
        self.assertEqual(qa_list, [{"question": "Q", "answer": "A"}])

    @patch("extractor.models.MonthlySpendLog.total_for_month_detail", return_value=(Decimal("1.00"), True))
    @patch("extractor.models.SourceDocument.objects.filter")
    @patch("extractor.models.SystemSettings.get_or_create_settings")
    @override_settings(SURREALDB_OFFLINE=True)
    def test_check_budget_under_limit(self, mock_settings, mock_filter, mock_spend):
        mock_settings_obj = MagicMock()
        mock_settings_obj.monthly_budget_usd = Decimal("10.00")
        mock_settings.return_value = mock_settings_obj

        mock_aggregate = MagicMock()
        mock_aggregate.aggregate.return_value = {"total": Decimal("2.50")}
        mock_filter.return_value = mock_aggregate

        # Should pass cleanly without raising exception
        enforce_monthly_budget()

    @patch("extractor.models.MonthlySpendLog.total_for_month_detail", return_value=(Decimal("5.00"), True))
    @patch("extractor.models.SourceDocument.objects.filter")
    @patch("extractor.models.SystemSettings.get_or_create_settings")
    @override_settings(SURREALDB_OFFLINE=True)
    def test_check_budget_exceeded(self, mock_settings, mock_filter, mock_spend):
        mock_settings_obj = MagicMock()
        mock_settings_obj.monthly_budget_usd = Decimal("5.00")
        mock_settings.return_value = mock_settings_obj

        mock_aggregate = MagicMock()
        mock_aggregate.aggregate.return_value = {"total": Decimal("10.00")}
        mock_filter.return_value = mock_aggregate

        with self.assertRaises(BudgetExceededException):
            enforce_monthly_budget()

    @patch("extractor.models.MonthlySpendLog.total_for_month_detail", return_value=(Decimal("4.00"), True))
    @patch("extractor.models.SourceDocument.objects.filter")
    @patch("extractor.models.SystemSettings.get_or_create_settings")
    @override_settings(SURREALDB_OFFLINE=True)
    def test_check_budget_exceeded_with_deleted_documents(self, mock_settings, mock_filter, mock_spend):
        """Test that spend from deleted documents (flushed to MonthlySpendLog) causes budget limit exception when combined with live spend."""
        mock_settings_obj = MagicMock()
        mock_settings_obj.monthly_budget_usd = Decimal("5.00")
        mock_settings.return_value = mock_settings_obj

        mock_aggregate = MagicMock()
        mock_aggregate.aggregate.return_value = {"total": Decimal("1.50")}
        mock_filter.return_value = mock_aggregate

        with self.assertRaises(BudgetExceededException):
            enforce_monthly_budget()

    @patch("extractor.models.MonthlySpendLog.total_for_month_detail", return_value=(Decimal("0"), False))
    @patch("extractor.surreal_db.run")
    @override_settings(SURREALDB_OFFLINE=False)
    def test_check_budget_fails_closed_on_incomplete_spend_read(self, mock_run, mock_spend):
        # A spend leg that could not be read undercounts the monthly total;
        # the shared snapshot marks the read incomplete and the gate must
        # fail closed rather than treat the partial total as authoritative.
        mock_run.return_value = [{"result": {"live_spent": 0.0, "deleted_spent": 0.0, "cap": 10.0}}]
        with self.assertRaises(RuntimeError):
            enforce_monthly_budget()

    @patch("extractor.models.MonthlySpendLog.total_for_month_detail", return_value=(Decimal("0"), True))
    @patch("extractor.surreal_db.run")
    @override_settings(SURREALDB_OFFLINE=False)
    def test_check_budget_fails_closed_on_malformed_result(self, mock_run, mock_spend):
        mock_run.return_value = [{"result": {"unexpected": True}}]
        with self.assertRaises(RuntimeError):
            enforce_monthly_budget()

    @patch("extractor.models.MonthlySpendLog.total_for_month_detail", return_value=(Decimal("0"), True))
    @patch("extractor.surreal_db.run")
    @override_settings(SURREALDB_OFFLINE=False)
    def test_check_budget_honors_zero_cap(self, mock_run, mock_spend):
        mock_run.return_value = [{"result": {"live_spent": 0.0, "deleted_spent": 0.0, "cap": 0}}]
        with self.assertRaises(BudgetExceededException):
            enforce_monthly_budget()

    @patch("extractor.models.MonthlySpendLog.total_for_month_detail", return_value=(Decimal("0"), True))
    @patch("extractor.surreal_db.run")
    @override_settings(SURREALDB_OFFLINE=False)
    def test_check_budget_excludes_reconciliations_for_live_documents(self, mock_run, mock_spend):
        """A committed spend flush followed by a rolled-back delete leaves a
        reconciliation row for a still-live document; the budget transaction
        must not count it alongside the live leg (double-count)."""
        mock_run.return_value = [{"result": {"live_spent": 0.0, "deleted_spent": 0.0, "cap": 10.0}}]
        enforce_monthly_budget()
        sql = mock_run.call_args[0][0]
        self.assertIn("SELECT VALUE doc_uuid FROM documents", sql)
        self.assertIn("doc_uuid NOTINSIDE $live_doc_uuids", sql)

    @patch("extractor.llm.llm_pricing.get_cached_realtime_pricing", return_value=None)
    @patch("extractor.http_utils.request")
    def test_fetch_realtime_model_pricing_success(self, mock_request, mock_get_cached):
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "data": [
                {
                    "id": "google/gemini-2.5-flash",
                    "pricing": {"prompt": "0.00000015", "completion": "0.00000060"},
                }
            ]
        }
        mock_response.content = json.dumps(
            {
                "data": [
                    {
                        "id": "google/gemini-2.5-flash",
                        "pricing": {"prompt": "0.00000015", "completion": "0.00000060"},
                    }
                ]
            }
        ).encode("utf-8")
        mock_request.return_value = mock_response

        pricing = fetch_realtime_model_pricing()

        mock_request.assert_called_once_with(
            "GET",
            "https://openrouter.ai/api/v1/models",
            headers={"User-Agent": "KORDA-Platform/1.5", "HTTP-Referer": "https://korda.app"},
            timeout=5.0,
        )
        self.assertIsNotNone(pricing)
        self.assertIn("google/gemini-2.5-flash", pricing)
        self.assertEqual(pricing["google/gemini-2.5-flash"]["prompt"], Decimal("0.00000015"))
        self.assertEqual(pricing["google/gemini-2.5-flash"]["completion"], Decimal("0.00000060"))

    @patch("extractor.llm.llm_pricing.get_cached_realtime_pricing")
    @patch("extractor.http_utils.request")
    def test_fetch_realtime_model_pricing_cached(self, mock_request, mock_get_cached):
        cached_data = {"test-model": {"prompt": Decimal("0.001"), "completion": Decimal("0.002")}}
        mock_get_cached.return_value = cached_data

        pricing = fetch_realtime_model_pricing()

        mock_get_cached.assert_called_once()
        mock_request.assert_not_called()
        self.assertEqual(pricing, cached_data)

    @patch("extractor.llm.llm_pricing.get_cached_realtime_pricing", return_value=None)
    @patch("extractor.http_utils.request", side_effect=httpx.HTTPError("Request failed"))
    def test_fetch_realtime_model_pricing_http_error(self, mock_request, mock_get_cached):
        pricing = fetch_realtime_model_pricing()

        mock_request.assert_called_once_with(
            "GET",
            "https://openrouter.ai/api/v1/models",
            headers={"User-Agent": "KORDA-Platform/1.5", "HTTP-Referer": "https://korda.app"},
            timeout=5.0,
        )
        self.assertIsNone(pricing)

    @patch("extractor.llm.llm_pricing.get_cached_realtime_pricing", return_value=None)
    @patch("extractor.http_utils.request")
    def test_fetch_realtime_model_pricing_non200_arms_negative_cache(self, mock_request, mock_get_cached):
        """HTTP error statuses must arm the same negative cache as transport
        errors, otherwise every cost calculation blocks on a fresh 5s request
        while the pricing endpoint stays degraded."""
        req = httpx.Request("GET", "https://openrouter.ai/api/v1/models")
        mock_request.side_effect = httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req))

        self.assertIsNone(fetch_realtime_model_pricing())
        self.assertIsNone(fetch_realtime_model_pricing())
        mock_request.assert_called_once()

    @patch("extractor.llm.llm_pricing.get_cached_realtime_pricing", return_value=None)
    @patch("extractor.http_utils.request")
    def test_fetch_realtime_model_pricing_empty_map_arms_negative_cache(self, mock_request, mock_get_cached):
        """A 200 payload with zero usable rates must arm the negative cache:
        an empty map is falsy so it never hits the cache reads, and caching it
        would leave every cost calculation blocking on a fresh 5s fetch."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"data": []}
        mock_response.content = json.dumps({"data": []}).encode("utf-8")
        mock_request.return_value = mock_response

        self.assertIsNone(fetch_realtime_model_pricing())
        self.assertIsNone(fetch_realtime_model_pricing())
        mock_request.assert_called_once()

    def testget_cached_realtime_pricing_clears_malformed_entry(self):
        """A cached payload that fails Decimal coercion must be evicted from
        both legs; otherwise it re-logs an exception on every cost call for
        the rest of its 24h TTL."""
        from extractor.llm.llm_pricing import get_cached_realtime_pricing

        fake_cache = MagicMock()
        fake_cache.get.return_value = {"m": {"prompt": "not-a-number", "completion": "0"}}
        with (
            patch("extractor.surreal_db.kv_cache_get", return_value=None),
            patch("extractor.surreal_db.kv_cache_delete") as mock_kv_delete,
        ):
            self.assertIsNone(get_cached_realtime_pricing(fake_cache))
        fake_cache.delete.assert_called_once_with("realtime_model_pricing")
        mock_kv_delete.assert_called_once_with("realtime_model_pricing")

    @patch("extractor.http_utils.request")
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="test-key-123")
    def testcall_openrouter_uses_shared_http_boundary(self, mock_key, mock_request):
        """OpenRouter calls route through the shared http_utils boundary, which
        enforces TLS verification and raises on non-2xx responses."""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "choices": [{"message": {"content": "Response from OpenRouter"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        }
        mock_response.content = json.dumps(
            {
                "choices": [{"message": {"content": "Response from OpenRouter"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            }
        ).encode("utf-8")
        mock_request.return_value = mock_response

        res = call_openrouter("Hello prompt", system_instruction="System instruction", model_name="openrouter/free")

        mock_request.assert_called_once()
        args, kwargs = mock_request.call_args
        self.assertEqual(args[0], "POST")
        self.assertIn("openrouter.ai", args[1])
        self.assertEqual(kwargs.get("timeout"), 60.0)
        self.assertIn("json_body", kwargs)
        self.assertEqual(res.text, "Response from OpenRouter")
        self.assertEqual(res.input_tokens, 10)
        self.assertEqual(res.output_tokens, 20)

    @patch("extractor.http_utils.request")
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="test-key-123")
    def testcall_openrouter_rejects_length_terminated_response(self, mock_key, mock_request):
        """STREAM-F1: an OpenRouter choice terminated at the token cap carries
        silently incomplete text that downstream lanes cache as complete.
        The transport must reject it with the billed tokens attached."""
        from extractor.llm.llm_transport import AbnormalFinishError

        mock_response = MagicMock()
        mock_response.content = json.dumps(
            {
                "choices": [{"finish_reason": "length", "message": {"content": "truncated half-answer"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 4096},
            }
        ).encode("utf-8")
        mock_request.return_value = mock_response

        with self.assertRaises(AbnormalFinishError) as ctx:
            call_openrouter("prompt", system_instruction=None, model_name="openrouter/free")
        self.assertEqual(ctx.exception.finish_reason, "length")
        self.assertEqual(ctx.exception.input_tokens, 100)
        self.assertEqual(ctx.exception.output_tokens, 4096)
        self.assertEqual(ctx.exception.billed_model, "openrouter/free")

    @patch("extractor.http_utils.request")
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="test-key-123")
    def testcall_openrouter_accepts_stop_and_unknown_finish_reasons(self, mock_key, mock_request):
        """Inverse pin: normal stop terminations and unrecognized vocabulary
        must pass — the validator never fails closed on shapes it does not know."""
        for reason in ("stop", None, "tool_calls", "some_future_reason"):
            mock_response = MagicMock()
            mock_response.content = json.dumps(
                {
                    "choices": [{"finish_reason": reason, "message": {"content": "complete"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 2},
                }
            ).encode("utf-8")
            mock_request.return_value = mock_response
            res = call_openrouter("prompt", system_instruction=None, model_name="openrouter/free")
            self.assertEqual(res.text, "complete", f"finish_reason={reason!r} must pass")

    @patch("extractor.http_utils.request")
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="test-key-123")
    def testcall_openrouter_rejects_content_filter_and_error(self, mock_key, mock_request):
        from extractor.llm.llm_transport import AbnormalFinishError

        for reason in ("content_filter", "error"):
            mock_response = MagicMock()
            mock_response.content = json.dumps(
                {
                    "choices": [{"finish_reason": reason, "message": {"content": "partial"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 2},
                }
            ).encode("utf-8")
            mock_request.return_value = mock_response
            with self.assertRaises(AbnormalFinishError, msg=f"{reason} must reject"):
                call_openrouter("prompt", system_instruction=None, model_name="openrouter/free")

    @patch("extractor.http_utils.request", side_effect=Exception("Connection reset"))
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="test-key-123")
    def testcall_openrouter_handles_exception(self, mock_key, mock_request):
        with self.assertRaises(GeminiProcessingError):
            call_openrouter("Hello prompt", system_instruction=None, model_name="openrouter/free")

    @patch("extractor.http_utils.request")
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="test-key-123")
    def testcall_openrouter_flattens_list_content_parts(self, mock_key, mock_request):
        """Providers returning content as typed parts must not break the str contract."""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": [
                            {"type": "text", "text": "Hello "},
                            {"type": "image_url", "image_url": {"url": "..."}},
                            {"type": "text", "text": "world"},
                        ]
                    }
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 7},
        }
        mock_response.content = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "Hello "},
                                {"type": "image_url", "image_url": {"url": "..."}},
                                {"type": "text", "text": "world"},
                            ]
                        }
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 7},
            }
        ).encode("utf-8")
        mock_request.return_value = mock_response

        res = call_openrouter("Hello prompt", system_instruction=None, model_name="openrouter/free")

        self.assertEqual(res.text, "Hello world")

    @patch("extractor.models.MonthlySpendLog.add_cost")
    @patch("extractor.llm.llm_transport.stream_gemini_direct")
    @patch("extractor.llm.llm_routing.determine_api_routing", return_value=("gemini-2.5-flash", False))
    @patch("extractor.llm.llm_gateway.generate_llm_content_unified", return_value=None)
    @patch("extractor.llm.llm_routing.resolve_model_name", return_value="gemini-2.5-flash")
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="")
    def test_stream_unified_records_zero_chunk_stream_with_usage(
        self, mock_or_key, mock_resolve, mock_fallback, mock_routing, mock_stream, mock_add_cost
    ):
        """Zero-chunk streams carrying usage metadata still consumed input tokens.

        Regression: a blocked or empty completion yields nothing, so ``streamed``
        stayed false and the finally path skipped the ledger entirely — the
        input-token cost of every such attempt evaporated from the budget.
        """
        usage = MagicMock()
        usage.prompt_token_count = 2400
        usage.candidates_token_count = 0
        usage.thoughts_token_count = 0

        def empty_stream(model_name, prompt, system_instruction, usage_sink=None):
            if usage_sink is not None:
                usage_sink["usage"] = usage
            return
            yield  # pragma: no cover - generator shape required

        mock_stream.side_effect = empty_stream

        chunks = list(generate_llm_stream_unified("query", model_name="gemini-2.5-flash"))

        self.assertEqual(chunks, [])
        mock_add_cost.assert_called_once()
        _args, kwargs = mock_add_cost.call_args
        self.assertEqual(kwargs.get("input_tokens"), 2400)

    @patch("extractor.models.MonthlySpendLog.add_cost")
    @patch("extractor.llm.llm_transport.stream_gemini_direct")
    @patch("extractor.llm.llm_routing.determine_api_routing", return_value=("gemini-2.5-flash", False))
    @patch("extractor.llm.llm_routing.resolve_model_name", return_value="gemini-2.5-flash")
    @patch("extractor.llm.llm_gateway.generate_llm_content_unified", return_value=None)
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="")
    def test_stream_unified_records_carry_only_sink_when_all_legs_fail_unemitted(
        self, mock_or_key, mock_resolve, mock_fallback, mock_routing, mock_stream, mock_add_cost
    ):
        """A full failover cascade failing pre-emission must still ledger the folded spend.

        Regression: each abandoned leg's usage is popped into carry tokens, so a
        cascade where every leg dies before its first emission leaves the sink
        with ONLY carry keys — no ``usage``. A teardown guard requiring
        ``streamed or usage`` then skipped the ledger entirely, and the
        non-streaming fallback recorded only its own call: the whole cascade's
        input-token spend evaporated exactly when the outage was worst.
        """

        def cascade_fails_unemitted(model_name, prompt, system_instruction, usage_sink=None):
            if usage_sink is not None:
                usage_sink["carry_input_tokens"] = 1700
                usage_sink["carry_output_tokens"] = 0
            return
            yield  # pragma: no cover - generator shape required

        mock_stream.side_effect = cascade_fails_unemitted

        chunks = list(generate_llm_stream_unified("query", model_name="gemini-2.5-flash"))

        self.assertEqual(chunks, [])
        mock_add_cost.assert_called_once()
        _args, kwargs = mock_add_cost.call_args
        self.assertEqual(kwargs.get("input_tokens"), 1700)

    @patch("extractor.models.MonthlySpendLog.add_cost")
    @patch("extractor.llm.llm_transport.stream_gemini_direct")
    @patch("extractor.llm.llm_routing.determine_api_routing", return_value=("gemini-2.5-flash", False))
    @patch("extractor.llm.llm_routing.resolve_model_name", return_value="gemini-2.5-flash")
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="")
    def test_stream_unified_records_provider_usage_spend(
        self, mock_or_key, mock_resolve, mock_routing, mock_stream, mock_add_cost
    ):
        """Streamed Gemini responses must persist token spend to the monthly ledger.

        Regression: generate_llm_stream_unified bypassed all cost accounting,
        letting RAG streaming answers consume budget invisibly.
        """
        usage = MagicMock()
        usage.prompt_token_count = 1200
        usage.candidates_token_count = 300
        usage.thoughts_token_count = 0

        def fake_stream(model_name, prompt, system_instruction, usage_sink=None):
            if usage_sink is not None:
                usage_sink["usage"] = usage
            yield "Hello "
            yield "world"

        mock_stream.side_effect = fake_stream

        chunks = list(generate_llm_stream_unified("query", model_name="gemini-2.5-flash"))

        self.assertEqual("".join(chunks), "Hello world")
        mock_add_cost.assert_called_once()
        _args, kwargs = mock_add_cost.call_args
        self.assertEqual(kwargs.get("input_tokens"), 1200)
        self.assertEqual(kwargs.get("output_tokens"), 300)

    @patch("extractor.models.MonthlySpendLog.add_cost")
    @patch("extractor.llm.llm_transport.stream_gemini_direct")
    @patch("extractor.llm.llm_routing.determine_api_routing", return_value=("gemini-2.5-flash", False))
    @patch("extractor.llm.llm_routing.resolve_model_name", return_value="gemini-2.5-flash")
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="")
    def test_stream_unified_estimates_spend_when_no_usage_metadata(
        self, mock_or_key, mock_resolve, mock_routing, mock_stream, mock_add_cost
    ):
        """Streams without usage metadata record estimated spend, never zero rows.

        Generation cost accrues at the provider regardless of whether the
        final usage chunk arrives — treating absent metadata as zero spend
        would make usage-less providers free-of-charge. Truly empty streams
        still record nothing because there is no text volume to estimate.
        """
        mock_stream.side_effect = lambda *a, **k: iter(["chunk"])

        chunks = list(generate_llm_stream_unified("query", model_name="gemini-2.5-flash"))

        self.assertEqual(chunks, ["chunk"])
        mock_add_cost.assert_called_once()
        _args, kwargs = mock_add_cost.call_args
        self.assertGreater(kwargs.get("output_tokens"), 0)

    @patch("extractor.models.MonthlySpendLog.add_cost")
    @patch("extractor.llm.llm_transport.stream_gemini_direct")
    @patch("extractor.llm.llm_routing.determine_api_routing", return_value=("gemini-2.5-flash", False))
    @patch("extractor.llm.llm_routing.resolve_model_name", return_value="gemini-2.5-flash")
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="")
    def test_stream_unified_records_spend_on_client_abort(
        self, mock_or_key, mock_resolve, mock_routing, mock_stream, mock_add_cost
    ):
        """Client disconnect mid-stream must still ledger the accrued spend.

        Regression: GeneratorExit at the yield skipped post-loop recording, so
        abort-retry loops consumed provider budget invisibly.
        """

        def fake_stream(model_name, prompt, system_instruction, usage_sink=None):
            yield "Hello "
            yield "world"
            yield "never-delivered"

        mock_stream.side_effect = fake_stream

        gen = generate_llm_stream_unified("query", model_name="gemini-2.5-flash")
        first = next(gen)
        self.assertEqual(first, "Hello ")
        # Simulate the client disconnecting: the server closes the generator,
        # raising GeneratorExit at the suspended yield.
        gen.close()

        mock_add_cost.assert_called_once()
        _args, kwargs = mock_add_cost.call_args
        # Only the first chunk was delivered before close; usage metadata never
        # arrived, so the estimate reflects delivered text volume.
        self.assertGreaterEqual(kwargs.get("output_tokens"), 1)
        self.assertGreaterEqual(kwargs.get("input_tokens"), 1)

    @patch("extractor.llm.llm_pricing.resolve_realtime_pricing", return_value=None)
    def test_openrouter_cost_free_suffix_only(self, _mock_pricing):
        """Only genuine OpenRouter free markers yield $0; 'free' substrings in paid
        slugs must still bill so the monthly budget ledger stays honest."""
        self.assertEqual(calculate_openrouter_cost("openrouter/free", 1000, 500), Decimal("0.0"))
        self.assertEqual(calculate_openrouter_cost("vendor/model:free", 1000, 500), Decimal("0.0"))
        self.assertGreater(calculate_openrouter_cost("vendor/freedom-70b", 1000, 500), Decimal("0"))

    @patch("extractor.llm.llm_transport.get_vertex_client_for_location")
    @patch("extractor.llm.llm_transport.vertex_region_fallback_chain", lambda: ["r1", "r2"])
    def test_stream_vertex_chain_aborts_after_partial_yield(self, mock_client_for):
        """A mid-stream region failure after yielding chunks must NOT fail over to
        the next region — that would restart generation and duplicate content."""
        from extractor.llm.llm_transport import _try_stream_vertex_fallback_chain

        def flaky_stream():
            yield MagicMock(text="partial ", usage_metadata=None)
            raise RuntimeError("connection reset")

        good_client = MagicMock()
        good_client.models.generate_content_stream.return_value = iter(
            [MagicMock(text="full response", usage_metadata=None)]
        )
        bad_client = MagicMock()
        bad_client.models.generate_content_stream.return_value = flaky_stream()
        mock_client_for.side_effect = [bad_client, good_client]

        chunks = list(_try_stream_vertex_fallback_chain("gemini-2.5-flash", ["p"], MagicMock(), None))

        self.assertEqual(chunks, ["partial "])
        good_client.models.generate_content_stream.assert_not_called()

    @patch("extractor.llm.llm_transport._try_stream_ai_studio")
    @patch("extractor.llm.llm_transport._try_stream_vertex_fallback_chain")
    def test_stream_direct_aborts_fallback_after_partial_vertex_yield(self, mock_vertex, mock_studio):
        """If the Vertex chain already yielded chunks then failed, AI Studio must
        not restart the response and duplicate content for the client."""
        from extractor.llm.llm_gateway import stream_gemini_direct

        def partial_then_fail(*_a, **_k):
            yield "partial "
            raise RuntimeError("stream dropped")

        mock_vertex.side_effect = partial_then_fail
        mock_studio.return_value = iter(["full response"])

        chunks = list(stream_gemini_direct("gemini-2.5-flash", "p", None, None))

        self.assertEqual(chunks, ["partial "])
        mock_studio.assert_not_called()

    @patch("extractor.llm.llm_transport.get_vertex_client_for_location")
    @patch("extractor.llm.llm_transport.vertex_region_fallback_chain", lambda: ["r1", "r2"])
    def test_stream_region_failover_folds_abandoned_leg_usage(self, mock_client_for):
        """A region that consumes input tokens then fails before emitting text
        spends real provider money; the next region's usage capture must not
        overwrite that spend in the sink."""
        from extractor.llm.llm_transport import _try_stream_vertex_fallback_chain

        failed_usage = MagicMock()
        failed_usage.prompt_token_count = 800
        failed_usage.candidates_token_count = 0
        failed_usage.thoughts_token_count = 0

        def usage_then_fail():
            yield MagicMock(text="", usage_metadata=failed_usage)
            raise RuntimeError("connection reset")

        final_usage = MagicMock()
        final_usage.prompt_token_count = 900
        final_usage.candidates_token_count = 200
        final_usage.thoughts_token_count = 0

        bad_client = MagicMock()
        bad_client.models.generate_content_stream.return_value = usage_then_fail()
        good_client = MagicMock()
        good_client.models.generate_content_stream.return_value = iter(
            [MagicMock(text="answer", usage_metadata=final_usage)]
        )
        mock_client_for.side_effect = [bad_client, good_client]

        sink = {}
        chunks = list(_try_stream_vertex_fallback_chain("gemini-2.5-flash", ["p"], MagicMock(), sink))

        self.assertEqual(chunks, ["answer"])
        self.assertEqual(sink.get("carry_input_tokens"), 800)
        self.assertEqual(sink.get("carry_output_tokens", 0), 0)
        # The surviving leg's usage stays authoritative for its own spend.
        self.assertIs(sink.get("usage"), final_usage)

    @patch("extractor.llm.llm_transport.get_vertex_client_for_location")
    @patch("extractor.llm.llm_transport.vertex_region_fallback_chain", lambda: ["r1", "r2"])
    def test_stream_failover_resets_truncated_verdict_of_zero_emission_leg(self, mock_client_for):
        """STREAM-F2: a region blocked by SAFETY can emit a finish-reason chunk
        with zero text — the sink's truncated flag must die with that leg, or a
        replacement region's COMPLETE answer is discarded as truncated."""
        from extractor.llm.llm_transport import _try_stream_vertex_fallback_chain

        finish_chunk = MagicMock(text="")
        finish_chunk.usage_metadata = None
        # SAFETY is one of the abnormal finish reasons captured into the sink.
        finish_chunk.finish_reason = type("FR", (), {"name": "SAFETY"})()

        def blocked_then_fail():
            yield finish_chunk
            raise RuntimeError("connection reset")

        final_usage = MagicMock()
        final_usage.prompt_token_count = 10
        final_usage.candidates_token_count = 5
        final_usage.thoughts_token_count = 0

        bad_client = MagicMock()
        bad_client.models.generate_content_stream.return_value = blocked_then_fail()
        good_client = MagicMock()
        good_client.models.generate_content_stream.return_value = iter(
            [MagicMock(text="complete answer", usage_metadata=final_usage)]
        )
        mock_client_for.side_effect = [bad_client, good_client]

        sink = {}
        chunks = list(_try_stream_vertex_fallback_chain("gemini-2.5-flash", ["p"], MagicMock(), sink))

        self.assertEqual(chunks, ["complete answer"])
        self.assertFalse(
            bool(sink.get("truncated")), "zero-emission leg's truncation verdict leaked into the complete leg"
        )

    def test_record_stream_usage_spend_carries_flex_traffic_tier(self):
        """STREAM-F4: a flex-served stream bills at half rate — the ledger call
        must carry served_flex rather than pricing standard."""
        from types import SimpleNamespace

        from extractor.llm import llm_gateway

        usage = SimpleNamespace(prompt_token_count=100, candidates_token_count=50, traffic_type="ON_DEMAND_FLEX")
        with patch("extractor.llm.llm_gateway.record_llm_spend") as mock_record:
            llm_gateway._record_stream_usage_spend("gemini-2.5-flash", usage)
        self.assertTrue(mock_record.call_args.kwargs.get("served_flex"), "flex tier dropped from stream spend")

    def test_stream_fallback_records_rejection_spend_before_propagating(self):
        """STREAM-F3: when every streaming leg fails zero-emission and the
        non-streaming fallback rejects abnormally, the billed partial tokens
        must reach the ledger before the exception propagates."""
        from extractor.llm import llm_gateway
        from extractor.llm.llm_transport import AbnormalFinishError

        rejection = AbnormalFinishError(
            "truncated", input_tokens=111, output_tokens=222, finish_reason="MAX_TOKENS", billed_model="billed-model-x"
        )

        def empty_stream(*_a, **_k):
            if False:
                yield ""
            return (False, False)

        with (
            patch.object(llm_gateway, "_stream_gemini_with_spend", side_effect=empty_stream),
            patch.object(llm_gateway, "generate_llm_content_unified", side_effect=rejection),
            patch.object(llm_gateway._routing, "determine_api_routing", return_value=("gemini-2.5-flash", False)),
            patch("extractor.llm.llm_gateway.record_llm_spend") as mock_record,
            self.assertRaises(AbnormalFinishError),
        ):
            list(llm_gateway.generate_llm_stream_unified("prompt", model_name="gemini-2.5-flash"))
        mock_record.assert_called_once()
        args, _kwargs = mock_record.call_args
        self.assertEqual(args[0], "billed-model-x")
        self.assertEqual(args[1], 111)
        self.assertEqual(args[2], 222)

    @patch("extractor.llm.llm_transport._try_stream_ai_studio")
    @patch("extractor.llm.llm_transport._try_stream_vertex_fallback_chain")
    def test_stream_direct_folds_vertex_usage_before_ai_studio(self, mock_vertex, mock_studio):
        """The provider-chain boundary is a fold point too: when the whole
        Vertex chain fails unemitted with usage in the sink, the AI Studio
        leg's captures must not silently overwrite that spend."""
        from extractor.llm.llm_gateway import stream_gemini_direct

        vertex_usage = MagicMock()
        vertex_usage.prompt_token_count = 500
        vertex_usage.candidates_token_count = 0
        vertex_usage.thoughts_token_count = 0

        def vertex_fails_unemitted(*_a, **k):
            sink = k.get("usage_sink") or (_a[3] if len(_a) > 3 else None)
            if sink is not None:
                sink["usage"] = vertex_usage
            return
            yield  # pragma: no cover - generator shape required

        studio_usage = MagicMock()
        studio_usage.prompt_token_count = 600
        studio_usage.candidates_token_count = 150
        studio_usage.thoughts_token_count = 0

        def studio_succeeds(*_a, **k):
            sink = k.get("usage_sink") or (_a[3] if len(_a) > 3 else None)
            if sink is not None:
                sink["usage"] = studio_usage
            yield "studio answer"

        mock_vertex.side_effect = vertex_fails_unemitted
        mock_studio.side_effect = studio_succeeds

        sink = {}
        chunks = list(stream_gemini_direct("gemini-2.5-flash", "p", None, sink))

        self.assertEqual(chunks, ["studio answer"])
        self.assertEqual(sink.get("carry_input_tokens"), 500)
        self.assertIs(sink.get("usage"), studio_usage)

    @patch("extractor.models.MonthlySpendLog.add_cost")
    @patch("extractor.llm.llm_transport.stream_gemini_direct")
    @patch("extractor.llm.llm_routing.determine_api_routing", return_value=("gemini-2.5-flash", False))
    @patch("extractor.llm.llm_routing.resolve_model_name", return_value="gemini-2.5-flash")
    @patch("extractor.llm.llm_transport.get_openrouter_api_key", return_value="")
    def test_stream_unified_ledgers_carry_plus_final_leg_usage(
        self, mock_or_key, mock_resolve, mock_routing, mock_stream, mock_add_cost
    ):
        """The monthly ledger must see the sum of failover-abandoned spend and
        the surviving leg's spend — one query, two billed provider calls."""
        final_usage = MagicMock()
        final_usage.prompt_token_count = 900
        final_usage.candidates_token_count = 200
        final_usage.thoughts_token_count = 0

        def stream_with_carry(model_name, prompt, system_instruction, usage_sink=None):
            if usage_sink is not None:
                usage_sink["carry_input_tokens"] = 800
                usage_sink["usage"] = final_usage
            yield "answer"

        mock_stream.side_effect = stream_with_carry

        chunks = list(generate_llm_stream_unified("query", model_name="gemini-2.5-flash"))

        self.assertEqual(chunks, ["answer"])
        mock_add_cost.assert_called_once()
        _args, kwargs = mock_add_cost.call_args
        self.assertEqual(kwargs.get("input_tokens"), 1700)
        self.assertEqual(kwargs.get("output_tokens"), 200)

    def test_is_quota_cap_error_detects_permanent_exhaustion(self):
        self.assertTrue(is_quota_cap_error(Exception("Quota exceeded for metric: generate_requests_per_model_per_day")))
        self.assertTrue(is_quota_cap_error(Exception("Your billing account is exhausted")))
        self.assertTrue(is_quota_cap_error(Exception("Monthly budget limit reached")))
        self.assertFalse(is_quota_cap_error(Exception("429 RESOURCE_EXHAUSTED: rate limit")))
        self.assertFalse(is_quota_cap_error(Exception("quota")))

    def test_is_quota_cap_error_classifies_real_google_specimens(self):
        # Live-shape specimens: the canonical 429 boilerplate is identical for
        # per-minute and per-day exhaustion — only the structured QuotaFailure
        # dimension markers distinguish them.
        per_minute = (
            "429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You exceeded your current quota, "
            "please check your plan and billing details.', 'status': 'RESOURCE_EXHAUSTED', 'details': "
            "[{'@type': 'type.googleapis.com/google.rpc.QuotaFailure', 'violations': [{'quotaMetric': "
            "'generativelanguage.googleapis.com/generate_requests_per_model_per_minute', 'quotaId': "
            "'GenerateRequestsPerMinutePerProjectPerModel'}]}, {'@type': 'type.googleapis.com/google.rpc.RetryInfo', "
            "'retryDelay': '14s'}]}}"
        )
        per_day = (
            "429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You exceeded your current quota, "
            "please check your plan and billing details.', 'status': 'RESOURCE_EXHAUSTED', 'details': "
            "[{'@type': 'type.googleapis.com/google.rpc.QuotaFailure', 'violations': [{'quotaMetric': "
            "'generativelanguage.googleapis.com/generate_requests_per_model_per_day', 'quotaId': "
            "'GenerateRequestsPerDayPerProjectPerModel'}]}]}}"
        )
        per_day_free_tier = (
            "429 RESOURCE_EXHAUSTED. Quota exceeded for metric: generativelanguage.googleapis.com/"
            "generate_content_free_tier_requests, quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier"
        )
        # Transient per-minute exhaustion must NOT be a cap — this is the case
        # the backoff machinery exists for, and boilerplate substrings
        # ("billing", "exceeded your current quota") must not misclassify it.
        self.assertFalse(is_quota_cap_error(Exception(per_minute)))
        # Terminal per-day exhaustion must fail fast, including the free-tier
        # variant whose metric lacks "per_day" but whose quotaId carries PerDay.
        self.assertTrue(is_quota_cap_error(Exception(per_day)))
        self.assertTrue(is_quota_cap_error(Exception(per_day_free_tier)))

    @patch("extractor.llm.llm_gateway.time.sleep")
    def test_execute_with_backoff_retries_transient_per_minute_429(self, mock_sleep):
        specimen = (
            "429 RESOURCE_EXHAUSTED. You exceeded your current quota, please check your plan and billing "
            "details. {'details': [{'violations': [{'quotaMetric': 'generate_requests_per_model_per_minute'}]}]}"
        )
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError(specimen)
            return "ok"

        result = execute_with_backoff(flaky, max_retries=5, initial_delay=1)
        self.assertEqual(result, "ok")
        self.assertEqual(len(calls), 3)

    @patch("extractor.llm.llm_gateway.time.sleep")
    def test_execute_with_backoff_fails_fast_on_quota_cap(self, mock_sleep):
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("Quota exceeded for metric: requests_per_day, limit: 100")

        with self.assertRaises(RuntimeError):
            execute_with_backoff(boom, max_retries=5, initial_delay=1)
        self.assertEqual(len(calls), 1)
        mock_sleep.assert_not_called()

    def test_estimate_embedding_tokens(self):
        self.assertEqual(_estimate_embedding_tokens(["a" * 400]), 100)
        self.assertEqual(_estimate_embedding_tokens("abcd" * 10), 10)
        self.assertEqual(_estimate_embedding_tokens([]), 0)
        self.assertEqual(_estimate_embedding_tokens(["", None]), 0)

    @patch("extractor.llm.llm_pricing.resolve_realtime_pricing", return_value=None)
    def test_calculate_embedding_cost_static_fallback(self, _mock_pricing):
        # 1M estimated tokens at the default $0.15/1M rate.
        cost = calculate_embedding_cost("text-embedding-004", 1_000_000)
        self.assertEqual(cost, Decimal("0.15"))
        self.assertEqual(calculate_embedding_cost("text-embedding-004", 0), Decimal("0"))

    @patch("extractor.models.MonthlySpendLog.add_cost", return_value=True)
    @patch("extractor.llm.llm_transport.get_vertex_client_for_location")
    def test_execute_embed_content_records_estimated_spend(self, mock_client_for, mock_add_cost):
        vertex_client = MagicMock()
        vertex_client.models.embed_content.return_value = MagicMock(embeddings=[MagicMock(values=[0.1] * 768)])
        mock_client_for.return_value = vertex_client

        resp = execute_embed_content_with_fallback(model_name="text-embedding-004", contents=["x" * 400])

        self.assertIsNotNone(resp)
        mock_add_cost.assert_called_once()
        _args, kwargs = mock_add_cost.call_args
        self.assertEqual(kwargs["input_tokens"], 100)
        self.assertEqual(kwargs["output_tokens"], 0)
        self.assertGreater(_args[1], Decimal("0"))

    @patch("extractor.models.MonthlySpendLog.add_cost", return_value=True)
    @patch("extractor.llm.llm_transport.get_vertex_client_for_location")
    def test_embed_calls_pin_output_dimensionality_to_schema_width(self, mock_client_for, _mock_add_cost):
        """Migration-critical pin: gemini-embedding-001 natively emits 3072
        dimensions; without output_dimensionality=768 every vector is width-
        rejected and nothing embeds. Probe-verified live 2026-12-20."""
        vertex_client = MagicMock()
        vertex_client.models.embed_content.return_value = MagicMock(embeddings=[MagicMock(values=[0.1] * 768)])
        mock_client_for.return_value = vertex_client
        execute_embed_content_with_fallback(model_name="gemini-embedding-001", contents=["probe"])
        _, kwargs = vertex_client.models.embed_content.call_args
        config = kwargs.get("config")
        self.assertIsNotNone(config, "embed_content must carry an explicit width-pinning config")
        self.assertEqual(getattr(config, "output_dimensionality", None), 768)

    @patch("extractor.llm.llm_transport.get_vertex_client_for_location", return_value=None)
    def test_embed_ai_studio_fallback_also_pins_width(self, _mock_client_none):
        """The fallback leg must pin identically — a Vertex outage must not
        produce unpinned 3072-dim vectors either."""
        with patch("extractor.llm.llm_transport.settings") as mock_settings:
            mock_settings.GEMINI_API_KEY = "fake-key-for-test"
            with patch("extractor.llm.llm_transport.genai.Client") as mock_client_cls:
                studio_client = MagicMock()
                studio_client.models.embed_content.return_value = MagicMock(embeddings=[MagicMock(values=[0.1] * 768)])
                mock_client_cls.return_value = studio_client
                with patch("extractor.models.MonthlySpendLog.add_cost", return_value=True):
                    execute_embed_content_with_fallback(model_name="gemini-embedding-001", contents=["probe"])
                _, kwargs = studio_client.models.embed_content.call_args
                config = kwargs.get("config")
                self.assertIsNotNone(config, "AI Studio fallback leg must carry the width-pinning config")
                self.assertEqual(getattr(config, "output_dimensionality", None), 768)

    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback")
    def test_generate_query_embedding_uses_fallback_chain(self, mock_embed):
        mock_embed.return_value = MagicMock(embeddings=[MagicMock(values=[0.5] * 768)])

        vec = generate_query_embedding("  what is the capital of France?  ")

        self.assertEqual(vec, [0.5] * 768)
        mock_embed.assert_called_once()
        _args, kwargs = mock_embed.call_args
        self.assertEqual(kwargs["contents"], ["what is the capital of France?"])

    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback")
    def test_generate_query_embedding_rejects_wrong_dimension(self, mock_embed):
        mock_embed.return_value = MagicMock(embeddings=[MagicMock(values=[0.5, 0.25])])

        self.assertEqual(generate_query_embedding("query"), [])

    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback", side_effect=RuntimeError("down"))
    def test_generate_query_embedding_degrades_to_empty(self, _mock_embed):
        self.assertEqual(generate_query_embedding("query"), [])
        self.assertEqual(generate_query_embedding("   "), [])


class CostCalculatorTestCase(TestCase):
    """Verifies billing calculation math for Gemini APIs."""

    def test_cost_calculation_flash_standard(self):
        # 10k input, 5k output, within 128k context
        cost = calculate_gemini_cost("gemini-3.5-flash", 10000, 5000)
        # Expected: (10000/1M * 1.50) + (5000/1M * 9.00) = 0.0150 + 0.0450 = 0.0600 USD
        self.assertAlmostEqual(float(cost), 0.0600)

    def test_cost_calculation_pro_standard(self):
        # 10k input, 5k output, within 128k context
        cost = calculate_gemini_cost("gemini-2.5-pro", 10000, 5000)
        # Expected: (10000/1M * 1.25) + (5000/1M * 10.00) = 0.0125 + 0.0500 = 0.0625 USD
        self.assertAlmostEqual(float(cost), 0.0625)

    @patch("extractor.llm.llm_pricing.resolve_realtime_pricing", return_value=None)
    def test_cost_calculation_static_fallback_tiers(self, _mock_pricing):
        """Realtime resolution shadows the static table in networked test runs;
        with it mocked out the three static tiers must price distinctly per
        their documented rates — input-heavy token shapes keep the families
        separable (symmetric shapes coincide arithmetically)."""
        lite = calculate_gemini_cost("gemini-3.5-flash-lite", 100000, 100)
        # 0.1M in at $0.30/1M + 0.0001M out at $2.50/1M = 0.0300 + 0.00025
        self.assertAlmostEqual(float(lite), 0.03025)
        pro = calculate_gemini_cost("gemini-2.5-pro", 100000, 100)
        # 0.1M in at $1.25/1M + 0.0001M out at $10.00/1M = 0.1250 + 0.0010
        self.assertAlmostEqual(float(pro), 0.126)
        flash = calculate_gemini_cost("gemini-3.8-flash", 100000, 100)
        # 0.1M in at $1.50/1M + 0.0001M out at $7.50/1M = 0.1500 + 0.00075
        self.assertAlmostEqual(float(flash), 0.15075)

    @patch("extractor.llm.llm_pricing.resolve_realtime_pricing", return_value=None)
    def test_cost_calculation_static_fallback_flex_halves(self, _mock_pricing):
        standard = calculate_gemini_cost("gemini-3.8-flash", 100000, 100, served_flex=False)
        flexed = calculate_gemini_cost("gemini-3.8-flash", 100000, 100, served_flex=True)
        self.assertAlmostEqual(float(flexed) * 2, float(standard))


class RegionalModelTestCase(TestCase):
    """Tests dynamic cheapest regional Gemini model resolution."""

    def test_cheapest_regional_model_text(self):
        from extractor.llm.llm_gateway import get_cheapest_regional_gemini_model

        model = get_cheapest_regional_gemini_model(region="asia-southeast1", is_vision=False)
        self.assertTrue(model in {"gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash"})

    def test_cheapest_regional_model_vision(self):
        from extractor.llm.llm_gateway import get_cheapest_regional_gemini_model

        model = get_cheapest_regional_gemini_model(region="asia-southeast1", is_vision=True)
        self.assertTrue(model in {"gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash"})


class UsageTokenAccountingTestCase(TestCase):
    """Round-15 SPEND-F2 pins: thinking tokens bill as output — the SDK's own
    total is prompt + candidates + tool_use + thoughts, so an accounting path
    that reads only candidates_token_count under-counts the most expensive
    token class exactly where thinking is deliberately uncapped."""

    def test_usage_token_counts_includes_thoughts_in_output(self):
        from extractor.llm.llm_pricing import usage_token_counts

        usage = MagicMock()
        usage.prompt_token_count = 1000
        usage.candidates_token_count = 200
        usage.thoughts_token_count = 5000
        input_tokens, output_tokens = usage_token_counts(usage)
        self.assertEqual(input_tokens, 1000)
        # 200 visible + 5000 thinking — all of it bills at the output rate.
        self.assertEqual(output_tokens, 5200)

    def test_usage_token_counts_absent_thoughts_unchanged(self):
        from extractor.llm.llm_pricing import usage_token_counts

        usage = MagicMock(spec=[])
        usage.prompt_token_count = 1000
        usage.candidates_token_count = 200
        usage.thoughts_token_count = 0
        # No thoughts attribute at all — non-thinking models must read exactly
        # as before (absence reads as zero, never a crash on shape drift).
        _input_tokens, output_tokens = usage_token_counts(usage)
        self.assertEqual(output_tokens, 200)

    def test_extract_usage_tokens_includes_thoughts_in_output(self):
        from extractor.llm.llm_transport import extract_usage_tokens

        response = MagicMock()
        usage = MagicMock()
        usage.prompt_token_count = 100
        usage.candidates_token_count = 50
        usage.thoughts_token_count = 900
        response.usage_metadata = usage
        _input_tokens, output_tokens = extract_usage_tokens(response)
        self.assertEqual(output_tokens, 950)


def _routing_by_name(model_name, _has_files=False, _key=None):
    use_or = str(model_name).startswith("openrouter/")
    return (model_name, use_or)


class AbnormalFinishPropagationTestCase(TestCase):
    """Round-15 SPEND-F1 pins: an input-deterministic rejection must propagate
    to the caller's rejection-spend accounting with its billed-token carriage
    intact — never be swallowed into a fallback that loses the spend AND
    re-bills the identical input on a cascade the type contract forbids."""

    def test_openrouter_rejection_propagates_without_gemini_fallback(self):
        from extractor.llm import llm_gateway
        from extractor.llm.llm_transport import AbnormalFinishError

        real_unified = llm_gateway.generate_llm_content_unified
        rejection = AbnormalFinishError(
            "terminated abnormally (length)",
            input_tokens=500,
            output_tokens=100,
            finish_reason="length",
            billed_model="openrouter/test-model",
        )
        # The recursion guard: patching the module-global name intercepts
        # any fallback re-entry (the in-module fallback resolves the global),
        # while real_unified holds the original reference — so a swallowed
        # rejection would surface as a recursive fallback call, and correct
        # propagation surfaces as the exception itself.
        with (
            patch("extractor.llm.llm_gateway._transport.get_openrouter_api_key", return_value="k"),
            patch("extractor.llm.llm_gateway._routing.determine_api_routing", side_effect=_routing_by_name),
            patch("extractor.llm.llm_gateway._transport.call_openrouter", side_effect=rejection) as mock_or,
            patch("extractor.llm.llm_gateway.generate_llm_content_unified") as mock_recursive,
            self.assertRaises(AbnormalFinishError) as ctx,
        ):
            real_unified("prompt", model_name="openrouter/test-model")
        self.assertIs(ctx.exception, rejection)
        mock_or.assert_called_once()
        mock_recursive.assert_not_called()

    def test_rejection_carriage_survives_to_the_caller(self):
        from extractor.llm import llm_gateway
        from extractor.llm.llm_transport import AbnormalFinishError

        rejection = AbnormalFinishError(
            "terminated abnormally (content_filter)",
            input_tokens=700,
            output_tokens=250,
            finish_reason="content_filter",
            billed_model="openrouter/test-model",
        )
        with (
            patch("extractor.llm.llm_gateway._transport.get_openrouter_api_key", return_value="k"),
            patch("extractor.llm.llm_gateway._routing.determine_api_routing", side_effect=_routing_by_name),
            patch("extractor.llm.llm_gateway._transport.call_openrouter", side_effect=rejection),
            self.assertRaises(AbnormalFinishError) as ctx,
        ):
            llm_gateway.generate_llm_content_unified("prompt", model_name="openrouter/test-model")
        # The caller's rejection-spend leg reads exactly these fields — if
        # re-wrapping stripped them the spend would evaporate downstream.
        self.assertEqual(ctx.exception.input_tokens, 700)
        self.assertEqual(ctx.exception.output_tokens, 250)
        self.assertEqual(ctx.exception.billed_model, "openrouter/test-model")

    def test_transient_openrouter_failure_still_falls_back(self):
        # Inverse pin: genuine provider outages keep the resilience fallback —
        # the exemption targets input-deterministic rejections only.
        from extractor.llm import llm_gateway
        from extractor.llm.llm_transport import GeminiProcessingError

        with (
            patch("extractor.llm.llm_gateway._transport.get_openrouter_api_key", return_value="k"),
            patch("extractor.llm.llm_gateway._routing.determine_api_routing", side_effect=_routing_by_name),
            patch(
                "extractor.llm.llm_gateway._transport.call_openrouter",
                side_effect=GeminiProcessingError("OpenRouter routing error: boom"),
            ),
            patch("extractor.llm.llm_gateway._transport.call_gemini_with_fallback") as mock_gemini,
        ):
            mock_gemini.return_value = MagicMock(text="ok")
            result = llm_gateway.generate_llm_content_unified("prompt", model_name="openrouter/test-model")
        self.assertIsNotNone(result)
        mock_gemini.assert_called_once()


class ErrorFinishFallbackTestCase(TestCase):
    """Round-15 CodeRabbit T2 pins: an upstream-error finish is transient, not
    input-deterministic — cross-provider fallback is the resilience the
    gateway exists for. The error leg's billed tokens must be recorded
    in-gateway before the fallback, because the caller never sees that leg."""

    def _error_rejection(self):
        from extractor.llm.llm_transport import AbnormalFinishError

        return AbnormalFinishError(
            "terminated abnormally (error)",
            input_tokens=400,
            output_tokens=80,
            finish_reason="error",
            billed_model="openrouter/test-model",
        )

    def test_error_finish_falls_back_to_gemini_and_records_error_leg(self):
        from extractor.llm import llm_gateway
        from extractor.llm.llm_transport import UnifiedResponse

        real_unified = llm_gateway.generate_llm_content_unified
        fallback_response = UnifiedResponse("fallback answer", 400, 90, None, "gemini-3.8-flash")

        def unified_spy(prompt, *, system_instruction=None, model_name=None, files=None):
            # Route the fallback re-entry to the real implementation while the
            # module-global name is patched — mirroring the propagation pins'
            # recursion-guard construction.
            if model_name == "openrouter/test-model":
                return real_unified(prompt, system_instruction=system_instruction, model_name=model_name, files=files)
            return fallback_response

        with (
            patch("extractor.llm.llm_gateway._transport.get_openrouter_api_key", return_value="k"),
            patch("extractor.llm.llm_gateway._routing.determine_api_routing", side_effect=_routing_by_name),
            patch("extractor.llm.llm_gateway._transport.call_openrouter", side_effect=self._error_rejection()),
            patch("extractor.llm.llm_gateway.generate_llm_content_unified", side_effect=unified_spy) as mock_unified,
            patch("extractor.llm.llm_gateway.record_llm_spend") as mock_spend,
        ):
            result = llm_gateway.generate_llm_content_unified("prompt", model_name="openrouter/test-model")

        self.assertIs(result, fallback_response)
        # The fallback re-entered the unified lane pinned to the Gemini flash model.
        fallback_calls = [
            c for c in mock_unified.call_args_list if c.kwargs.get("model_name") != "openrouter/test-model"
        ]
        self.assertTrue(fallback_calls, "expected a Gemini fallback re-entry")
        self.assertEqual(fallback_calls[0].kwargs.get("model_name"), "gemini-3.8-flash")
        # The error leg's spend was recorded in-gateway with the billed model's
        # carriage — never swallowed.
        mock_spend.assert_called_once()
        args = mock_spend.call_args
        self.assertEqual(args.args[0], "openrouter/test-model")
        self.assertEqual(args.args[1], 400)
        self.assertEqual(args.args[2], 80)

    def test_length_finish_still_propagates_without_fallback(self):
        from extractor.llm import llm_gateway
        from extractor.llm.llm_transport import AbnormalFinishError

        rejection = AbnormalFinishError(
            "terminated abnormally (length)",
            input_tokens=500,
            output_tokens=100,
            finish_reason="length",
            billed_model="openrouter/test-model",
        )
        # Same recursion-guard construction as the round-1 propagation pins:
        # the module-global patch intercepts only a fallback re-entry, so the
        # entry call must go through the original reference.
        real_unified = llm_gateway.generate_llm_content_unified
        with (
            patch("extractor.llm.llm_gateway._transport.get_openrouter_api_key", return_value="k"),
            patch("extractor.llm.llm_gateway._routing.determine_api_routing", side_effect=_routing_by_name),
            patch("extractor.llm.llm_gateway._transport.call_openrouter", side_effect=rejection),
            patch("extractor.llm.llm_gateway.generate_llm_content_unified") as mock_recursive,
            patch("extractor.llm.llm_gateway.record_llm_spend") as mock_spend,
            self.assertRaises(AbnormalFinishError),
        ):
            real_unified("prompt", model_name="openrouter/test-model")
        mock_recursive.assert_not_called()
        # No in-gateway recording on the propagation path — the caller's
        # rejection-spend leg owns that spend exactly once.
        mock_spend.assert_not_called()


class BilledCostDispatchTestCase(TestCase):
    """Round-15 CodeRabbit T1 pins: rejection spend must price at the BILLED
    provider's rates — a slash-namespaced non-google model is OpenRouter —
    never uniformly at Gemini rates."""

    def test_record_llm_spend_prices_openrouter_model_at_openrouter_rates(self):
        from decimal import Decimal

        from extractor.llm import llm_pricing

        with (
            patch("extractor.llm.llm_pricing.calculate_openrouter_cost", return_value=Decimal("0.123")) as mock_or,
            patch("extractor.llm.llm_pricing.calculate_gemini_cost") as mock_gem,
            patch("extractor.models.MonthlySpendLog.add_cost", return_value=True),
        ):
            llm_pricing.record_llm_spend("openrouter/test-model", 1000, 200, log_tag="[pin]")
        mock_or.assert_called_once_with("openrouter/test-model", 1000, 200)
        mock_gem.assert_not_called()

    def test_record_llm_spend_prices_gemini_model_at_gemini_rates(self):
        from decimal import Decimal

        from extractor.llm import llm_pricing

        with (
            patch("extractor.llm.llm_pricing.calculate_openrouter_cost") as mock_or,
            patch("extractor.llm.llm_pricing.calculate_gemini_cost", return_value=Decimal("0.001")) as mock_gem,
            patch("extractor.models.MonthlySpendLog.add_cost", return_value=True),
        ):
            llm_pricing.record_llm_spend("gemini-3.8-flash", 1000, 200, log_tag="[pin]")
        mock_gem.assert_called_once_with("gemini-3.8-flash", 1000, 200, served_flex=False)
        mock_or.assert_not_called()

    def test_google_prefixed_slash_model_stays_gemini(self):
        """The routing predicate's critical edge: google/-prefixed slash models
        are Gemini-served, never OpenRouter — the dispatcher must mirror
        determine_api_routing exactly."""
        from decimal import Decimal

        from extractor.llm import llm_pricing

        with (
            patch("extractor.llm.llm_pricing.calculate_openrouter_cost") as mock_or,
            patch("extractor.llm.llm_pricing.calculate_gemini_cost", return_value=Decimal("0.001")) as mock_gem,
            patch("extractor.models.MonthlySpendLog.add_cost", return_value=True),
        ):
            llm_pricing.record_llm_spend("google/gemini-3.8-flash", 100, 50, log_tag="[pin]")
        mock_gem.assert_called_once()
        mock_or.assert_not_called()


class MalformedUsageResilienceTestCase(TestCase):
    """Round-15 CodeRabbit round-3 pins: untrusted OpenRouter usage payloads
    must never defeat the fallback or crash the accounting lane — a
    non-numeric token count degrades to zero, and record_llm_spend's
    never-breaks-the-caller contract is absolute."""

    def test_error_finish_with_malformed_usage_still_falls_back(self):
        from extractor.llm import llm_gateway
        from extractor.llm.llm_transport import AbnormalFinishError, UnifiedResponse

        real_unified = llm_gateway.generate_llm_content_unified
        fallback_response = UnifiedResponse("fallback answer", 10, 5, None, "gemini-3.8-flash")
        # The malformed carriage shape pre-coercion would be a raw string; the
        # pin drives the boundary directly: even if a malformed value somehow
        # reached the exception, the gateway path must not raise.
        rejection = AbnormalFinishError(
            "terminated abnormally (error)",
            input_tokens="unknown",  # malformed — untrusted payload shape
            output_tokens=None,
            finish_reason="error",
            billed_model="openrouter/test-model",
        )

        def unified_spy(prompt, *, system_instruction=None, model_name=None, files=None):
            if model_name == "openrouter/test-model":
                return real_unified(prompt, system_instruction=system_instruction, model_name=model_name, files=files)
            return fallback_response

        with (
            patch("extractor.llm.llm_gateway._transport.get_openrouter_api_key", return_value="k"),
            patch("extractor.llm.llm_gateway._routing.determine_api_routing", side_effect=_routing_by_name),
            patch("extractor.llm.llm_gateway._transport.call_openrouter", side_effect=rejection),
            patch("extractor.llm.llm_gateway.generate_llm_content_unified", side_effect=unified_spy),
        ):
            result = llm_gateway.generate_llm_content_unified("prompt", model_name="openrouter/test-model")
        # The fallback fired despite the malformed carriage — before the
        # hardening, int("unknown") raised out of record_llm_spend's
        # unprotected conversion and the fallback never ran.
        self.assertIs(result, fallback_response)

    def test_record_llm_spend_never_raises_on_malformed_counts(self):
        from extractor.llm import llm_pricing

        # Must simply return — no raise, no ledger write.
        llm_pricing.record_llm_spend("gemini-3.8-flash", "unknown", {"weird": 1}, log_tag="[pin]")
        llm_pricing.record_llm_spend("gemini-3.8-flash", None, None, log_tag="[pin]")

    def test_openrouter_extraction_coerces_malformed_usage(self):
        from extractor.llm import llm_transport

        self.assertEqual(llm_transport._coerce_token_count("unknown"), 0)
        self.assertEqual(llm_transport._coerce_token_count(None), 0)
        self.assertEqual(llm_transport._coerce_token_count(250), 250)
        self.assertEqual(llm_transport._coerce_token_count("300"), 300)
        self.assertEqual(llm_transport._coerce_token_count(-50), 0)
