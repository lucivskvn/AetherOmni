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
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx  # noqa: F401  # patch seam: tests patch extractor.llm.llm_gateway.httpx.*
from django.conf import settings  # noqa: F401  # patch seam: tests patch llm_gateway.settings
from django.utils import timezone
from google.genai import types  # noqa: F401  # consumed as llm_gateway.types by quiz_studio

from extractor.llm import llm_routing as _routing, llm_transport as _transport
from extractor.llm.llm_pricing import record_llm_spend, usage_token_counts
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
    from django.db import models

    from extractor.models import MonthlySpendLog, SourceDocument, SystemSettings

    now = timezone.now()
    first_of_month = datetime(now.year, now.month, 1, tzinfo=UTC)

    # EDGE-03 / Q2 fix: Deleted documents (flushed to log before removal).
    # Single-read detail keeps the KV and ledger legs consistent: a separate
    # ledger probe could succeed after the total's ledger leg failed, letting
    # an undercounted total bypass the cap (divergent-read window).
    logged_spent, spend_read_complete = MonthlySpendLog.total_for_month_detail(now.year, now.month)

    if is_offline():
        # Attribute spend by updated_at (last pipeline activity), not
        # created_at: a document created last month but processed this month
        # consumed this month's budget (AUD-303).
        live_spent = SourceDocument.objects.filter(updated_at__gte=first_of_month).aggregate(
            total=models.Sum("cost_usd")
        )["total"] or Decimal("0.0")
        settings_obj = SystemSettings.get_or_create_settings()
        monthly_cap = Decimal(str(settings_obj.monthly_budget_usd))
    else:
        from extractor import surreal_db
        from extractor.utils import format_datetime

        # Fail closed: any spend leg that could not be read (KV aggregate or
        # ledger) undercounts the monthly total and would bypass the cap.
        if not spend_read_complete:
            raise RuntimeError("Monthly spend read is incomplete; failing closed on budget check.")

        # EDGE-03 / Q2 decision: SurrealDB BEGIN TRANSACTION block for atomic budget evaluation.
        # Reconciliation rows for still-live documents (flush committed but the
        # delete rolled back) are excluded so their spend is not double-counted
        # alongside the live leg — mirrors deleted_document_spend_total.
        transaction_sql = """
        BEGIN TRANSACTION;
        LET $live = (SELECT math::sum(cost_usd) AS total FROM documents WHERE updated_at >= <datetime> $first_of_month GROUP ALL);
        LET $spent = IF array::len($live) > 0 AND $live[0].total != NONE THEN $live[0].total ELSE 0.0 END;
        LET $live_doc_uuids = (SELECT VALUE doc_uuid FROM documents);
        LET $deleted = (SELECT math::sum(cost_usd) AS total FROM document_spend_reconciliations WHERE year = $year AND month = $month AND doc_uuid NOTINSIDE $live_doc_uuids GROUP ALL);
        LET $deleted_spent = IF array::len($deleted) > 0 AND $deleted[0].total != NONE THEN $deleted[0].total ELSE 0.0 END;
        LET $settings = (SELECT monthly_budget_usd FROM system_settings:1);
        LET $cap = IF array::len($settings) > 0 AND $settings[0].monthly_budget_usd != NONE THEN $settings[0].monthly_budget_usd ELSE 10.0 END;
        RETURN { live_spent: $spent, deleted_spent: $deleted_spent, cap: $cap };
        COMMIT TRANSACTION;
        """
        res = surreal_db.last_non_null_result(
            surreal_db.run(
                transaction_sql,
                {"first_of_month": format_datetime(first_of_month), "year": now.year, "month": now.month},
            )
        )
        # Fail closed: a malformed result must not silently zero out spend.
        if not isinstance(res, dict) or not {"live_spent", "deleted_spent", "cap"}.issubset(res):
            raise RuntimeError("SurrealDB budget evaluation returned an unexpected result; failing closed.")
        live_spent = Decimal(str(res.get("live_spent") or 0.0))
        deleted_spent = Decimal(str(res.get("deleted_spent") or 0.0))
        # A configured cap of 0 must halt spend; only a missing value defaults.
        cap_value = res.get("cap")
        monthly_cap = Decimal(str(10.0 if cap_value is None else cap_value))

    if is_offline():
        deleted_spent = Decimal("0.0")
    total_spent = live_spent + logged_spent + deleted_spent

    if total_spent >= monthly_cap:
        raise BudgetExceededException(
            f"Monthly budget limit of ${monthly_cap:.2f} USD has been reached. Current usage: ${total_spent:.4f} USD."
        )


