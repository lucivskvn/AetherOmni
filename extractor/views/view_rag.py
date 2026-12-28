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

"""RAG endpoints: scoped document search and the SSE streaming query view.

Error contract: view-layer convention — failures surface as sanitized
``JsonResponse``/SSE error payloads (4xx contract violations, 5xx backend
outages), not raised exceptions.
"""

from __future__ import annotations

import logging
from typing import Any

from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

import extractor.views.view_common as view_common
from extractor.documents.file_markup import render_markdown_to_html
from extractor.llm.llm_gateway import AbnormalFinishError, GeminiProcessingError
from extractor.rag.core import query_semantic_knowledge_rag

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

RAG_RATE_LIMIT_MSG = "Search rate limit reached. Please wait a moment before sending another query."


def _parse_rag_document_ids(document_ids_str: str | None) -> list[Any] | None:
    """Parse a comma-separated document_ids filter into ints/UUID strings (max 50)."""
    if not document_ids_str:
        return None
    ids: list[Any] = []
    for raw in document_ids_str.split(","):
        item = raw.strip()
        if not item:
            continue
        # Only strip a known Surreal record-table prefix (e.g. "document:42");
        # an arbitrary colon inside a legitimate id must not be mangled (AUD-280).
        if ":" in item:
            prefix, _, rest = item.partition(":")
            if prefix.isidentifier() and prefix.islower() and rest:
                item = rest
        item = item[:64]
        try:
            ids.append(int(item))
        except ValueError:
            ids.append(item)
        if len(ids) >= 50:
            break
    return ids or None


_RAG_RATE_LIMIT_MESSAGES = {
    "rag": "[RAGRateLimit] SurrealDB rate limit fallback error or limit exceeded",
    "stream": "[RAGStreamRateLimit] SurrealDB rate limit fallback error or limit exceeded",
}


def _enforce_rag_query_limits(request: HttpRequest, actor_id: str, scope: str) -> JsonResponse | None:
    """Shared budget + per-scope rate-limit gate for RAG search and stream."""
    _budget = view_common.budget_gate_verdict(request.user)
    if _budget:
        return JsonResponse(
            {
                "error": (
                    "Usage accounting is temporarily unreachable, so paid generation is paused as a precaution — this is a store outage, not your budget. Please retry shortly."
                    if _budget.unreadable
                    else "Monthly AI budget has been reached. Intelligent search is paused until the budget resets."
                )
            },
            status=402,
        )

    # Data namespacing requires "" for actor-less sessions (AUD-377), but
    # rate-limit identity must not: every actor-less session sharing the
    # single rag_ratelimit_ bucket couples their availability — one noisy
    # session consumes the 10/min ceiling for all of them.
    rl_key = f"rag_ratelimit_{actor_id or f'pk-{request.user.pk}'}"
    # Unified generation bucket: AUD-344 split search/stream into independent
    # 10/min buckets, but both endpoints burn generation spend, so the split
    # doubled the per-user generation ceiling to 20/min. Interleaving beyond
    # 10 combined generations/minute is automation, not interactive use.
    if not view_common.consume_distributed_rate_limit_slot(
        surreal_key=rl_key, cache_key=rl_key, max_requests=10, window_seconds=60
    ):
        logger.warning("%s for %s", _RAG_RATE_LIMIT_MESSAGES[scope], rl_key)
        return JsonResponse({"error": RAG_RATE_LIMIT_MSG}, status=429)
    return None


