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

"""LLM gateway facade: budget policy, public generate API, and re-exports.

Provider transport lives in ``extractor.llm.llm_transport`` and model
routing in ``extractor.llm.llm_routing``; pricing and response parsing
live in ``llm_pricing`` / ``llm_response_parsing``. This module keeps the
historical ``extractor.llm.llm_gateway.*`` surface so existing imports and
``mock.patch`` targets keep resolving. New code should patch names on the
defining module (``llm_transport``, ``llm_routing``, ``llm_pricing``,
``llm_response_parsing``) rather than this facade.
"""

from __future__ import annotations

import logging
import os  # noqa: F401  # patch seam: tests patch extractor.llm.llm_gateway.os.getenv
import time  # noqa: F401  # patch seam: tests patch extractor.llm.llm_gateway.time.sleep
import unicodedata
from collections.abc import Iterator
from typing import Any

import httpx  # noqa: F401  # patch seam: tests patch extractor.llm.llm_gateway.httpx.*
from django.conf import settings  # noqa: F401  # patch seam: tests patch llm_gateway.settings
from django.utils import timezone
from google.genai import types  # noqa: F401  # consumed as llm_gateway.types by quiz_studio

from extractor import surreal_db
from extractor.llm import llm_routing as _routing, llm_transport as _transport
from extractor.llm.llm_pricing import record_llm_spend, usage_token_counts
from extractor.llm.llm_results import StreamUsageSink
from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)


class BudgetExceededException(Exception):
    """Raised when cumulative extraction costs for the month exceed the set budget."""


def enforce_monthly_budget() -> None:
    """
    Sums the cost of all source documents processed in the current calendar month
    (including documents already deleted, via MonthlySpendLog) and raises an
    exception if the budget limit is exceeded.
    """
    # EDGE-03 / Q2: live + ledger + deleted-reconciliation legs and the cap
    # resolve in one shared assembly (surreal_audit.monthly_spend_snapshot),
    # the same snapshot the view pre-check and dashboard consume (AUD-402).
    snapshot = surreal_db.monthly_spend_snapshot(now=timezone.now(), offline=is_offline())

    # Fail closed in production: any spend leg that could not be read
    # undercounts the monthly total and would bypass the cap.
    if not is_offline() and not snapshot.complete:
        raise RuntimeError("Monthly spend read is incomplete; failing closed on budget check.")

    total_spent = snapshot.live_spent + snapshot.logged_spent + snapshot.deleted_spent
    if total_spent >= snapshot.cap:
        raise BudgetExceededException(
            f"Monthly budget limit of ${snapshot.cap:.2f} USD has been reached. Current usage: ${total_spent:.4f} USD."
        )


def generate_llm_content_unified(
    prompt: str,
    system_instruction: str | None = None,
    model_name: str | None = None,
    files: list[Any] | None = None,
) -> UnifiedResponse:
    """
    Dispatch a prompt to OpenRouter or Vertex Gemini and return the response.

    ``auto`` routes vision/file payloads to the cheapest regional Gemini
    model and text requests to OpenRouter when a key is configured; explicit
    ``google/``-prefixed or slash-free model names select Gemini directly.
    Prompts are NFC-normalized before dispatch. Missing OpenRouter credentials
    or provider failures fall back to Gemini, whose transport cascades retired
    model names to stable alternatives. Token usage and USD spend are recorded
    by the transport layer.
    """

    # Normalise Unicode (e.g. Arabic/Harakat) to NFC to prevent diacritic stripping
    prompt = unicodedata.normalize("NFC", prompt)
    if system_instruction:
        system_instruction = unicodedata.normalize("NFC", system_instruction)

    model_name = _routing.resolve_model_name(model_name)
    openrouter_api_key = _transport.get_openrouter_api_key()

    final_model, use_openrouter = _routing.determine_api_routing(model_name, bool(files), openrouter_api_key)

    if use_openrouter:
        if not openrouter_api_key:
            logger.warning(
                "[Gateway] OpenRouter model selected but OPENROUTER_API_KEY is missing. Falling back to Gemini."
            )
            return generate_llm_content_unified(prompt, system_instruction, _transport.MODEL_GEMINI_FLASH, files)

        try:
            return _transport.call_openrouter(prompt, system_instruction, final_model)
        except Exception as or_err:
            logger.warning(
                f"[Gateway] OpenRouter request failed for model {final_model}: {or_err}. "
                f"Falling back to direct Gemini model {_transport.MODEL_GEMINI_FLASH} for resilience."
            )
            return generate_llm_content_unified(prompt, system_instruction, _transport.MODEL_GEMINI_FLASH, files)
    else:
        return _transport.call_gemini_with_fallback(prompt, system_instruction, final_model, files, openrouter_api_key)


