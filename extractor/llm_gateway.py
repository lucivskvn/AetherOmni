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


from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
from django.conf import settings
from django.utils import timezone

from extractor.file_ingest import VIDEO_FILE_EXTENSIONS  # noqa: F401
from extractor.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)

MODEL_GEMINI_FLASH_LITE = "gemini-2.5-flash-lite"
MODEL_GEMINI_FLASH = "gemini-2.5-flash"
MODEL_GEMINI_PRO = "gemini-2.5-pro"

# Canonical video extensions live in file_ingest (re-exported above); their
# Gemini MIME types stay here with the LLM routing that consumes them.
VIDEO_MIME_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
}
MODEL_OPENROUTER_FREE = "openrouter/free"
_NOT_FOUND = "not found"
PREFIX_GOOGLE = "google/"

# Shared Constants to avoid SonarQube Duplication smell
# Google GenAI imports (google-genai is a required dependency)
from google import genai
from google.genai import types
from google.genai.errors import APIError  # noqa: F401 - re-exported for view_quiz

from extractor.request_utils import APPLICATION_JSON

VAL_ERROR_UNAVAILABLE = "GEMINI_API_KEY is not configured and Vertex AI is unavailable."
# Note: MODEL_GEMINI_FLASH is defined at module top (line ~37); not redefined here.
MIME_PDF = "application/pdf"
MIME_OCTET_STREAM = "application/octet-stream"


@dataclass
class UnifiedResponse:
    """Unified response wrapper returned by all LLM gateway functions."""

    text: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    model_used: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
            "model_used": self.model_used,
        }


class BudgetExceededException(Exception):
    """Raised when cumulative extraction costs for the month exceed the set budget."""