def generate_llm_content_unified(
    prompt: str,
    system_instruction: str | None = None,
    model_name: str | None = None,
    files: list[Any] | None = None,
) -> Any:
    """
    Unified LLM API gateway supporting direct Google Gemini and OpenRouter (via HTTP).
    Features:
      1. Intelligent Auto-Routing (routes vision/heavy files to Gemini and standard text tasks to OpenRouter free if key exists).
      2. Progressive Deprecation Fallback Chain (catches retired/deleted Gemini models and cascades to stable alternatives).
      3. Accurate token usage and USD cost tracking.
      4. NFC Unicode normalisation applied to prompt before dispatch.
      5. Structured JSON query result generation.
    """
    import unicodedata

    # Normalise Unicode (e.g. Arabic/Harakat) to NFC to prevent diacritic stripping
    prompt = unicodedata.normalize("NFC", prompt)
    if system_instruction:
        system_instruction = unicodedata.normalize("NFC", system_instruction)

    model_name = _routing._resolve_model_name(model_name)
    openrouter_api_key = _transport._get_openrouter_api_key()

    final_model, use_openrouter = _routing._determine_api_routing(model_name, bool(files), openrouter_api_key)

    # Execution based on API Provider
    if use_openrouter:
        if not openrouter_api_key:
            # Try to run via direct Gemini fallback if key is missing
            logger.warning(
                "[Gateway] OpenRouter model selected but OPENROUTER_API_KEY is missing. Falling back to Gemini."
            )
            return generate_llm_content_unified(prompt, system_instruction, _transport.MODEL_GEMINI_FLASH, files)

        try:
            return _transport._call_openrouter(prompt, system_instruction, final_model)
        except Exception as or_err:
            logger.warning(
                f"[Gateway] OpenRouter request failed for model {final_model}: {or_err}. "
                f"Falling back to direct Gemini model {_transport.MODEL_GEMINI_FLASH} for resilience."
            )
            return generate_llm_content_unified(prompt, system_instruction, _transport.MODEL_GEMINI_FLASH, files)
    else:
        return _transport._call_gemini_with_fallback(prompt, system_instruction, final_model, files, openrouter_api_key)


def _record_stream_usage_spend(model_name: str, usage: Any) -> None:
    """Persist token spend observed on a streaming response (last-chunk usage_metadata)."""
    in_tok, out_tok = usage_token_counts(usage)
    record_llm_spend(model_name, in_tok, out_tok, log_tag="[Gateway Stream]")


def record_unified_response_spend(resp: Any) -> None:
    """Persist spend for a non-streaming UnifiedResponse (provider cost already computed)."""
    try:
        record_llm_spend(
            str(getattr(resp, "model", "") or ""),
            int(getattr(resp, "input_tokens", 0) or 0),
            int(getattr(resp, "output_tokens", 0) or 0),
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
    """
    import unicodedata

    prompt = unicodedata.normalize("NFC", prompt)
    if system_instruction:
        system_instruction = unicodedata.normalize("NFC", system_instruction)

    model_name = _routing._resolve_model_name(model_name)
    openrouter_api_key = _transport._get_openrouter_api_key()
    final_model, use_openrouter = _routing._determine_api_routing(model_name, False, openrouter_api_key)

    if not use_openrouter:
        streamed = False
        usage_sink: dict[str, Any] = {}
        gemini_model = final_model
        if gemini_model.startswith(_transport.PREFIX_GOOGLE):
            gemini_model = gemini_model.replace(_transport.PREFIX_GOOGLE, "")
        for chunk in _transport._stream_gemini_direct(final_model, prompt, system_instruction, usage_sink):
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
                raise _transport._StreamTruncatedError("LLM stream ended before completion; answer may be truncated.")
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
    _get_cached_realtime_pricing,
    _parse_openrouter_pricing_response,
    _record_embedding_spend,
    _soft_match_pricing,
    calculate_embedding_cost,
    calculate_gemini_cost,
    calculate_openrouter_cost,
    fetch_realtime_model_pricing,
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
    _determine_api_routing,
    _resolve_model_name,
    get_cheapest_regional_gemini_model,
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
    UnifiedResponse,
    _call_direct_gemini,
    _call_gemini_with_fallback,
    _call_openrouter,
    _capture_stream_usage,
    _get_openrouter_api_key,
    _is_cascadable_error,
    _PartialStreamYielded,
    _RegionStreamFailed,
    _stream_gemini_direct,
    _stream_vertex_region,
    _StreamTruncatedError,
    _try_ai_studio_fallback,
    _try_direct_gemini_models,
    _try_stream_ai_studio,
    _try_stream_vertex_fallback_chain,
    _try_vertex_fallback_chain,
    _vertex_region_fallback_chain,
    execute_embed_content_with_fallback,
    execute_with_backoff,
    extract_retry_delay,
    get_vertex_client,
    get_vertex_client_for_location,
    is_quota_cap_error,
    is_rate_limit_error,
)
