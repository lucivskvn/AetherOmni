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
from collections.abc import Generator, Iterator
from typing import Any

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

    if snapshot.budget_exceeded:
        raise BudgetExceededException(
            f"Monthly budget limit of ${snapshot.cap:.2f} USD has been reached. "
            f"Current usage: ${snapshot.total_spent:.4f} USD."
        )


def generate_llm_content_unified(
    prompt: str,
    *,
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
    model names to stable alternatives. Token usage and USD spend are NOT
    recorded here — callers must route the unified response through
    record_unified_response_spend; trusting a transport-level guarantee that
    does not exist silently evades the monthly budget.
    """

    # Normalise Unicode (e.g. Arabic/Harakat) to NFC to prevent diacritic stripping
    prompt = unicodedata.normalize("NFC", prompt)
    if system_instruction:
        system_instruction = unicodedata.normalize("NFC", system_instruction)

    model_name = _routing.resolve_model_name(model_name)
    openrouter_api_key = _transport.get_openrouter_api_key()

    final_model, use_openrouter = _routing.determine_api_routing(model_name, bool(files), openrouter_api_key)

    if use_openrouter and files:
        # The OpenRouter transport carries no file parts — an explicit
        # openrouter/… model with files= would otherwise answer from the text
        # prompt alone, a plausible-looking response grounded in nothing
        # (audit round 13). Route to the file-carrying Gemini lane instead.
        logger.warning(
            "[Gateway] Model %s routed to OpenRouter but %d file part(s) were supplied; "
            "OpenRouter transport cannot carry files — falling back to Gemini vision routing.",
            final_model,
            len(files),
        )
        return generate_llm_content_unified(
            prompt, system_instruction=system_instruction, model_name=_transport.MODEL_GEMINI_FLASH, files=files
        )

    if use_openrouter:
        if not openrouter_api_key:
            logger.warning(
                "[Gateway] OpenRouter model selected but OPENROUTER_API_KEY is missing. Falling back to Gemini."
            )
            return generate_llm_content_unified(
                prompt, system_instruction=system_instruction, model_name=_transport.MODEL_GEMINI_FLASH, files=files
            )

        try:
            return _transport.call_openrouter(prompt, system_instruction=system_instruction, model_name=final_model)
        except _transport.AbnormalFinishError as rejection:
            if rejection.finish_reason == "error":
                # An upstream-error finish is NOT input-deterministic — it is a
                # transient provider failure wearing the abnormal-finish type
                # (the validation must still reject the partial response, but
                # nothing about the input caused it). Cross-provider fallback
                # is exactly the resilience the generic branch exists for, so
                # stripping it here was a regression (CodeRabbit round-2 on
                # round-15 SPEND). The error leg's billed tokens are recorded
                # in-gateway before falling back: once the fallback succeeds
                # the caller never sees this leg, and swallowing it would
                # recreate the original SPEND-F1 invisibility for exactly the
                # finishes that hit production most.
                record_llm_spend(
                    rejection.billed_model or final_model,
                    rejection.input_tokens,
                    rejection.output_tokens,
                    log_tag="[Gateway Spend/OR-Error]",
                    served_flex=rejection.served_flex,
                )
                logger.warning(
                    f"[Gateway] OpenRouter {final_model} upstream error finish. "
                    f"Falling back to direct Gemini model {_transport.MODEL_GEMINI_FLASH} for resilience."
                )
                return generate_llm_content_unified(
                    prompt, system_instruction=system_instruction, model_name=_transport.MODEL_GEMINI_FLASH, files=files
                )
            # Input-deterministic rejections (length, content_filter) never
            # cascade (round-15 SPEND-F1): the type's own contract forbids
            # re-billing the identical input across tiers, and the swallow
            # simultaneously destroyed the billed-token carriage before the
            # caller's rejection-spend accounting could record it — spend
            # invisibility AND a second deterministic paid failure. Propagate
            # with carriage intact.
            raise
        except Exception as or_err:
            logger.warning(
                f"[Gateway] OpenRouter request failed for model {final_model}: {or_err}. "
                f"Falling back to direct Gemini model {_transport.MODEL_GEMINI_FLASH} for resilience."
            )
            return generate_llm_content_unified(
                prompt, system_instruction=system_instruction, model_name=_transport.MODEL_GEMINI_FLASH, files=files
            )
    else:
        return _transport.call_gemini_with_fallback(
            prompt,
            system_instruction=system_instruction,
            final_model=final_model,
            files=files,
            openrouter_api_key=openrouter_api_key,
        )


def _record_stream_usage_spend(
    model_name: str,
    usage: Any,
    *,
    approx_input_chars: int = 0,
    approx_output_chars: int = 0,
    extra_input_tokens: int = 0,
    extra_output_tokens: int = 0,
) -> None:
    """Persist token spend observed on a streaming response (last-chunk usage_metadata).

    Gemini streaming carries usage_metadata only on the final chunk, which a
    client disconnect never receives. When the provider-reported counts are
    absent the spend is estimated from emitted/prompt text volume (chars/4
    heuristic, erring toward the input side for RAG prompts) so abort-retry
    loops cannot evade the monthly budget while provider cost accrues.
    """
    input_tokens, output_tokens = usage_token_counts(usage)
    if output_tokens <= 0 and approx_output_chars > 0:
        output_tokens = max(1, approx_output_chars // 4)
    if input_tokens <= 0 and output_tokens > 0 and approx_input_chars > 0:
        input_tokens = max(1, approx_input_chars // 4)
    # Carry tokens are provider-observed spend from failover-abandoned legs;
    # they are added after the estimation heuristics, which only ever fill in
    # for the final leg's missing usage and never overlap the carries.
    input_tokens += extra_input_tokens
    output_tokens += extra_output_tokens
    # Served-tier truth lives in usage_metadata.traffic_type (STREAM-F4): a
    # flex-served stream bills at half the standard rate, and dropping the
    # flag would overcount the ledger 2x. The sink already carries the object;
    # extraction failure must degrade to standard pricing, never crash.
    served_flex = False
    if usage is not None:
        try:
            served_flex = _transport.traffic_type_from_usage(usage) == _transport.TRAFFIC_TYPE_FLEX
        except Exception:
            served_flex = False
    record_llm_spend(model_name, input_tokens, output_tokens, log_tag="[Gateway Stream]", served_flex=served_flex)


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


def _stream_gemini_with_spend(
    prompt: str, system_instruction: str | None, final_model: str
) -> Generator[str, None, tuple[bool, bool]]:
    """Yield Gemini stream chunks while guaranteeing spend recording.

    The ``(streamed, truncated)`` outcome is the generator return value,
    captured by the caller through ``yield from`` so truncation handling stays
    out of the spend finally-path.
    """
    streamed = False
    usage_sink: StreamUsageSink = {}
    emitted_chars = 0
    gemini_model = final_model
    if gemini_model.startswith(_transport.PREFIX_GOOGLE):
        gemini_model = gemini_model.replace(_transport.PREFIX_GOOGLE, "")
    try:
        for chunk in _transport.stream_gemini_direct(final_model, prompt, system_instruction, usage_sink):
            # Account the chunk before yielding it: once handed to the
            # caller the provider cost is incurred, and a client abort at
            # the yield must still see the volume in the finally ledger.
            streamed = True
            emitted_chars += len(chunk)
            yield chunk
    finally:
        # Usage metadata without any yielded chunk is real provider spend too:
        # a blocked or empty completion still consumed the input tokens, and
        # skipping the ledger here would make that whole class invisible to
        # the monthly budget. The carry tokens matter as much as fresh usage:
        # when every failover leg dies before its first emission, the sink
        # holds ONLY folded carry tokens — a guard blind to them drops the
        # whole cascade's input-token spend exactly when the outage was worst.
        if (
            streamed
            or usage_sink.get("usage")
            or usage_sink.get(_transport.CARRY_INPUT_TOKENS_KEY)
            or usage_sink.get(_transport.CARRY_OUTPUT_TOKENS_KEY)
        ):
            # Streamed tokens bypass the non-streaming cost accounting path.
            # The finally placement matters: a client disconnect raises
            # GeneratorExit at the yield, skipping any post-loop recording —
            # abort-retry loops would otherwise evade the monthly budget
            # entirely while provider cost accrues. Usage metadata lives on
            # the provider's final chunk, so aborted streams estimate spend
            # from text volume instead.
            try:
                _record_stream_usage_spend(
                    gemini_model,
                    usage_sink.get("usage"),
                    approx_input_chars=len(prompt) + len(system_instruction or ""),
                    approx_output_chars=emitted_chars,
                    extra_input_tokens=int(usage_sink.get(_transport.CARRY_INPUT_TOKENS_KEY, 0) or 0),
                    extra_output_tokens=int(usage_sink.get(_transport.CARRY_OUTPUT_TOKENS_KEY, 0) or 0),
                )
            except Exception:
                # GeneratorExit teardown must not convert a routine client
                # abort into an exception escaping generator.close(): the
                # ledger write is best-effort here and its loss must not
                # corrupt response teardown.
                logger.warning("[Gateway Stream] Stream usage spend write failed during teardown.", exc_info=True)
    return streamed, bool(usage_sink.get("truncated"))


def generate_llm_stream_unified(
    prompt: str,
    *,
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
        streamed, truncated = yield from _stream_gemini_with_spend(prompt, system_instruction, final_model)
        if streamed:
            if truncated:
                # The provider stream died mid-answer. Raising (rather than
                # ending silently) lets callers avoid caching the partial
                # answer as a complete response.
                raise _transport.StreamTruncatedError("LLM stream ended before completion; answer may be truncated.")
            return

    # Fallback: non-streaming unified generation yielded as a single block.
    # Record spend whenever a response exists — an empty-text reply can still
    # carry provider-reported usage that must reach the monthly ledger.
    try:
        full_resp = generate_llm_content_unified(prompt, system_instruction=system_instruction, model_name=final_model)
    except _transport.AbnormalFinishError as rejection:
        # STREAM-F3: a rejected fallback generation still billed its partial
        # tokens, and this lane was the one path where that spend evaporated —
        # the sync sibling records it before propagating (rag/core.py), the
        # pipeline tasks flush it at the task boundary; mirror them exactly.
        record_llm_spend(
            rejection.billed_model or final_model,
            rejection.input_tokens,
            rejection.output_tokens,
            log_tag="[Gateway Stream Spend/Rejection]",
            served_flex=rejection.served_flex,
        )
        raise
    if full_resp:
        record_unified_response_spend(full_resp)
        if full_resp.text:
            yield full_resp.text


# --- Facade re-exports -------------------------------------------------------
# Preserve the historical extractor.llm.llm_gateway.* surface. New code
# should import from (and patch) the defining submodule directly.

from extractor.llm.llm_pricing import (  # noqa: F401
    calculate_embedding_cost,
    calculate_gemini_cost,
    calculate_openrouter_cost,
    fetch_realtime_model_pricing,
    get_cached_realtime_pricing,
    record_embedding_spend,
    resolve_realtime_pricing,
)
from extractor.llm.llm_response_parsing import parse_refinement_output
from extractor.llm.llm_routing import (  # noqa: F401
    KNOWN_GEMINI_MODELS,
    determine_api_routing,
    get_cheapest_regional_gemini_model,
    resolve_model_name,
)
from extractor.llm.llm_transport import (  # noqa: F401
    APPLICATION_JSON,
    MIME_OCTET_STREAM,
    MIME_PDF,
    MODEL_GEMINI_FLASH,
    MODEL_GEMINI_FLASH_LITE,
    MODEL_GEMINI_PRO,
    MODEL_OPENROUTER_FREE,
    PREFIX_GOOGLE,
    TRAFFIC_TYPE_FLEX,
    VAL_ERROR_UNAVAILABLE,
    VIDEO_MIME_TYPES,
    AbnormalFinishError,
    GeminiProcessingError,
    StreamTruncatedError,
    UnifiedResponse,
    call_gemini_with_fallback,
    call_openrouter,
    capped_thinking_config_kwargs,
    execute_embed_content_with_fallback,
    execute_with_backoff,
    extract_retry_delay,
    get_openrouter_api_key,
    get_vertex_client,
    get_vertex_client_for_location,
    get_vertex_flex_client,
    is_cascadable_error,
    is_quota_cap_error,
    is_rate_limit_error,
    primary_vertex_region,
    raise_if_truncated,
    stream_gemini_direct,
    usage_traffic_type,
    vertex_region_fallback_chain,
)

# ``__all__`` declares the supported public surface. Satellite names bound
# above but absent from ``__all__`` (e.g. ``call_openrouter``,
# ``stream_gemini_direct``) remain importable attributes solely as
# ``mock.patch`` seams for tests — new code should import them from the
# defining submodule. Patching ``llm_gateway.<name>`` intercepts only
# callers that resolve the name through this facade.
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
    "TRAFFIC_TYPE_FLEX",
    "VAL_ERROR_UNAVAILABLE",
    "VIDEO_MIME_TYPES",
    "AbnormalFinishError",
    "BudgetExceededException",
    "GeminiProcessingError",
    "StreamTruncatedError",
    "UnifiedResponse",
    "calculate_embedding_cost",
    "calculate_gemini_cost",
    "calculate_openrouter_cost",
    "capped_thinking_config_kwargs",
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
    "get_vertex_flex_client",
    "is_quota_cap_error",
    "is_rate_limit_error",
    "parse_refinement_output",
    "record_llm_spend",
    "record_unified_response_spend",
    "resolve_model_name",
    "resolve_realtime_pricing",
    "usage_token_counts",
    "usage_traffic_type",
]