class GeminiProcessingError(Exception):
    """Raised when the Gemini API processing or upload fails."""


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

    # EDGE-03 / Q2 fix: Deleted documents (flushed to log before removal)
    logged_spent = MonthlySpendLog.total_for_month(now.year, now.month)

    if is_offline():
        # Attribute spend by updated_at (last pipeline activity), not
        # created_at: a document created last month but processed this month
        # consumed this month's budget (AUD-303).
        live_spent = SourceDocument.objects.filter(updated_at__gte=first_of_month).aggregate(
            total=models.Sum("cost_usd")
        )["total"] or Decimal("0.0")
        settings_obj = SystemSettings.get_settings()
        monthly_cap = Decimal(str(settings_obj.monthly_budget_usd))
    else:
        from extractor import surreal_db
        from extractor.utils import format_datetime

        # Fail closed: MonthlySpendLog.total_for_month treats a failed ledger
        # read as zero spend, which would silently bypass the monthly budget.
        if surreal_db.monthly_spend_ledger_total(now.year, now.month) is None:
            raise RuntimeError("Monthly spend ledger is unavailable; failing closed on budget check.")

        # EDGE-03 / Q2 decision: SurrealDB BEGIN TRANSACTION block for atomic budget evaluation
        transaction_sql = """
        BEGIN TRANSACTION;
        LET $live = (SELECT math::sum(cost_usd) AS total FROM documents WHERE updated_at >= <datetime> $first_of_month GROUP ALL);
        LET $spent = IF array::len($live) > 0 AND $live[0].total != NONE THEN $live[0].total ELSE 0.0 END;
        LET $deleted = (SELECT math::sum(cost_usd) AS total FROM document_spend_reconciliations WHERE year = $year AND month = $month GROUP ALL);
        LET $deleted_spent = IF array::len($deleted) > 0 AND $deleted[0].total != NONE THEN $deleted[0].total ELSE 0.0 END;
        LET $settings = (SELECT monthly_budget_usd FROM system_settings:1);
        LET $cap = IF array::len($settings) > 0 AND $settings[0].monthly_budget_usd != NONE THEN $settings[0].monthly_budget_usd ELSE 10.0 END;
        RETURN { live_spent: $spent, deleted_spent: $deleted_spent, cap: $cap };
        COMMIT TRANSACTION;
        """
        res = surreal_db._last_non_null_result(
            surreal_db._run(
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


def _get_openrouter_api_key() -> str:
    """SEC-02 fix: Resolve OPENROUTER_API_KEY strictly from environment variable / GCP Secret Manager.

    Database storage is disabled per Q1 DevSecOps policy to prevent CWE-312 plaintext credential leaks.
    """
    return os.getenv("OPENROUTER_API_KEY", "").strip()


def _call_openrouter(prompt: str, system_instruction: str | None, model_name: str) -> UnifiedResponse:
    """
    Helper function to dispatch completions requests to OpenRouter over HTTPS.
    """
    url = "https://openrouter.ai/api/v1/chat/completions"
    api_key = _get_openrouter_api_key()

    messages = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": prompt})

    # Use APP_URL from settings (no hardcoded localhost referer in production)
    app_url = str(getattr(settings, "APP_URL", None) or os.getenv("APP_URL", "http://localhost:8080"))
    headers: dict[str, str] = {
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": app_url,
        "X-Title": "KORDA",
        "Content-Type": APPLICATION_JSON,
    }

    payload = {"model": model_name, "messages": messages, "temperature": 0.2}

    # SEC-05 fix: Execute POST request using httpx with explicit SSL verification
    try:
        response = httpx.post(url, json=payload, headers=headers, timeout=60.0, verify=True)
        response.raise_for_status()
        result = response.json()
        choice_list = result.get("choices") or []
        if not choice_list:
            raise GeminiProcessingError("OpenRouter response contained no choices.")
        choice = choice_list[0].get("message", {})
        text_content = choice.get("content", "")

        # Parse token usage
        usage = result.get("usage", {})
        input_tokens = usage.get("prompt_tokens", 0)
        output_tokens = usage.get("completion_tokens", 0)

        cost = calculate_openrouter_cost(model_name, input_tokens, output_tokens)

        return UnifiedResponse(text_content, input_tokens, output_tokens, cost, model_name)

    except Exception as e:
        logger.exception("[Gateway Error] OpenRouter request failed for %s.", model_name)
        raise GeminiProcessingError(f"OpenRouter routing error: {e!s}") from e


def _try_vertex_fallback_chain(model_name, contents, config):
    for region in _vertex_region_fallback_chain():
        vertex_client = get_vertex_client_for_location(region)
        if vertex_client:
            try:
                logger.info(
                    "[Gateway] Attempting generation on Vertex AI in %s using model %s...",
                    region,
                    model_name,
                )
                response = execute_with_backoff(
                    vertex_client.models.generate_content, model=model_name, contents=contents, config=config
                )
                input_tokens, output_tokens = usage_token_counts(getattr(response, "usage_metadata", None))
                cost = calculate_gemini_cost(model_name, input_tokens, output_tokens)
                return UnifiedResponse(response.text, input_tokens, output_tokens, cost, model_name)
            except Exception as e:
                if is_quota_cap_error(e):
                    # All fallback-chain regions share the same project quota;
                    # further regions cannot succeed. Return None so the caller
                    # can still try the independent AI Studio quota pool.
                    return None
                logger.warning("[Gateway] Vertex AI generation in region %s failed: %s.", region, e)
    return None


def _try_ai_studio_fallback(model_name, contents, config):
    api_key = getattr(settings, "GEMINI_API_KEY", "")
    if api_key and api_key.strip().lower() in ["", "none", "your-gemini-api-key", "placeholder"]:
        api_key = None

    if api_key:
        try:
            logger.info("[Gateway] Attempting generation on AI Studio fallback using model %s...", model_name)
            client = genai.Client(api_key=api_key)
            response = execute_with_backoff(
                client.models.generate_content, model=model_name, contents=contents, config=config
            )
            input_tokens, output_tokens = usage_token_counts(getattr(response, "usage_metadata", None))
            cost = calculate_gemini_cost(model_name, input_tokens, output_tokens)
            return UnifiedResponse(response.text, input_tokens, output_tokens, cost, model_name)
        except Exception as e:
            logger.warning("[Gateway] AI Studio generation failed: %s.", e)
    return None


def _call_direct_gemini(
    prompt: str,
    system_instruction: str | None,
    model_name: str,
    files: list[Any] | None = None,
) -> UnifiedResponse:
    """
    Helper function to dispatch completions requests directly to Google Gemini API.
    Attempts Vertex AI across the VERTEX_REGION_FALLBACK_CHAIN and falls back to AI Studio if needed.
    """
    config = types.GenerateContentConfig(temperature=0.2)
    if system_instruction:
        config.system_instruction = system_instruction

    contents = []
    if files:
        contents.extend(files)
    contents.append(prompt)

    # 1. Try Vertex AI via ADC across regional fallback chain
    res = _try_vertex_fallback_chain(model_name, contents, config)
    if res:
        return res

    # 2. Fallback to AI Studio key
    res = _try_ai_studio_fallback(model_name, contents, config)
    if res:
        return res

    raise ValueError("Generation failed: both Vertex AI and AI Studio pathways are exhausted.")


# Allowlist of valid Gemini / Vertex model IDs (without google/ prefix).
# If a model name from the DB or config is not on this list and doesn't look
# like a qualified OpenRouter path, it will be replaced with the default to
# prevent 404 errors from stale or mis-typed configurations.
KNOWN_GEMINI_MODELS: frozenset[str] = frozenset(
    {
        MODEL_GEMINI_FLASH,
        MODEL_GEMINI_FLASH_LITE,
        MODEL_GEMINI_PRO,
        "gemini-3.1-pro",
        "auto",
    }
)


def get_cheapest_regional_gemini_model(region: str | None = None, is_vision: bool = False) -> str:
    """
    Resolve a cost-effective Gemini model for the configured region.

    Selects the candidate with the lowest combined prompt+completion token
    price from the cached realtime pricing feed. Candidates without pricing
    data are skipped; when none resolve, falls back to the preferred
    Flash/Flash-Lite defaults. Regional model availability is not probed —
    the region fallback chain in the callers handles unavailability.
    Result is cached for 24 hours.
    """
    from django.core.cache import cache

    resolved_region = region or os.getenv("CLOUD_ML_REGION") or os.getenv("GOOGLE_CLOUD_REGION") or "asia-southeast1"
    cache_key = f"cheapest_gemini_model_{resolved_region}_{is_vision}"
    cached_model = cache.get(cache_key)
    if cached_model:
        return cached_model

    # Prioritized candidate models ordered by cost efficiency (cheapest first)
    if is_vision:
        candidates = [
            MODEL_GEMINI_FLASH,  # $0.075/1M - state of the art multimodal
            MODEL_GEMINI_FLASH_LITE,  # $0.038/1M
            "gemini-2.0-flash",
            "gemini-1.5-flash",
            MODEL_GEMINI_PRO,
        ]
    else:
        candidates = [
            MODEL_GEMINI_FLASH_LITE,  # $0.038/1M
            MODEL_GEMINI_FLASH,  # $0.075/1M
            "gemini-2.0-flash-lite",
            "gemini-2.0-flash",
            "gemini-1.5-flash",
            MODEL_GEMINI_PRO,
        ]

    if is_offline() or os.getenv("CI"):
        selected_model = candidates[0]
    else:
        priced: list[tuple[Decimal, str]] = []
        for candidate in candidates:
            rt = resolve_realtime_pricing(candidate)
            if rt:
                priced.append((rt[0] + rt[1], candidate))
        if priced:
            selected_model = min(priced, key=lambda item: item[0])[1]
        else:
            selected_model = next(
                (c for c in candidates if c in {MODEL_GEMINI_FLASH, MODEL_GEMINI_FLASH_LITE}),
                candidates[0],
            )

    cache.set(cache_key, selected_model, 86400)
    return selected_model


def _resolve_model_name(model_name: str | None) -> str:
    from extractor.models import SystemSettings

    if not model_name:
        try:
            settings_obj = SystemSettings.get_settings()
            model_name = settings_obj.selected_model
        except Exception:
            logger.warning("[Gateway] Failed to resolve configured model; falling back to 'auto'", exc_info=True)
            model_name = "auto"
    else:
        model_name = str(model_name)

    # Strip the google/ prefix for direct Vertex calls
    if model_name.startswith(PREFIX_GOOGLE):
        model_name = model_name.replace(PREFIX_GOOGLE, "")

    # Guard against stale / invalid Gemini model names persisted in the DB.
    # OpenRouter models contain '/' — those are intentionally non-Gemini, skip.
    if "/" not in model_name and model_name not in KNOWN_GEMINI_MODELS:
        cheapest_fallback = get_cheapest_regional_gemini_model()
        logger.warning(
            "[Gateway] Unknown Gemini model '%s' in configuration. Falling back to dynamic cheapest model '%s'.",
            model_name,
            cheapest_fallback,
        )
        model_name = cheapest_fallback

    return model_name


def _determine_api_routing(model_name: str, is_vision: bool, openrouter_api_key: str) -> tuple[str, bool]:
    final_model = model_name
    use_openrouter = False

    if model_name == "auto":
        if is_vision:
            # Dynamically query and select the cheapest vision-capable Gemini model in the current region
            final_model = get_cheapest_regional_gemini_model(is_vision=True)
        else:
            if openrouter_api_key:
                final_model = MODEL_OPENROUTER_FREE
                use_openrouter = True
            else:
                # Dynamically query and select the cheapest Gemini model in the current region
                final_model = get_cheapest_regional_gemini_model(is_vision=False)
    else:
        # Check if the requested model is an OpenRouter model (has '/' but is not google/)
        if "/" in model_name and not model_name.startswith(PREFIX_GOOGLE):
            use_openrouter = True

    return final_model, use_openrouter


# Status codes worth cascading to the next model/region/provider: the failure
# is specific to this endpoint or transient. Everything else — 400 bad
# request, 401/403 auth, 413 payload, 422 — fails identically everywhere and
# must surface immediately instead of burning the whole fallback chain.
_CASCADE_STATUS_CODES = {404, 408, 409, 425, 429, 500, 502, 503, 504}
_NON_CASCADE_STATUS_CODES = {400, 401, 402, 403, 413, 422}

# Message-only fallback (no structured status): restricted to model
# availability wording. Broad terms like "invalid" or "permission" match
# unrelated failures (bad API key, content policy) and caused infinite
# cascades across every model, region, and provider (AUD-298).
_CASCADE_MESSAGE_TERMS = (
    "not_found",
    "not found",
    "does not exist",
    "no longer available",
    "deprecated",
    "retired",
    "is not supported",
    "model_not_found",
    "resource_exhausted",
    "rate limit",
    "quota",
    "internal",
    "unavailable",
    "service unavailable",
    "timeout",
    "timed out",
)


def _is_cascadable_error(err: Exception) -> bool:
    status = getattr(err, "status_code", None) or getattr(err, "code", None)
    if status is not None:
        try:
            status = int(status)
        except TypeError, ValueError:
            status = None
    if status in _NON_CASCADE_STATUS_CODES:
        return False
    if status in _CASCADE_STATUS_CODES:
        return True
    if status is not None:
        return False
    err_msg = str(err).lower()
    return any(term in err_msg for term in _CASCADE_MESSAGE_TERMS)


def _try_direct_gemini_models(
    prompt: str, system_instruction: str | None, files: list[Any] | None, fallback_list: list[str]
) -> tuple[Any | None, Exception | None]:
    last_error = None
    for attempt_model in fallback_list:
        try:
            logger.info("[Gateway] Attempting direct Gemini call using model: %s", attempt_model)
            return _call_direct_gemini(prompt, system_instruction, attempt_model, files), None
        except Exception as e:
            last_error = e
            if _is_cascadable_error(e):
                logger.warning(
                    "[Gateway WARNING] Model '%s' failed or rate-limited: %s. Cascading to next available stable model...",
                    attempt_model,
                    e,
                )
                continue
            raise
    return None, last_error


def _call_gemini_with_fallback(
    prompt: str,
    system_instruction: str | None,
    final_model: str,
    files: list[Any] | None,
    openrouter_api_key: str,
) -> UnifiedResponse:
    gemini_model = final_model
    if gemini_model.startswith(PREFIX_GOOGLE):
        gemini_model = gemini_model.replace(PREFIX_GOOGLE, "")

    fallback_list = []
    for candidate in [gemini_model, MODEL_GEMINI_FLASH, MODEL_GEMINI_FLASH_LITE]:
        if candidate not in fallback_list:
            fallback_list.append(candidate)

    response, last_error = _try_direct_gemini_models(prompt, system_instruction, files, fallback_list)
    if response:
        return response

    # If we reach here, all direct Gemini options failed.
    # Fall back to OpenRouter free router if the key is configured to maintain 100% service uptime
    if openrouter_api_key:
        logger.warning(
            "[Gateway WARNING] All direct Gemini models failed or rate-limited. Triggering Cross-Provider Failover to OpenRouter..."
        )
        try:
            # OpenRouter Free Router dynamically selects the best available free model
            return _call_openrouter(prompt, system_instruction, MODEL_OPENROUTER_FREE)
        except Exception:
            logger.exception("[Gateway CRITICAL] OpenRouter fallback also failed.")
            if last_error:
                raise last_error
            raise RuntimeError("LLM request failed with no specific error.")

    if last_error:
        raise last_error
    raise RuntimeError("LLM request failed with no specific error.")


def generate_llm_content_unified(
    prompt: str,
    system_instruction: str | None = None,
    model_name: str | None = None,
    files: list[Any] | None = None,
) -> UnifiedResponse:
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

    model_name = _resolve_model_name(model_name)
    openrouter_api_key = _get_openrouter_api_key()

    final_model, use_openrouter = _determine_api_routing(model_name, bool(files), openrouter_api_key)

    # Execution based on API Provider
    if use_openrouter:
        if not openrouter_api_key:
            # Try to run via direct Gemini fallback if key is missing
            logger.warning(
                "[Gateway] OpenRouter model selected but OPENROUTER_API_KEY is missing. Falling back to Gemini."
            )
            return generate_llm_content_unified(prompt, system_instruction, MODEL_GEMINI_FLASH, files)

        try:
            return _call_openrouter(prompt, system_instruction, final_model)
        except Exception as or_err:
            logger.warning(
                f"[Gateway] OpenRouter request failed for model {final_model}: {or_err}. "
                f"Falling back to direct Gemini model {MODEL_GEMINI_FLASH} for resilience."
            )
            return generate_llm_content_unified(prompt, system_instruction, MODEL_GEMINI_FLASH, files)
    else:
        return _call_gemini_with_fallback(prompt, system_instruction, final_model, files, openrouter_api_key)


def _capture_stream_usage(usage_sink: dict | None, chunk: Any) -> None:
    """Retain the latest usage_metadata seen on a streaming chunk."""
    if usage_sink is None:
        return
    usage = getattr(chunk, "usage_metadata", None)
    if usage is not None:
        usage_sink["usage"] = usage


class _RegionStreamFailed(Exception):
    """A region stream failed before emitting chunks; failing over is safe."""


class _PartialStreamYielded(Exception):
    """A stream failed after emitting chunks; failover would duplicate content."""


class _StreamTruncatedError(Exception):
    """The provider stream ended mid-answer; the partial text must not be cached as complete."""


def _stream_vertex_region(client: Any, model_name: str, contents: list[Any], config: Any, usage_sink: dict | None):
    """Yield text chunks for a single Vertex region, classifying failures."""
    emitted = False
    try:
        stream_resp = client.models.generate_content_stream(model=model_name, contents=contents, config=config)
        for chunk in stream_resp:
            _capture_stream_usage(usage_sink, chunk)
            if chunk.text:
                emitted = True
                yield chunk.text
    except Exception as e:
        logger.warning("[Gateway Stream] Vertex AI streaming failed: %s.", e)
        if emitted and usage_sink is not None:
            usage_sink["truncated"] = True
        raise (_PartialStreamYielded() if emitted else _RegionStreamFailed()) from e


def _try_stream_vertex_fallback_chain(
    model_name: str,
    contents: list[Any],
    config: types.GenerateContentConfig,
    usage_sink: dict | None = None,
):
    """Attempt streaming content across regional Vertex AI endpoints."""
    for region in _vertex_region_fallback_chain():
        vertex_client = get_vertex_client_for_location(region)
        if not vertex_client:
            continue
        try:
            logger.info(
                "[Gateway Stream] Attempting streaming on Vertex AI in %s using model %s...",
                region,
                model_name,
            )
            yield from _stream_vertex_region(vertex_client, model_name, contents, config, usage_sink)
            return
        except _RegionStreamFailed as stream_err:
            cause = stream_err.__cause__
            if isinstance(cause, Exception) and is_quota_cap_error(cause):
                # All regions share the project quota; failover cannot succeed.
                return
            continue
        except _PartialStreamYielded:
            # Partial content was already sent to the client; trying the next
            # region would restart generation and duplicate it.
            return


def _try_stream_ai_studio(
    model_name: str,
    contents: list[Any],
    config: types.GenerateContentConfig,
    usage_sink: dict | None = None,
):
    """Attempt streaming content on AI Studio fallback."""
    api_key = getattr(settings, "GEMINI_API_KEY", "")
    if api_key and api_key.strip().lower() not in ["", "none", "your-gemini-api-key", "placeholder"]:
        try:
            logger.info("[Gateway Stream] Attempting streaming on AI Studio using model %s...", model_name)
            client = genai.Client(api_key=api_key)
            stream_resp = client.models.generate_content_stream(model=model_name, contents=contents, config=config)
            for chunk in stream_resp:
                _capture_stream_usage(usage_sink, chunk)
                if chunk.text:
                    yield chunk.text
            return
        except Exception as e:
            logger.warning("[Gateway Stream] AI Studio streaming failed: %s.", e)
            if usage_sink is not None:
                usage_sink["truncated"] = True


def _record_stream_usage_spend(model_name: str, usage: Any) -> None:
    """Persist token spend observed on a streaming response (last-chunk usage_metadata)."""
    try:
        from extractor.models import MonthlySpendLog

        in_tok, out_tok = usage_token_counts(usage)
        if in_tok <= 0 and out_tok <= 0:
            return
        cost = calculate_gemini_cost(model_name, in_tok, out_tok)
        if not MonthlySpendLog.add_cost(datetime.now(UTC), cost, in_tok=in_tok, out_tok=out_tok):
            logger.warning("[Gateway Stream] Spend ledger write returned False.")
    except Exception as exc:
        logger.warning("[Gateway Stream] Failed to record stream spend: %s", exc)


def record_unified_response_spend(resp: UnifiedResponse) -> None:
    """Persist spend for a non-streaming UnifiedResponse (provider cost already computed)."""
    try:
        from extractor.models import MonthlySpendLog

        in_tok = int(getattr(resp, "input_tokens", 0) or 0)
        out_tok = int(getattr(resp, "output_tokens", 0) or 0)
        if in_tok <= 0 and out_tok <= 0:
            return
        if not MonthlySpendLog.add_cost(datetime.now(UTC), resp.cost_usd, in_tok=in_tok, out_tok=out_tok):
            logger.warning("[Gateway] Spend ledger write failed; response cost was not recorded.")
    except Exception as exc:
        logger.warning("[Gateway] Failed to record unified response spend: %s", exc)


def _stream_gemini_direct(model_name: str, prompt: str, system_instruction: str | None, usage_sink: dict | None = None):
    gemini_model = model_name
    if gemini_model.startswith(PREFIX_GOOGLE):
        gemini_model = gemini_model.replace(PREFIX_GOOGLE, "")

    config = types.GenerateContentConfig(temperature=0.2)
    if system_instruction:
        config.system_instruction = system_instruction
    contents = [prompt]

    # 1. Try Vertex AI regional streaming
    yielded_any = False
    try:
        for text_chunk in _try_stream_vertex_fallback_chain(gemini_model, contents, config, usage_sink):
            yield text_chunk
            yielded_any = True
        if yielded_any:
            return
    except Exception as err:
        logger.warning("[Gateway Stream] Vertex streaming encountered error: %s", err)
        if yielded_any:
            # Partial content was already sent to the client; restarting with
            # AI Studio would duplicate it. Abort the stream instead.
            return

    # 2. Try AI Studio streaming
    try:
        for text_chunk in _try_stream_ai_studio(gemini_model, contents, config, usage_sink):
            yield text_chunk
            yielded_any = True
        if yielded_any:
            return
    except Exception as err:
        logger.warning("[Gateway Stream] AI Studio streaming encountered error: %s", err)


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

    model_name = _resolve_model_name(model_name)
    openrouter_api_key = _get_openrouter_api_key()
    final_model, use_openrouter = _determine_api_routing(model_name, False, openrouter_api_key)

    if not use_openrouter:
        streamed = False
        usage_sink: dict[str, Any] = {}
        gemini_model = final_model
        if gemini_model.startswith(PREFIX_GOOGLE):
            gemini_model = gemini_model.replace(PREFIX_GOOGLE, "")
        for chunk in _stream_gemini_direct(final_model, prompt, system_instruction, usage_sink):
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
                raise _StreamTruncatedError("LLM stream ended before completion; answer may be truncated.")
            return

    # Fallback: non-streaming unified generation yielded as a single block.
    # Record spend whenever a response exists — an empty-text reply can still
    # carry provider-reported usage that must reach the monthly ledger.
    full_resp = generate_llm_content_unified(prompt, system_instruction, final_model)
    if full_resp:
        record_unified_response_spend(full_resp)
        if full_resp.text:
            yield full_resp.text


def extract_retry_delay(exception: Exception) -> float | None:
    """Parses the exception string to find a suggested retry delay in seconds."""
    err_str = str(exception)

    # Check "Please retry in X.XXs" pattern
    match = re.search(r"retry in (\d+(?:\.\d*)?)s", err_str, re.IGNORECASE)
    if match:
        return min(60.0, max(0.5, float(match.group(1))))

    # Check "retryDelay": "XXs" pattern
    match_json = re.search(r"['\"]retryDelay['\"]\s*:\s*['\"](\d+(?:\.\d*)?)s?['\"]", err_str, re.IGNORECASE)
    if match_json:
        return min(60.0, max(0.5, float(match_json.group(1))))

    return None


# Non-transient quota/billing exhaustion: retrying or cascading models and
# regions cannot help because they share the same project quota. Matched
# separately from is_rate_limit_error so execute_with_backoff fails fast
# instead of burning the task deadline on pointless sleeps.
_QUOTA_CAP_TERMS = (
    "per_day",
    "daily quota",
    "daily limit",
    "billing",
    "budget",
    "spend cap",
    "exceeded your current quota",
)


def is_quota_cap_error(exception: Exception) -> bool:
    """True when the error signals exhausted daily/billing quota, not a transient rate limit."""
    err_msg = str(exception).lower()
    return any(term in err_msg for term in _QUOTA_CAP_TERMS)


def is_rate_limit_error(exception: Exception) -> bool:
    """
    Check if an exception represents a rate limit / RESOURCE_EXHAUSTED / quota exceeded error.
    """
    # Check status code if present (google-genai APIError has status_code or code)
    status_code = getattr(exception, "status_code", None) or getattr(exception, "code", None)
    if status_code == 429:
        return True

    err_msg_lower = str(exception).lower()
    return any(
        term in err_msg_lower
        for term in [
            "429",
            "resource_exhausted",
            "resourceexhausted",
            "rate limit",
            "quota",
            "limit exceeded",
            "spend cap",
            "budget exceeded",
        ]
    )


def _vertex_region_fallback_chain() -> list[str]:
    """Return the configured Vertex fallback chain, read at call time so
    settings/env overrides take effect without re-importing this module."""
    chain = getattr(settings, "VERTEX_REGION_FALLBACK_CHAIN", None)
    return list(chain) if chain else []


def get_vertex_client_for_location(location: str) -> Any | None:
    """
    Initializes a Vertex AI GenAI client for the given GCP *location*.
    Returns None if the project cannot be resolved or initialization fails.
    """
    project = (
        getattr(settings, "GCP_PROJECT", None)
        or os.getenv("GCP_PROJECT")
        or os.getenv("GOOGLE_CLOUD_PROJECT")
        or os.getenv("GCP_PROJECT_ID")
    )
    if not project:
        logger.warning("[Gateway] GCP project identifier not set. Vertex AI skipped.")
        return None

    try:
        # Vertex AI uses ADC / service-account credentials (not API keys).
        # Passing api_key alongside project+location raises ValueError; always omit it.
        return genai.Client(vertexai=True, project=project, location=location)
    except Exception as e:
        logger.exception("[Gateway] Failed to init Vertex AI client for location %s: %s", location, e)
        return None


def get_vertex_client() -> Any | None:
    """
    Initializes and returns a Google GenAI Client with vertexai=True,
    using the *primary* region (GCP_REGION setting or first entry in VERTEX_REGION_FALLBACK_CHAIN).
    Returns None if necessary configurations are missing.
    """
    primary_location = (
        getattr(settings, "GCP_REGION", None)
        or os.getenv("GCP_REGION")
        or ((_vertex_region_fallback_chain() or ["asia-southeast1"])[0])
    )
    client = get_vertex_client_for_location(primary_location)
    if client:
        logger.info("[Gateway] Initialized Vertex AI Client (primary region: %s).", primary_location)
    return client


def execute_embed_content_with_fallback(
    model_name: str,
    contents: Any,
) -> Any:
    """Execute embedding content generation across fallback chains."""
    # 1. Prioritise Vertex AI via ADC across regions fallback chain
    for region in _vertex_region_fallback_chain():
        vertex_client = get_vertex_client_for_location(region)
        if vertex_client:
            try:
                logger.info(f"[Embed Gateway] Fetching embeddings using Vertex AI in {region}...")
                response = execute_with_backoff(vertex_client.models.embed_content, model=model_name, contents=contents)
                _record_embedding_spend(model_name, contents)
                return response
            except Exception as e:
                logger.warning(f"[Embed Gateway] Vertex AI embedding in region {region} failed: {e}.")

    # 2. Fallback to AI Studio key
    api_key = getattr(settings, "GEMINI_API_KEY", "")
    if api_key and api_key.strip().lower() in ["", "none", "your-gemini-api-key", "placeholder"]:
        api_key = None

    if api_key:
        try:
            logger.info("[Embed Gateway] Fetching embeddings using AI Studio fallback...")
            client = genai.Client(api_key=api_key)
            response = execute_with_backoff(client.models.embed_content, model=model_name, contents=contents)
            _record_embedding_spend(model_name, contents)
            return response
        except Exception as e:
            logger.warning(f"[Embed Gateway] AI Studio embedding failed: {e}.")

    raise ValueError("Embeddings generation failed: both Vertex AI and AI Studio pathways are exhausted.")


def execute_with_backoff(func: Any, *args: Any, max_retries: int = 5, initial_delay: int = 5, **kwargs: Any) -> Any:
    """
    Executes a Google Gemini API function with exponential backoff and dynamic delay parsing
    to handle RPM limits, TPM quota breaches, and temporary failures.
    """
    delay = initial_delay
    for attempt in range(1, max_retries + 1):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            if is_quota_cap_error(e):
                # Daily/billing quota exhaustion is not transient; sleeping and
                # retrying only burns the task deadline.
                raise
            is_rate_limit = is_rate_limit_error(e)
            if attempt == max_retries or not is_rate_limit:
                raise
            # Try to extract the exact retry delay from the API error response
            suggested_delay = extract_retry_delay(e)
            if suggested_delay is not None:
                # Add a 1.5 second safety margin
                sleep_time = suggested_delay + 1.5
                logger.warning(
                    "[Gemini API] Quota/Rate limit hit. API suggested retrying in %ss. Sleeping for %ss (Attempt %s/%s)...",
                    suggested_delay,
                    sleep_time,
                    attempt,
                    max_retries,
                )
            else:
                sleep_time = delay
                logger.warning(
                    "[Gemini API] Rate limit hit. Retrying in %ss (Attempt %s/%s)...", sleep_time, attempt, max_retries
                )
                delay *= 2

            time.sleep(sleep_time)


from extractor.llm_pricing import (  # noqa: F401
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
    usage_token_counts,
)
from extractor.llm_response_parsing import (  # noqa: F401
    _advance_json_string_state,
    _extract_balanced_qa_objects,
    _next_balanced_json_object,
    _parse_refinement_output,
    _parse_yaml_block,
    _repair_and_parse_qa_json,
)

# Names re-exported from llm_stages on first access (PEP 562). Keeps
# ``llm_gateway.<name>`` attribute lookups and ``from ... import`` working
# without a circular top-level import.
if TYPE_CHECKING:
    from extractor.llm_stages import (
        _VERTEX_NOT_FOUND_SIGNALS as _VERTEX_NOT_FOUND_SIGNALS,
        EMBEDDING_DIMENSION as EMBEDDING_DIMENSION,
        CascadableModelError as CascadableModelError,
        _attempt_generate_content as _attempt_generate_content,
        _attempt_vertex_model as _attempt_vertex_model,
        _coerce_optional_number as _coerce_optional_number,
        _execute_vertex_fallback as _execute_vertex_fallback,
        _get_mime_type as _get_mime_type,
        _get_vertex_client as _get_vertex_client,
        _init_ocr_client as _init_ocr_client,
        _init_refinement_client as _init_refinement_client,
        _is_file_ref as _is_file_ref,
        _log_vertex_model_failure as _log_vertex_model_failure,
        _normalize_anchor_entry as _normalize_anchor_entry,
        _parse_anchor_extraction_response as _parse_anchor_extraction_response,
        _poll_gemini_file as _poll_gemini_file,
        _prepare_vertex_contents as _prepare_vertex_contents,
        _record_vision_ocr_spend as _record_vision_ocr_spend,
        _run_ocr_vertex as _run_ocr_vertex,
        _run_ocr_with_upload as _run_ocr_with_upload,
        execute_generate_content_with_fallback as execute_generate_content_with_fallback,
        extract_anchors_from_gcs_uri as extract_anchors_from_gcs_uri,
        generate_multimodal_vision_ocr as generate_multimodal_vision_ocr,
        generate_query_embedding as generate_query_embedding,
        run_stage1_multimodal_ocr as run_stage1_multimodal_ocr,
        run_stage2_editorial_refinement as run_stage2_editorial_refinement,
    )


_STAGE_EXPORTS = frozenset(
    {
        "CascadableModelError",
        "EMBEDDING_DIMENSION",
        "_VERTEX_NOT_FOUND_SIGNALS",
        "_attempt_generate_content",
        "_attempt_vertex_model",
        "_coerce_optional_number",
        "_execute_vertex_fallback",
        "_get_mime_type",
        "_get_vertex_client",
        "_init_ocr_client",
        "_init_refinement_client",
        "_is_file_ref",
        "_log_vertex_model_failure",
        "_normalize_anchor_entry",
        "_parse_anchor_extraction_response",
        "_poll_gemini_file",
        "_prepare_vertex_contents",
        "_record_vision_ocr_spend",
        "_run_ocr_vertex",
        "_run_ocr_with_upload",
        "execute_generate_content_with_fallback",
        "extract_anchors_from_gcs_uri",
        "generate_multimodal_vision_ocr",
        "generate_query_embedding",
        "run_stage1_multimodal_ocr",
        "run_stage2_editorial_refinement",
    }
)


def __getattr__(name: str) -> Any:
    if name in _STAGE_EXPORTS:
        from extractor import llm_stages

        return getattr(llm_stages, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