def _record_stream_usage_spend(model_name: str, usage: Any) -> None:
    """Persist token spend observed on a streaming response (last-chunk usage_metadata)."""
    input_tokens, output_tokens = usage_token_counts(usage)
    record_llm_spend(model_name, input_tokens, output_tokens, log_tag="[Gateway Stream]")


def record_unified_response_spend(resp: UnifiedResponse) -> None:
    """Persist spend for a non-streaming UnifiedResponse (provider cost already computed)."""
    try:
        record_llm_spend(
            resp.model_used,
            int(resp.input_tokens or 0),
            int(resp.output_tokens or 0),
            cost=resp.cost_usd,
            log_tag="[Gateway]",
        )
    except Exception as exc:
        logger.warning("[Gateway] Failed to record unified response spend: %s", exc)


def generate_llm_stream_unified(
    prompt: str,
    system_instruction: str | None = None,
    model_name: str | None = None,
) -> Iterator[str]:
    """
    Yields incremental text chunks from Google Gemini or OpenRouter in realtime.
    Falls back gracefully to non-streaming response if streaming fails or is unsupported.

    Raises StreamTruncatedError when a provider stream dies after emitting
    partial chunks; the partial text must not be cached as a complete answer.
    """

    prompt = unicodedata.normalize("NFC", prompt)
    if system_instruction:
        system_instruction = unicodedata.normalize("NFC", system_instruction)

    model_name = _routing.resolve_model_name(model_name)
    openrouter_api_key = _transport.get_openrouter_api_key()
    final_model, use_openrouter = _routing.determine_api_routing(model_name, False, openrouter_api_key)

    if not use_openrouter:
        streamed = False
        usage_sink: StreamUsageSink = {}
        gemini_model = final_model
        if gemini_model.startswith(_transport.PREFIX_GOOGLE):
            gemini_model = gemini_model.replace(_transport.PREFIX_GOOGLE, "")
        for chunk in _transport.stream_gemini_direct(final_model, prompt, system_instruction, usage_sink):
            yield chunk
            streamed = True
        if streamed:
            # Streamed tokens bypass the non-streaming cost accounting path;
            # persist provider-reported usage so the monthly budget stays honest.
            _record_stream_usage_spend(gemini_model, usage_sink.get("usage"))
            if usage_sink.get("truncated"):
                # The provider stream died mid-answer. Raising (rather than
                # ending silently) lets callers avoid caching the partial
                # answer as a complete response.
                raise _transport.StreamTruncatedError("LLM stream ended before completion; answer may be truncated.")
            return

    # Fallback: non-streaming unified generation yielded as a single block.
    # Record spend whenever a response exists — an empty-text reply can still
    # carry provider-reported usage that must reach the monthly ledger.
    full_resp = generate_llm_content_unified(prompt, system_instruction, final_model)
    if full_resp:
        record_unified_response_spend(full_resp)
        if full_resp.text:
            yield full_resp.text


# --- Facade re-exports -------------------------------------------------------
# Preserve the historical extractor.llm.llm_gateway.* surface. New code
# should import from (and patch) the defining submodule directly.