@method_decorator(never_cache, name="dispatch")
class DocumentRAGSearchView(LoginRequiredMixin, View):
    """
    AJAX endpoint running global semantic search.
    Embeds query, searches SurrealDB, and generates answers.
    """

    def get(self, request: HttpRequest) -> JsonResponse:
        # Same scripted-request gate as the SSE sibling: this endpoint performs
        # the identical generation spend on a cookie-authenticated GET, so a
        # malicious page could burn the victim's monthly budget by linking or
        # redirecting here. Placed before the rate-limit gate so rejected
        # navigations never burn the bucket.
        if request.headers.get("X-Requested-With") != "fetch":
            return JsonResponse({"error": "Search requires a scripted request."}, status=403)

        query = request.GET.get("q", "").strip()[:1000]
        if not query:
            return JsonResponse({"error": "Empty search query."}, status=400)

        limit_response = _enforce_rag_query_limits(request, view_common.get_request_actor_id(request), "rag")
        if limit_response:
            return limit_response

        document_ids = _parse_rag_document_ids(request.GET.get("document_ids", "").strip())

        from django.utils.functional import SimpleLazyObject

        user = request.user
        if isinstance(user, SimpleLazyObject):
            user = user._wrapped

        try:
            results = query_semantic_knowledge_rag(
                query,
                document_ids=document_ids,
                top_k=5,
                user=user,
                actor_id=view_common.get_request_actor_id(request),
            )
            results["answer_html"] = render_markdown_to_html(results.get("answer") or "")
            return JsonResponse(results, encoder=view_common.KordaJSONEncoder)
        except ValueError as e:
            logger.warning("[RAG Search] Validation error: %s", e)
            return JsonResponse({"error": "Invalid search parameters provided."}, status=400)
        except RuntimeError as e:
            # Retrieval outage (SurrealDB unavailable / degraded) is a
            # transient dependency failure, not a server bug — surface 503.
            logger.warning("[RAG Search] Retrieval backend unavailable: %s", e)
            return JsonResponse({"error": "Search is temporarily unavailable. Please try again shortly."}, status=503)
        except AbnormalFinishError as e:
            # Round-18 RAG-F2: a deterministic rejection (truncation, safety,
            # malformed output) is input-shaped — the identical retry rebills
            # and fails again. It subclasses GeminiProcessingError, so without
            # this preceding branch it wore the transient 503 "try again
            # shortly" copy that invited exactly those re-billing retries.
            logger.warning("[RAG Search] Generation rejected deterministically: %s", e)
            return JsonResponse(
                {
                    "error": "The answer could not be generated for this query — the model stopped early or declined. "
                    "Rephrasing or narrowing the question may help."
                },
                status=422,
            )
        except GeminiProcessingError as e:
            # Embedding/provider outage is the same transient-dependency shape
            # as the retrieval outage and the SSE path already degrades it to a
            # clean "temporarily unavailable" event — a 500 here misreports a
            # dependency failure as a server bug and bypasses client retry UX.
            logger.warning("[RAG Search] Embedding provider unavailable: %s", e)
            return JsonResponse({"error": "Search is temporarily unavailable. Please try again shortly."}, status=503)
        except Exception as e:
            logger.exception("[RAG Search] Internal exception during semantic search: %s", e)
            return JsonResponse(
                {"error": "An unexpected error occurred during search. Please try again later."}, status=500
            )


@method_decorator(never_cache, name="dispatch")
class StreamQueryRAGView(LoginRequiredMixin, View):
    """
    Server-Sent Events (SSE) streaming endpoint for Real-Time RAG answers.
    Dispatches query across hybrid HNSW+BM25 index and streams token chunks.
    """

    def get(self, request: HttpRequest) -> HttpResponse:
        from extractor.rag.core import stream_query_rag

        # CSRF-like hardening for a cookie-authenticated GET that triggers
        # generation spend: top-level navigations cannot set custom headers,
        # so requiring one blocks a malicious page from burning the victim's
        # monthly budget merely by linking/redirecting here. Placed before the
        # rate-limit gate so rejected navigations never burn the bucket.
        if request.headers.get("X-Requested-With") != "fetch":
            return JsonResponse({"error": "Streaming search requires a scripted request."}, status=403)

        query = request.GET.get("q", "").strip()[:1000]
        if not query:
            return JsonResponse({"error": "Empty search query."}, status=400)

        actor_id = view_common.get_request_actor_id(request)
        limit_resp = _enforce_rag_query_limits(request, actor_id, "stream")
        if limit_resp:
            return limit_resp

        document_ids = _parse_rag_document_ids(request.GET.get("document_ids", "").strip())
        if document_ids:
            document_ids = document_ids[:50]

        from django.utils.functional import SimpleLazyObject

        user = request.user
        if isinstance(user, SimpleLazyObject):
            user = user._wrapped

        generator = stream_query_rag(
            query=query,
            document_ids=document_ids,
            top_k=5,
            user=user,
            actor_id=actor_id,
        )

        response = StreamingHttpResponse(generator, content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        response["Connection"] = "keep-alive"
        response["Content-Encoding"] = "none"
        return response
