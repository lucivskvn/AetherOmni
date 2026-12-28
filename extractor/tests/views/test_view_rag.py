"""Direct tests for extractor.views.view_rag RAG search/stream endpoints."""

import contextlib
import uuid
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from extractor.views import view_rag


def _verdict_patch(*, exceeded: bool):
    """Pair patch for the atomic budget verdict (BILLING-F3) — lanes no longer
    consult the legacy bool wrapper, so both seams must agree in tests."""
    from unittest.mock import patch as _p

    from extractor.views.view_guards import BudgetGateVerdict

    # new= rather than return_value=: a patch built on new injects no extra
    # argument when stacked as a decorator, so existing test signatures stand.
    return _p(
        "extractor.views.view_common.budget_gate_verdict",
        new=lambda user: BudgetGateVerdict(exceeded=exceeded, unreadable=False),
    )


class ParseRagDocumentIdsTests(SimpleTestCase):
    def test_empty_inputs_return_none(self):
        parse = view_rag._parse_rag_document_ids
        self.assertIsNone(parse(None))
        self.assertIsNone(parse(""))
        self.assertIsNone(parse("   "))
        self.assertIsNone(parse(" , ,"))

    def test_numeric_and_string_ids_parsed(self):
        self.assertEqual(view_rag._parse_rag_document_ids("1, 2,abc"), [1, 2, "abc"])

    def test_known_record_prefix_stripped(self):
        # AUD-280: only a known table prefix is stripped; arbitrary colons survive.
        self.assertEqual(view_rag._parse_rag_document_ids("document:42"), [42])
        self.assertEqual(view_rag._parse_rag_document_ids("12:34"), ["12:34"])

    def test_ids_capped_at_fifty(self):
        result = view_rag._parse_rag_document_ids(",".join(str(i) for i in range(80)))
        self.assertEqual(len(result), 50)
        self.assertEqual(result[0], 0)
        self.assertEqual(result[-1], 49)

    def test_overlong_id_truncated_to_64_chars(self):
        long_id = "x" * 100
        result = view_rag._parse_rag_document_ids(long_id)
        self.assertEqual(result, ["x" * 64])


class RagSearchViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="rag_searcher", password="Password123!")
        self.client.force_login(self.user)

    def _get(self, query_params=None, *, budget_exceeded=False, rate_limited=False):
        with (
            patch(
                "extractor.views.view_common.is_budget_exceeded",
                return_value=budget_exceeded,
            ),
            _verdict_patch(exceeded=budget_exceeded),
            patch(
                "extractor.views.view_common.consume_distributed_rate_limit_slot",
                return_value=not rate_limited,
            ),
        ):
            return self.client.get(reverse("rag_search"), query_params or {"q": "test"}, HTTP_X_REQUESTED_WITH="fetch")

    def test_empty_query_returns_400(self):
        response = self._get({"q": ""})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Empty search query.")

    def test_budget_exceeded_returns_402(self):
        response = self._get(budget_exceeded=True)
        self.assertEqual(response.status_code, 402)

    def test_rate_limited_returns_429(self):
        response = self._get(rate_limited=True)
        self.assertEqual(response.status_code, 429)

    def test_runtime_error_maps_to_503(self):
        with patch(
            "extractor.views.view_rag.query_semantic_knowledge_rag",
            side_effect=RuntimeError("surreal down"),
        ):
            response = self._get()
        self.assertEqual(response.status_code, 503)

    def test_value_error_maps_to_400(self):
        with patch(
            "extractor.views.view_rag.query_semantic_knowledge_rag",
            side_effect=ValueError("bad params"),
        ):
            response = self._get()
        self.assertEqual(response.status_code, 400)

    def test_unexpected_error_maps_to_500(self):
        with patch(
            "extractor.views.view_rag.query_semantic_knowledge_rag",
            side_effect=KeyError("boom"),
        ):
            response = self._get()
        self.assertEqual(response.status_code, 500)

    def test_success_returns_results_with_rendered_answer_html(self):
        payload = {"answer": "**bold** answer", "sources": []}
        with patch(
            "extractor.views.view_rag.query_semantic_knowledge_rag",
            return_value=dict(payload),
        ) as mock_rag:
            response = self.client.get(
                reverse("rag_search"), {"q": "hello", "document_ids": "document:7"}, HTTP_X_REQUESTED_WITH="fetch"
            )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("answer_html", body)
        self.assertEqual(body["answer"], "**bold** answer")
        mock_rag.assert_called_once()
        self.assertEqual(mock_rag.call_args.kwargs["document_ids"], [7])


class StreamQueryRagViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="rag_streamer", password="Password123!")
        self.client.force_login(self.user)

    def test_empty_query_returns_400(self):
        with (
            patch("extractor.views.view_common.is_budget_exceeded", return_value=False),
            _verdict_patch(exceeded=False),
            patch("extractor.views.view_common.consume_distributed_rate_limit_slot", return_value=True),
        ):
            response = self.client.get(reverse("stream_query_rag"), {"q": ""}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(response.status_code, 400)

    def test_stream_returns_sse_response(self):
        with (
            patch("extractor.views.view_common.is_budget_exceeded", return_value=False),
            _verdict_patch(exceeded=False),
            patch("extractor.views.view_common.consume_distributed_rate_limit_slot", return_value=True),
            patch(
                "extractor.rag.core.stream_query_rag",
                return_value=iter(["data: token\n\n"]),
            ),
        ):
            response = self.client.get(reverse("stream_query_rag"), {"q": "hello"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/event-stream")
        # never_cache composes with the SSE no-cache directive: streaming
        # semantics preserved, tenant-answer privacy strengthened (no-store,
        # private) so shared/intercepting caches cannot replay answers.
        cache_control = response["Cache-Control"]
        for directive in ("no-cache", "no-store", "must-revalidate", "private"):
            self.assertIn(directive, cache_control)
        self.assertEqual(response["X-Accel-Buffering"], "no")


class RAGViewRegressionTests(TestCase):
    def setUp(self):
        self.username = "test_user_hardening"
        self.email = "test_hardening@example.com"
        self.password = uuid.uuid4().hex
        self.user = User.objects.create_user(username=self.username, email=self.email, password=self.password)
        self.client.force_login(self.user)

    @patch("extractor.views.view_rag.query_semantic_knowledge_rag")
    def test_document_rag_search_view_with_document_ids(self, mock_rag):
        mock_rag.return_value = {"answer": "this is filtered answer", "sources": []}
        response = self.client.get(
            reverse("rag_search") + "?q=filtered-query&document_ids=5,12", HTTP_X_REQUESTED_WITH="fetch"
        )
        self.assertEqual(response.status_code, 200)
        mock_rag.assert_called_once_with(
            "filtered-query", document_ids=[5, 12], top_k=5, user=self.user, actor_id=str(self.user.id)
        )

    @patch("extractor.views.view_rag.query_semantic_knowledge_rag")
    def test_document_rag_search_view_bounds_query_and_document_ids(self, mock_rag):
        mock_rag.return_value = {"answer": "bounded", "sources": []}
        many_ids = ",".join(str(i) for i in range(200))
        response = self.client.get(
            reverse("rag_search") + "?q=" + "x" * 2000 + f"&document_ids={many_ids}", HTTP_X_REQUESTED_WITH="fetch"
        )
        self.assertEqual(response.status_code, 200)
        call_args = mock_rag.call_args
        self.assertEqual(len(call_args.kwargs["document_ids"]), 50)
        self.assertEqual(call_args.args[0], "x" * 1000)

    @patch("extractor.views.view_rag.query_semantic_knowledge_rag")
    def test_document_rag_search_view_ignores_empty_id_slots_before_cap(self, mock_rag):
        mock_rag.return_value = {"answer": "filtered", "sources": []}
        empty_slots = ",".join([""] * 60)
        response = self.client.get(
            reverse("rag_search") + f"?q=filtered&document_ids={empty_slots},7", HTTP_X_REQUESTED_WITH="fetch"
        )
        self.assertEqual(response.status_code, 200)
        mock_rag.assert_called_once_with(
            "filtered", document_ids=[7], top_k=5, user=self.user, actor_id=str(self.user.id)
        )

    @patch("extractor.views.view_common.consume_distributed_rate_limit_slot")
    @_verdict_patch(exceeded=True)
    @patch("extractor.views.view_common.is_budget_exceeded", return_value=True)
    def test_document_rag_search_view_budget_exceeded_skips_rate_limit(self, mock_budget, mock_rate_limit):
        response = self.client.get(reverse("rag_search") + "?q=budgeted", HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(response.status_code, 402)
        # The behavioral property — budget denial short-circuits before the
        # rate limiter — is unchanged now that the lane gates through the
        # atomic verdict (BILLING-F3): the 402 above proves the denial, and
        # the limiter must stay untouched.
        mock_rate_limit.assert_not_called()

    @patch("extractor.views.view_common.consume_distributed_rate_limit_slot")
    @_verdict_patch(exceeded=True)
    @patch("extractor.views.view_common.is_budget_exceeded", return_value=True)
    def test_stream_query_rag_budget_exceeded_skips_rate_limit(self, mock_budget, mock_rate_limit):
        response = self.client.get(reverse("stream_query_rag") + "?q=budgeted", HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(response.status_code, 402)
        mock_rate_limit.assert_not_called()

    def test_stream_endpoint_rejects_navigation_style_requests(self):
        """D3: a cookie-authenticated GET that triggers generation spend must
        require a custom header — top-level navigations cannot set one, so a
        malicious page cannot burn the victim's budget by linking here."""
        response = self.client.get(reverse("stream_query_rag") + "?q=navigated")
        self.assertEqual(response.status_code, 403)

    def test_json_endpoint_rejects_navigation_style_requests(self):
        """M-F1: the JSON endpoint performs the same generation spend as the
        SSE sibling, so it carries the identical scripted-request gate."""
        response = self.client.get(reverse("rag_search") + "?q=navigated")
        self.assertEqual(response.status_code, 403)

    def test_stream_endpoint_accepts_scripted_requests(self):
        with patch(
            "extractor.views.view_common.consume_distributed_rate_limit_slot",
            return_value=True,
        ):
            response = self.client.get(
                reverse("stream_query_rag") + "?q=scripted",
                HTTP_X_REQUESTED_WITH="fetch",
            )
        # Past the header gate: anything other than the 403 navigation rejection.
        self.assertNotEqual(response.status_code, 403)

    def test_search_and_stream_share_one_generation_bucket(self):
        """Both endpoints burn generation spend; independent rag:/stream:
        buckets doubled the per-user generation ceiling to 20/min. The keys
        must be scope-free so the throttle covers combined usage."""
        keys = []

        def capture(*, surreal_key, cache_key, **_kwargs):
            keys.append(surreal_key)
            return True

        with patch(
            "extractor.views.view_common.consume_distributed_rate_limit_slot",
            side_effect=capture,
        ):
            self.client.get(reverse("rag_search") + "?q=first", HTTP_X_REQUESTED_WITH="fetch")
            self.client.get(reverse("stream_query_rag") + "?q=second", HTTP_X_REQUESTED_WITH="fetch")

        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])
        self.assertNotIn("rag:", keys[0])
        self.assertNotIn("stream:", keys[0])


class RagDeterministicRejectionTests(TestCase):
    def test_abnormal_finish_is_not_misreported_transient(self):
        # RAG-F2: AbnormalFinishError subclasses GeminiProcessingError — the
        # pre-fix ladder caught it in the transient 503 branch whose copy
        # invited retries that deterministically rebill and fail again. The
        # deterministic rejection must surface as a terminal 4xx with
        # no-retry copy.
        from extractor.llm.llm_gateway import AbnormalFinishError

        user = User.objects.create_user(username="rag_reject_user", password="Password123!")
        self.client.force_login(user)
        rejection = AbnormalFinishError("MAX_TOKENS", input_tokens=10, output_tokens=5, billed_model="gemini-x")
        # Merge-order agnostic seam shape: the billing lane rewires the paid
        # lanes onto the atomic verdict, but whichever lane lands first, this
        # pin must hold — patch the verdict only when the seam exists.
        import extractor.views.view_common as _vc

        seams = [patch("extractor.views.view_common.is_budget_exceeded", return_value=False)]
        if hasattr(_vc, "budget_gate_verdict"):
            from extractor.views.view_guards import BudgetGateVerdict

            # An immutable verdict instance is safe to share across calls —
            # return_value replaces the lambda per python:S9081.
            seams.append(
                patch(
                    "extractor.views.view_common.budget_gate_verdict",
                    return_value=BudgetGateVerdict(exceeded=False, unreadable=False),
                )
            )
        seams.extend(
            [
                patch("extractor.views.view_common.consume_distributed_rate_limit_slot", return_value=True),
                patch("extractor.views.view_rag.query_semantic_knowledge_rag", side_effect=rejection),
            ]
        )
        with contextlib.ExitStack() as stack:
            for seam in seams:
                stack.enter_context(seam)
            response = self.client.get(reverse("rag_search") + "?q=rejected", HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("try again shortly", response.json().get("error", ""))
        self.assertIn("could not be generated", response.json().get("error", ""))