from extractor.llm.llm_pricing import (  # noqa: F401
    _estimate_embedding_tokens,
    _parse_openrouter_pricing_response,
    _soft_match_pricing,
    calculate_embedding_cost,
    calculate_gemini_cost,
    calculate_openrouter_cost,
    fetch_realtime_model_pricing,
    get_cached_realtime_pricing,
    record_embedding_spend,
    resolve_realtime_pricing,
)
from extractor.llm.llm_response_parsing import (  # noqa: F401
    _advance_json_string_state,
    _extract_balanced_qa_objects,
    _next_balanced_json_object,
    _parse_yaml_block,
    _repair_and_parse_qa_json,
    parse_refinement_output,
)
from extractor.llm.llm_routing import (  # noqa: F401
    KNOWN_GEMINI_MODELS,
    determine_api_routing,
    get_cheapest_regional_gemini_model,
    resolve_model_name,
)
from extractor.llm.llm_transport import (  # noqa: F401
    _CASCADE_MESSAGE_TERMS,
    _CASCADE_STATUS_CODES,
    _NON_CASCADE_STATUS_CODES,
    _NOT_FOUND,
    _QUOTA_CAP_TERMS,
    APPLICATION_JSON,
    MIME_OCTET_STREAM,
    MIME_PDF,
    MODEL_GEMINI_FLASH,
    MODEL_GEMINI_FLASH_LITE,
    MODEL_GEMINI_PRO,
    MODEL_OPENROUTER_FREE,
    PREFIX_GOOGLE,
    VAL_ERROR_UNAVAILABLE,
    VIDEO_MIME_TYPES,
    GeminiProcessingError,
    StreamTruncatedError,
    UnifiedResponse,
    _call_direct_gemini,
    _capture_stream_usage,
    _PartialStreamYielded,
    _RegionStreamFailed,
    _stream_vertex_region,
    _try_ai_studio_fallback,
    _try_direct_gemini_models,
    _try_stream_ai_studio,
    _try_stream_vertex_fallback_chain,
    _try_vertex_fallback_chain,
    call_gemini_with_fallback,
    call_openrouter,
    execute_embed_content_with_fallback,
    execute_with_backoff,
    extract_retry_delay,
    get_openrouter_api_key,
    get_vertex_client,
    get_vertex_client_for_location,
    is_cascadable_error,
    is_quota_cap_error,
    is_rate_limit_error,
    stream_gemini_direct,
    vertex_region_fallback_chain,
)

# Supported public surface. Underscore-private re-exports above exist only as
# ``mock.patch`` seams for the historical flat-module layout; they are not API.
__all__ = [
    "APPLICATION_JSON",
    "KNOWN_GEMINI_MODELS",
    "MIME_OCTET_STREAM",
    "MIME_PDF",
    "MODEL_GEMINI_FLASH",
    "MODEL_GEMINI_FLASH_LITE",
    "MODEL_GEMINI_PRO",
    "MODEL_OPENROUTER_FREE",
    "PREFIX_GOOGLE",
    "VAL_ERROR_UNAVAILABLE",
    "VIDEO_MIME_TYPES",
    "BudgetExceededException",
    "GeminiProcessingError",
    "StreamTruncatedError",
    "UnifiedResponse",
    "calculate_embedding_cost",
    "calculate_gemini_cost",
    "calculate_openrouter_cost",
    "enforce_monthly_budget",
    "execute_embed_content_with_fallback",
    "execute_with_backoff",
    "extract_retry_delay",
    "fetch_realtime_model_pricing",
    "generate_llm_content_unified",
    "generate_llm_stream_unified",
    "get_cheapest_regional_gemini_model",
    "get_vertex_client",
    "get_vertex_client_for_location",
    "is_quota_cap_error",
    "is_rate_limit_error",
    "parse_refinement_output",
    "record_llm_spend",
    "record_unified_response_spend",
    "resolve_model_name",
    "resolve_realtime_pricing",
    "usage_token_counts",
]
