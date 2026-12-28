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

"""LLM provider transport: OpenRouter, Vertex AI, and AI Studio dispatch.

Owns the wire-level calls, regional fallback chains, cascade classification,
streaming transports, retry/backoff, and the shared ``UnifiedResponse`` /
exception / model-constant primitives that ``llm_gateway`` and
``llm_routing`` build on. ``llm_gateway`` re-exports this surface so
existing ``extractor.llm.llm_gateway.*`` imports keep resolving; patch
targets for names defined here should use ``extractor.llm.llm_transport.*``.

Error contract: raises ``GeminiProcessingError``/``RuntimeError`` on terminal
provider failure; returns ``None`` or ``(response, error)`` tuples only for
cascadable/unavailable provider paths the caller may retry elsewhere.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, TypeVar, cast

from django.conf import settings
from google import genai
from google.genai import types

from extractor import http_utils
from extractor.json_security import loads_json_within_budget
from extractor.llm.llm_pricing import (
    calculate_gemini_cost,
    calculate_openrouter_cost,
    record_embedding_spend,
    usage_token_counts,
)
from extractor.llm.llm_results import StreamUsageSink
from extractor.request_utils import APPLICATION_JSON

logger = logging.getLogger(__name__)

MODEL_GEMINI_FLASH_LITE = "gemini-3.5-flash-lite"
MODEL_GEMINI_FLASH_3_5 = "gemini-3.5-flash"
MODEL_GEMINI_FLASH = "gemini-3.8-flash"
# The pro tier currently maps to the same model as the flash tier: 3.8-flash is
# Google's designated successor for the entire retired 2.5 family including
# 2.5-pro, and no distinct gemini-3.x-pro exists. Alias rather than repeat the
# literal so a future tier divergence is a deliberate one-line decision.
MODEL_GEMINI_PRO = MODEL_GEMINI_FLASH

# Canonical video extensions live in file_ingest; their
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
VAL_ERROR_UNAVAILABLE = "GEMINI_API_KEY is not configured and Vertex AI is unavailable."
# Note: MODEL_GEMINI_FLASH is defined at module top; not redefined here.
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


def extract_finish_reason(response: Any) -> str:
    """Best-effort finish-reason extraction from a google-genai response.

    Returns the enum's name string (``"MAX_TOKENS"``, ``"STOP"``, ...) or ""
    when the shape carries no candidates — absence must never crash the lane
    that merely inspects completeness."""
    try:
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return ""
        reason = getattr(candidates[0], "finish_reason", None)
        return getattr(reason, "name", None) or (str(reason) if reason is not None else "")
    except Exception:
        return ""


# Finish reasons that never carry complete document text: truncation,
# safety/policy termination, and malformed-output termination. Unknown or
# unparseable shapes pass — the validator must never fail closed on a
# vocabulary it does not recognize (older SDK shapes, partial envelopes).
_ABNORMAL_FINISH_REASONS = frozenset(
    {
        "MAX_TOKENS",
        "SAFETY",
        "RECITATION",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "MALFORMED_FUNCTION_CALL",
        "LANGUAGE",
        "OTHER",
    }
)

# OpenRouter/OpenAI-vocabulary abnormal terminations: the token cap, the
# provider moderation filter, and upstream generation errors. "stop" is the
# only normal text termination; "tool_calls" passes because these lanes never
# request tools, and unrecognized future vocabulary passes per the same
# never-fail-closed philosophy as the Gemini enum (STREAM-F1).
_OPENROUTER_ABNORMAL_FINISH_REASONS = frozenset({"length", "content_filter", "error"})


class GeminiProcessingError(Exception):
    """Raised when the Gemini API processing or upload fails."""


class AbnormalFinishError(GeminiProcessingError):
    """A generation terminated for an input-deterministic reason (truncation,
    safety, malformed output). Distinct from recoverable provider errors in
    two ways that both carry spend-correctness consequences:

    - Fallback must not retry it across tiers/regions: the same input and
      generation config deterministically reproduces the same termination,
      so a cascade converts one rejection into several billed failures
      (CodeRabbit round-1 on #577).
    - The provider still billed the partial generation's tokens. The
      exception carries them so the owning accounting path can persist the
      spend before propagating the failure (CodeRabbit round-1 on #577).
    """

    def __init__(
        self,
        message: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        finish_reason: str = "",
        served_flex: bool = False,
        billed_model: str = "",
    ):
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.finish_reason = finish_reason
        self.served_flex = served_flex
        # The model that actually produced (and billed) the rejection. This is
        # NOT necessarily the requested model: a lite request that 404s into the
        # Flash fallback bills Flash, and pricing the requested model would
        # misrecord the spend (CodeRabbit round-2 on #577). Empty only for
        # legacy construction sites; handlers must prefer it when present.
        self.billed_model = billed_model
        # Retry context for a failed rejection-spend flush: (cost, nonce). The
        # nonce is the watermark identity minted at the first flush attempt —
        # the failure boundary replays the SAME pair so a first attempt that
        # committed but misreported is deduped rather than double-charged
        # (CodeRabbit round-3 on #577). None when the first flush confirmed or
        # no flush has been attempted yet.
        self.unflushed_spend: tuple[Decimal, str] | None = None


def extract_usage_tokens(response: Any) -> tuple[int, int]:
    """Best-effort (input, output) token extraction from a response envelope.

    Absence reads as zero — the validator path must never crash on shape
    drift, and zero merely degrades the rejection accounting to the
    pre-carriage behavior rather than corrupting it."""
    try:
        usage = getattr(response, "usage_metadata", None)
        if usage is None:
            return 0, 0
        # Output includes thoughts exactly like usage_token_counts (round-15
        # SPEND-F2) — the rejection-carriage path must account the same
        # billed shape as the success path or rejection spend under-counts.
        candidates = int(getattr(usage, "candidates_token_count", 0) or 0)
        thoughts = int(getattr(usage, "thoughts_token_count", 0) or 0)
        return (
            int(getattr(usage, "prompt_token_count", 0) or 0),
            candidates + thoughts,
        )
    except Exception:
        return 0, 0


def raise_if_truncated(response: Any, lane: str, *, billed_model: str = "") -> None:
    """Reject truncated generations before their partial text is consumed.

    ``response.text`` concatenates whatever partial output the provider
    produced — a MAX_TOKENS-terminated OCR or refinement is silently
    incomplete yet structurally valid, and downstream it poisons permanent
    caches (audit round 9 R9-5 / lens B2). Only enumerated abnormal
    terminations raise: the validator must not fail closed on vocabulary it
    does not recognize, or an SDK enum extension would silently kill every
    extraction lane. The raise carries provider-reported token usage so the
    rejection's spend can still be accounted (the tokens were billed whether
    or not the output is usable)."""
    reason = extract_finish_reason(response)
    if reason in _ABNORMAL_FINISH_REASONS:
        input_tokens, output_tokens = extract_usage_tokens(response)
        served_flex = False
        try:
            served_flex = usage_traffic_type(response) == TRAFFIC_TYPE_FLEX
        except Exception:
            served_flex = False
        raise AbnormalFinishError(
            f"{lane} generation terminated abnormally ({reason}); refusing partial output",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            finish_reason=reason,
            served_flex=served_flex,
            billed_model=billed_model,
        )


def _coerce_token_count(value: Any) -> int:
    """Best-effort non-negative int for untrusted provider token counts.

    Absence and malformed shapes read as zero — usage metadata must never
    crash the lane that carries it (mirrors extract_usage_tokens' explicit
    never-crash contract)."""
    try:
        return max(0, int(value or 0))
    except TypeError, ValueError:
        return 0


def get_openrouter_api_key() -> str:
    """SEC-02 fix: Resolve OPENROUTER_API_KEY strictly from environment variable / GCP Secret Manager.

    Database storage is disabled per Q1 DevSecOps policy to prevent CWE-312 plaintext credential leaks.
    """
    return os.getenv("OPENROUTER_API_KEY", "").strip()


def call_openrouter(prompt: str, *, system_instruction: str | None, model_name: str) -> UnifiedResponse:
    """
    Helper function to dispatch completions requests to OpenRouter over HTTPS.
    """
    url = "https://openrouter.ai/api/v1/chat/completions"
    api_key = get_openrouter_api_key()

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

    # SEC-05 fix: TLS verification is enforced inside the shared http_utils
    # boundary; non-2xx raises httpx.HTTPStatusError into the handler below.
    try:
        response = http_utils.request("POST", url, headers=headers, json_body=payload, timeout=60.0)
        # Depth-budgeted parse: response.json() is json.loads underneath with no
        # container-depth budget, and the hygiene gate's AST scan cannot see the
        # .json() call shape — a pathologically nested provider envelope (or a
        # compromised upstream proxy) would wedge the worker thread in C-level
        # recursion instead of raising a catchable ValueError.
        result = loads_json_within_budget(response.content)
        if not isinstance(result, dict):
            # Valid JSON but not an object — upstream corruption or a proxy
            # rewrite; the old .json() path died on .get anyway, this just
            # fails with a message that names the actual problem.
            raise GeminiProcessingError("OpenRouter response was not a JSON object.")
        choice_list = result.get("choices") or []
        if not choice_list:
            raise GeminiProcessingError("OpenRouter response contained no choices.")
        choice = choice_list[0].get("message", {})
        text_content = choice.get("content") or ""
        if isinstance(text_content, list):
            # OpenRouter-compatible providers may return content as an array
            # of typed parts; flatten text parts so UnifiedResponse.text
            # keeps its str contract.
            text_content = "".join(str(part.get("text") or "") for part in text_content if isinstance(part, dict))
        elif not isinstance(text_content, str):
            text_content = str(text_content)

        usage = result.get("usage", {})
        # Untrusted payload coercion: a non-numeric count must degrade to
        # zero (under-recorded rejection spend) rather than crash every
        # downstream int() — the fallback path's in-gateway accounting runs
        # outside record_llm_spend's protected block, so a raw malformed
        # value would defeat the Gemini fallback itself (CR round-3 #614).
        input_tokens = _coerce_token_count(usage.get("prompt_tokens", 0))
        output_tokens = _coerce_token_count(usage.get("completion_tokens", 0))

        # Truncation/moderation/upstream-error terminations carry silently
        # incomplete text. Consuming lanes cache responses as complete — a
        # length-terminated answer would otherwise poison the RAG caches for
        # their full TTL and the extraction lanes would persist partial
        # document text (STREAM-F1). The raise carries the billed tokens so
        # the owning accounting path records the rejection spend, mirroring
        # the Gemini raise_if_truncated contract.
        finish_reason = choice_list[0].get("finish_reason")
        if isinstance(finish_reason, str) and finish_reason in _OPENROUTER_ABNORMAL_FINISH_REASONS:
            raise AbnormalFinishError(
                f"OpenRouter {model_name} generation terminated abnormally ({finish_reason}); refusing partial output",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                finish_reason=finish_reason,
                billed_model=model_name,
            )

        cost = calculate_openrouter_cost(model_name, input_tokens, output_tokens)

        return UnifiedResponse(text_content, input_tokens, output_tokens, cost, model_name)

    except AbnormalFinishError:
        # Rejections must propagate with their billed-token carriage intact —
        # re-wrapping them as generic routing errors would strip the spend
        # accounting the owning lanes rely on.
        raise
    except Exception as e:
        logger.exception("[Gateway Error] OpenRouter request failed for %s.", model_name)
        raise GeminiProcessingError(f"OpenRouter routing error: {e!s}") from e


def vertex_region_fallback_chain() -> list[str]:
    """Return the configured Vertex fallback chain, read at call time so
    settings/env overrides take effect without re-importing this module."""
    chain = getattr(settings, "VERTEX_REGION_FALLBACK_CHAIN", None)
    return list(chain) if chain else []


def resolve_gcp_project() -> str | None:
    """The GCP project id for Vertex client construction, or None."""
    return (
        getattr(settings, "GCP_PROJECT", None)
        or os.getenv("GCP_PROJECT")
        or os.getenv("GOOGLE_CLOUD_PROJECT")
        or os.getenv("GCP_PROJECT_ID")
    )


def get_vertex_client_for_location(location: str) -> Any | None:
    """
    Initializes a Vertex AI GenAI client for the given GCP *location*.
    Returns None if the project cannot be resolved or initialization fails.
    """
    project = resolve_gcp_project()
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


FLEX_REQUEST_TYPE_HEADER = "x-vertex-ai-llm-shared-request-type"
# Flex inference is served only on the global endpoint, and only when requested
# through this header: the SDK's service_tier config field carries the Gemini
# Developer API spellings that Vertex either rejects (400) or silently ignores
# while billing standard — googleapis/python-genai#2847, verified still unfixed
# in google-genai 2.19.0 by source inspection (no Shared-Request-Type handling
# anywhere in the SDK). Served-tier truth comes back in
# usage_metadata.traffic_type (ON_DEMAND_FLEX vs ON_DEMAND) — never assume the
# request shape alone determined billing.
TRAFFIC_TYPE_FLEX = "ON_DEMAND_FLEX"


def get_vertex_flex_client() -> Any | None:
    """Global-endpoint Vertex client requesting the Flex service tier.

    Flex bills at 50% of standard in exchange for minutes-scale latency and
    sheddable best-effort availability — the correct lane for the async
    extraction pipeline (Cloud Tasks deadline is 1740s, flex targets 1-15min),
    never for interactive RAG/quiz generation. Shedding or any other failure
    must fall back to the standard regional cascade, so callers treat this as
    a first attempt, never the only attempt.
    """
    project = resolve_gcp_project()
    if not project:
        return None
    if "global" not in vertex_region_fallback_chain():
        # Flex serving exists only on the global endpoint. An operator who
        # removed global from the configured chain made a residency decision
        # that flex must not override: content submitted to the flex lane
        # (generation-pinned object URLs, OCR bytes, refinement text) cannot be
        # retracted by falling back afterward.
        return None
    try:
        return genai.Client(
            vertexai=True,
            project=project,
            location="global",
            http_options=types.HttpOptions(headers={FLEX_REQUEST_TYPE_HEADER: "flex"}),
        )
    except Exception as e:
        logger.debug("[Gateway] Failed to init Vertex flex client: %s", e)
        return None


def capped_thinking_config_kwargs(model_name: str, *, cascade_safe: bool = False) -> dict[str, Any]:
    """ThinkingConfig kwargs capping deliberation on structured-output lanes.

    Thinking tokens bill as output, and JSON-shaped generation (extraction,
    quiz items, preference distillation) does not benefit from deep
    deliberation — uncapped thinking is the dominant marginal cost of those
    lanes. Family floors are live-probe-verified: lite accepts MINIMAL, the
    3.8-class family hard-fails it and floors at LOW. Ungated families return
    empty kwargs deliberately: a future generation must be probed before its
    floor is assumed, and omitting the cap is the safe default.

    ``cascade_safe`` is mandatory when the config travels the model-cascading
    fallback machinery (``execute_generate_content_with_fallback``): the same
    config object is reused across cascade candidates, so a lite-tuned MINIMAL
    would hard-fail the 3.8-class fallbacks with 400 INVALID_ARGUMENT and kill
    the lane exactly when the primary model degraded. LOW is accepted family-
    wide (it is lite-valid and the 3.8 floor), trading a little lite-side
    savings for cascade correctness.
    """
    if "gemini-3" not in model_name or not hasattr(types, "ThinkingConfig"):
        return {}
    level = types.ThinkingLevel.LOW if cascade_safe or "lite" not in model_name else types.ThinkingLevel.MINIMAL
    return {"thinking_config": types.ThinkingConfig(thinking_level=level)}


def usage_traffic_type(response: Any) -> str:
    """The served inference tier reported in usage metadata, or empty string.

    Billing follows the SERVED tier, not the requested one: a flex request
    downgraded under load bills standard. Spend accounting must read this or
    flex lanes are overcharged in the ledger exactly when the discount failed.

    The SDK surfaces traffic_type as a CaseInSensitiveEnum whose str() is the
    qualified form ("TrafficType.ON_DEMAND_FLEX") — never equal to the wire
    value — so the comparison must go through .value when present (live-probe
    verified against production Vertex 2026-12-21: gemini-3.5-flash-lite on the
    global endpoint serves ON_DEMAND_FLEX through the header lane).
    """
    return traffic_type_from_usage(getattr(response, "usage_metadata", None))


def traffic_type_from_usage(usage: Any) -> str:
    """Served-tier extraction when only the usage object is at hand — the
    streaming sink retains usage_metadata directly, not its parent response
    envelope (STREAM-F4)."""
    if usage is None:
        return ""
    raw = getattr(usage, "traffic_type", "") or ""
    return str(getattr(raw, "value", raw) or "")


def primary_vertex_region() -> str:
    """Resolve the region ``get_vertex_client`` binds to, shared with cascades
    so they can skip re-attempting the primary entry that already failed."""
    return (
        getattr(settings, "GCP_REGION", None)
        or os.getenv("GCP_REGION")
        or ((vertex_region_fallback_chain() or ["asia-southeast1"])[0])
    )


def get_vertex_client() -> Any | None:
    """
    Initializes and returns a Google GenAI Client with vertexai=True,
    using the *primary* region (GCP_REGION setting or first entry in VERTEX_REGION_FALLBACK_CHAIN).
    Returns None if necessary configurations are missing.
    """
    primary_location = primary_vertex_region()
    client = get_vertex_client_for_location(primary_location)
    if client:
        logger.info("[Gateway] Initialized Vertex AI Client (primary region: %s).", primary_location)
    return client


def _try_vertex_fallback_chain(model_name, contents, config) -> tuple[UnifiedResponse | None, Exception | None]:
    """Attempt generation across the Vertex region chain.

    Returns ``(response, decisive_error)`` — the error is the verdict that ended
    the chain (terminal/quota-cap) or the last region's failure, so the outer
    model cascade can classify the real provider failure rather than an
    unclassifiable exhaustion wrapper (audit round 13: the wrapper made every
    model cascade and the OpenRouter failover unreachable).
    """
    last_error: Exception | None = None
    for region in vertex_region_fallback_chain():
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
            except Exception as e:
                if is_quota_cap_error(e):
                    # All fallback-chain regions share the same project quota;
                    # further regions cannot succeed. Return the error so the
                    # caller can still try the independent AI Studio quota pool.
                    return None, e
                if not is_cascadable_error(e):
                    # Auth/validation failures (400/401/403/413/422) fail
                    # identically in every region; skip the rest of the chain
                    # but still allow the independent AI Studio quota pool.
                    return None, e
                last_error = e
                logger.warning("[Gateway] Vertex AI generation in region %s failed: %s.", region, e)
            else:
                # Truncation/abnormal termination is input-deterministic —
                # cascading it region-to-region would burn quota for the same
                # partial output, so it must raise OUTSIDE the cascade's
                # failure handling rather than feed it (audit round 9 R9-5).
                input_tokens, output_tokens = usage_token_counts(getattr(response, "usage_metadata", None))
                cost = calculate_gemini_cost(model_name, input_tokens, output_tokens)
                raise_if_truncated(response, f"Vertex {model_name}", billed_model=model_name)
                return UnifiedResponse(response.text, input_tokens, output_tokens, cost, model_name), None
    return None, last_error


def _try_ai_studio_fallback(model_name, contents, config) -> tuple[UnifiedResponse | None, Exception | None]:
    """Attempt generation on the AI Studio key pool.

    Returns ``(response, error)``; ``(None, None)`` means the key pool is not
    configured at all, which is indeterminate rather than a provider failure.
    """
    api_key = getattr(settings, "GEMINI_API_KEY", "")
    if api_key and api_key.strip().lower() in ["", "none", "your-gemini-api-key", "placeholder"]:
        api_key = None

    if api_key:
        client = genai.Client(api_key=api_key)
        try:
            logger.info("[Gateway] Attempting generation on AI Studio fallback using model %s...", model_name)
            response = execute_with_backoff(
                client.models.generate_content, model=model_name, contents=contents, config=config
            )
        except Exception as e:
            logger.warning("[Gateway] AI Studio generation failed: %s.", e)
            return None, e
        input_tokens, output_tokens = usage_token_counts(getattr(response, "usage_metadata", None))
        cost = calculate_gemini_cost(model_name, input_tokens, output_tokens)
        raise_if_truncated(response, f"AI Studio {model_name}", billed_model=model_name)
        return UnifiedResponse(response.text or "", input_tokens, output_tokens, cost, model_name), None
    return None, None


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
    res, vertex_error = _try_vertex_fallback_chain(model_name, contents, config)
    if res:
        return res

    # 2. Fallback to AI Studio key
    res, studio_error = _try_ai_studio_fallback(model_name, contents, config)
    if res:
        return res

    # Both pathways failed. The outer model cascade can only classify REAL
    # provider errors — re-raising a plain wrapper here collapses every failure
    # shape into a non-cascadable verdict, which kills the multi-model cascade
    # and strands the OpenRouter failover as dead code (audit round 13).
    # Availability-first: when any pathway failed cascadably, surface a
    # cascadable error so the next model is attempted; a terminal verdict in
    # one pathway does not prove the next model cannot serve the request.
    for err in (studio_error, vertex_error):
        if err is not None and is_cascadable_error(err):
            raise err
    for err in (studio_error, vertex_error):
        if err is not None:
            raise err
    raise RuntimeError("Generation failed: both Vertex AI and AI Studio pathways are exhausted.")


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
    _NOT_FOUND,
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


def is_cascadable_error(err: Exception) -> bool:
    """Return whether ``err`` should cascade to the next provider in the fallback chain.

    Status-code verdicts win; absent a usable code, message-term matching
    decides. Terminal client errors (4xx in ``_NON_CASCADE_STATUS_CODES``)
    return ``False``.
    """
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


def is_terminal_client_error(err: Exception) -> bool:
    """Decisive terminal verdict: the error carries a status code in the
    non-cascade set. Distinct from ``not is_cascadable_error`` — an error
    without any status (transport-layer resets, SDK-internal shapes) is
    *unclassified*, not terminal, and availability-first cascading must still
    apply."""
    status = getattr(err, "status_code", None) or getattr(err, "code", None)
    if status is None:
        return False
    try:
        return int(status) in _NON_CASCADE_STATUS_CODES
    except TypeError, ValueError:
        return False


def _try_direct_gemini_models(
    prompt: str, system_instruction: str | None, files: list[Any] | None, fallback_list: list[str]
) -> tuple[Any | None, Exception | None]:
    last_error = None
    for attempt_model in fallback_list:
        try:
            logger.info("[Gateway] Attempting direct Gemini call using model: %s", attempt_model)
            return _call_direct_gemini(prompt, system_instruction, attempt_model, files), None
        except AbnormalFinishError:
            # Input-deterministic terminations reproduce identically on every
            # model in this list — cascading them was the exact multi-billed-
            # rejection pattern the type exists to forbid (round-15 SPEND-F1).
            # Explicit rather than relying on message-term luck.
            raise
        except Exception as e:
            last_error = e
            if is_cascadable_error(e):
                logger.warning(
                    "[Gateway WARNING] Model '%s' failed or rate-limited: %s. Cascading to next available stable model...",
                    attempt_model,
                    e,
                )
                continue
            raise
    return None, last_error


def call_gemini_with_fallback(
    prompt: str,
    *,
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
        return cast(UnifiedResponse, response)

    # If we reach here, all direct Gemini options failed.
    # Fall back to OpenRouter free router if the key is configured to maintain 100% service uptime
    if openrouter_api_key:
        logger.warning(
            "[Gateway WARNING] All direct Gemini models failed or rate-limited. Triggering Cross-Provider Failover to OpenRouter..."
        )
        try:
            # OpenRouter Free Router dynamically selects the best available free model
            return call_openrouter(prompt, system_instruction=system_instruction, model_name=MODEL_OPENROUTER_FREE)
        except AbnormalFinishError:
            # A rejection here is the same input-deterministic class: raising
            # it preserves the billed-token carriage for the caller's
            # rejection accounting rather than evaporating it behind the
            # original Gemini error (round-15 SPEND-F1).
            raise
        except Exception:
            logger.exception("[Gateway CRITICAL] OpenRouter fallback also failed.")

    if last_error:
        raise last_error
    raise RuntimeError("LLM request failed with no specific error.")


def _capture_stream_usage(usage_sink: StreamUsageSink | None, chunk: Any) -> None:
    """Retain the latest usage_metadata seen on a streaming chunk.

    Also inspects the chunk's finish reason: a stream that ends cleanly with
    MAX_TOKENS/SAFETY carries no exception, so without this check the partial
    answer would be indistinguishable from a complete one — and the RAG layer
    would cache it as final, the exact cache-poisoning class the non-streaming
    lanes reject via ``raise_if_truncated`` (audit round 13).
    """
    if usage_sink is None:
        return
    usage = getattr(chunk, "usage_metadata", None)
    if usage is not None:
        usage_sink["usage"] = usage
    if extract_finish_reason(chunk) in _ABNORMAL_FINISH_REASONS:
        usage_sink["truncated"] = True


def _fold_failed_leg_usage(usage_sink: StreamUsageSink | None) -> None:
    """Move an abandoned leg's observed usage into the cross-leg carry.

    Failover only continues after a zero-emission failure, so the usage being
    folded is pure input-side spend — but input tokens are real provider cost,
    and the next leg's captures overwrite ``usage`` wholesale. Folding at each
    failover boundary means every billed leg reaches the ledger exactly once:
    the pop guarantees no double-count when several boundaries fold in turn.
    """
    if usage_sink is None:
        return
    # The leg's truncation verdict dies with the leg (STREAM-F2): a zero-emission
    # leg blocked by SAFETY/MAX_TOKENS still marked the sink, and without the
    # reset a replacement leg's COMPLETE answer is discarded as truncated at the
    # final accounting. The verdict is only meaningful for output that actually
    # streamed, and failover by construction means nothing streamed.
    usage_sink.pop("truncated", None)
    usage = usage_sink.pop("usage", None)
    if usage is None:
        return
    input_tokens, output_tokens = usage_token_counts(usage)
    if input_tokens or output_tokens:
        usage_sink[CARRY_INPUT_TOKENS_KEY] = usage_sink.get(CARRY_INPUT_TOKENS_KEY, 0) + input_tokens
        usage_sink[CARRY_OUTPUT_TOKENS_KEY] = usage_sink.get(CARRY_OUTPUT_TOKENS_KEY, 0) + output_tokens


# Final so mypy treats them as literal types — they index the StreamUsageSink
# TypedDict, whose keys must be string literals, while the literal-dedup gate
# requires the shared constant over repeated literals.
CARRY_INPUT_TOKENS_KEY: Final = "carry_input_tokens"
CARRY_OUTPUT_TOKENS_KEY: Final = "carry_output_tokens"


class _RegionStreamFailed(Exception):
    """A region stream failed before emitting chunks; failing over is safe."""


class _PartialStreamYielded(Exception):
    """A stream failed after emitting chunks; failover would duplicate content."""


class StreamTruncatedError(Exception):
    """The provider stream ended mid-answer; the partial text must not be cached as complete."""


def _stream_vertex_region(
    client: Any, model_name: str, contents: list[Any], config: Any, usage_sink: StreamUsageSink | None
) -> Iterator[str]:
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
        raise _PartialStreamYielded() if emitted else _RegionStreamFailed() from e


def _try_stream_vertex_fallback_chain(
    model_name: str,
    contents: list[Any],
    config: types.GenerateContentConfig,
    usage_sink: StreamUsageSink | None = None,
) -> Iterator[str]:
    """Attempt streaming content across regional Vertex AI endpoints."""
    for region in vertex_region_fallback_chain():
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
            # The abandoned region may have consumed input tokens before
            # failing (usage-bearing non-text chunks); fold them into the
            # carry before the next region's captures overwrite the sink.
            _fold_failed_leg_usage(usage_sink)
            cause = stream_err.__cause__
            if isinstance(cause, Exception) and is_quota_cap_error(cause):
                # All regions share the project quota; failover cannot succeed.
                return
            if isinstance(cause, Exception) and is_terminal_client_error(cause):
                # Decisive terminal verdicts (400/401/403/413/422) are
                # request-deterministic — every region rejects identically, so
                # iterating the chain only burns the task deadline, mirroring
                # the generation cascade's early exit. Unknown-shape transport
                # errors carry no status and must still cascade: connection
                # resets are exactly what regional failover exists for (audit
                # round 13).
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
    usage_sink: StreamUsageSink | None = None,
) -> Iterator[str]:
    """Attempt streaming content on AI Studio fallback."""
    api_key = getattr(settings, "GEMINI_API_KEY", "")
    if api_key and api_key.strip().lower() not in ["", "none", "your-gemini-api-key", "placeholder"]:
        emitted = False
        try:
            logger.info("[Gateway Stream] Attempting streaming on AI Studio using model %s...", model_name)
            client = genai.Client(api_key=api_key)
            stream_resp = client.models.generate_content_stream(model=model_name, contents=contents, config=config)
            for chunk in stream_resp:
                _capture_stream_usage(usage_sink, chunk)
                if chunk.text:
                    emitted = True
                    yield chunk.text
            return
        except Exception as e:
            logger.warning("[Gateway Stream] AI Studio streaming failed: %s.", e)
            # Only emitted output can be truncated: a zero-emission failure is
            # pure input spend, and marking it would poison the verdict of any
            # replacement leg that completes cleanly (STREAM-F2).
            if emitted and usage_sink is not None:
                usage_sink["truncated"] = True


def _stream_leg_with_truncation_guard(
    leg_label: str, leg_fn: Callable[[], Iterator[str]], usage_sink: StreamUsageSink | None
) -> Generator[str, None, bool]:
    """Yield one provider leg's chunks, guarding the post-emission failure shape.

    Returns whether anything was emitted (captured by the caller's yield-from):
    the caller uses it to decide whether the next leg may run. Any exception
    escaping the leg's own classification after partial emission marks the
    usage sink truncated — a partial answer must never reach the stream cache
    stamped as complete. The classified in-region paths already mark it; this
    is the unclassified-machinery backstop.
    """
    emitted_any = False
    try:
        for text_chunk in leg_fn():
            yield text_chunk
            emitted_any = True
    except Exception as err:
        logger.warning("[Gateway Stream] %s streaming encountered error: %s", leg_label, err)
        if emitted_any and usage_sink is not None:
            usage_sink["truncated"] = True
    return emitted_any


def stream_gemini_direct(
    model_name: str,
    prompt: str,
    system_instruction: str | None,
    usage_sink: StreamUsageSink | None = None,
) -> Iterator[str]:
    gemini_model = model_name
    if gemini_model.startswith(PREFIX_GOOGLE):
        gemini_model = gemini_model.replace(PREFIX_GOOGLE, "")

    config = types.GenerateContentConfig(temperature=0.2)
    if system_instruction:
        config.system_instruction = system_instruction
    contents = [prompt]

    # Each leg aborts on post-emission failure: restarting with the next
    # provider would duplicate the partial content the client already received.
    for leg_label, leg_fn in (
        ("Vertex", lambda: _try_stream_vertex_fallback_chain(gemini_model, contents, config, usage_sink)),
        ("AI Studio", lambda: _try_stream_ai_studio(gemini_model, contents, config, usage_sink)),
    ):
        emitted = yield from _stream_leg_with_truncation_guard(leg_label, leg_fn, usage_sink)
        if emitted:
            return
        # The chain leg ended with zero emissions: any usage still in the sink
        # belongs to its final failed attempt and must survive into the next
        # provider leg rather than being overwritten silently.
        _fold_failed_leg_usage(usage_sink)


def extract_retry_delay(exception: Exception) -> float | None:
    """Parses the exception string to find a suggested retry delay in seconds."""
    err_str = str(exception)

    for pattern in (
        r"retry in (\d+(?:\.\d*)?)s",
        r"['\"]retryDelay['\"]\s*:\s*['\"](\d+(?:\.\d*)?)s?['\"]",
    ):
        match = re.search(pattern, err_str, re.IGNORECASE)
        if match:
            return min(60.0, max(0.5, float(match.group(1))))

    return None


# Non-transient quota/billing exhaustion: retrying or cascading models and
# regions cannot help because they share the same project quota. Matched
# separately from is_rate_limit_error so execute_with_backoff fails fast
# instead of burning the task deadline on pointless sleeps.
#
# Google's canonical 429 boilerplate — "You exceeded your current quota, please
# check your plan and billing details" — is dimension-independent: live API
# specimens show it verbatim for transient per-minute exhaustion, terminal
# per-day exhaustion, and rolling spend-window limits alike, so the boilerplate
# itself cannot classify anything (and "billing"/"exceeded your current quota"
# substrings would misclassify every real 429 as terminal, disabling the entire
# backoff path). Only the structured QuotaFailure dimension markers
# (quotaMetric / quotaId, serialized into the exception text) or explicit
# billing-account state language are reliable terminal evidence; note that
# retryDelay is present in per-day specimens too, so it is NOT a transience
# signal. Anything unrecognized stays transient: bounded retries cost a few
# sleeps, while a false terminal classification silently skips them.
_QUOTA_CAP_TERMS = (
    "per_day",
    "perday",
    "daily quota",
    "daily limit",
    "billing account",
    "billing disabled",
    "budget limit",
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


def _embed_width_config() -> types.EmbedContentConfig:
    """Pin embedding output width to the schema invariant on every call.

    gemini-embedding-001 natively emits 3072 dimensions; the SurrealDB HNSW
    indexes are fixed-width ``DIMENSION 768`` (schema.surql), so an unpinned
    call produces vectors the width-validation sentinel correctly rejects —
    embedding nothing. The pin is backwards-compatible: text-embedding-004
    natively emits 768 and accepts the parameter harmlessly (probe-verified
    2026-12-20), so the config is safe for whichever model the selector holds
    during the transition window.
    """
    from extractor.provenance_state import EMBEDDING_DIMENSION

    return types.EmbedContentConfig(output_dimensionality=EMBEDDING_DIMENSION)


def _embed_via_vertex_regions(model_name: str, contents: Any) -> Any:
    """Try Vertex embedding across the region chain.

    Region failover is only meaningful for transient/regional failures: quota
    caps are project-wide (every region shares the budget) and terminal client
    errors (4xx) cannot heal across regions. Both classes stop region iteration
    immediately — mirroring the stream cascade's quota-cap semantics.
    Returns None when every region fails cascadably.
    """
    for region in vertex_region_fallback_chain():
        vertex_client = get_vertex_client_for_location(region)
        if vertex_client:
            try:
                logger.info("[Embed Gateway] Fetching embeddings using Vertex AI in %s...", region)
                response = execute_with_backoff(
                    vertex_client.models.embed_content,
                    model=model_name,
                    contents=contents,
                    config=_embed_width_config(),
                )
                record_embedding_spend(model_name, contents)
                return response
            except Exception as e:
                logger.warning("[Embed Gateway] Vertex AI embedding in region %s failed: %s.", region, e)
                if is_quota_cap_error(e) or not is_cascadable_error(e):
                    return None
    return None


def execute_embed_content_with_fallback(
    model_name: str,
    contents: Any,
) -> Any:
    """Execute embedding content generation across fallback chains.

    Region failover is only meaningful for transient/regional failures: quota
    caps are project-wide (every region shares the budget) and terminal client
    errors (4xx) cannot heal across regions. Both classes stop region iteration
    immediately — mirroring the stream cascade's quota-cap semantics — while
    still falling through to AI Studio, whose key quota is independent.
    """
    # 1. Prioritise Vertex AI via ADC across regions fallback chain
    response = _embed_via_vertex_regions(model_name, contents)
    if response is not None:
        return response

    # 2. Fallback to AI Studio key
    api_key = getattr(settings, "GEMINI_API_KEY", "")
    if api_key and api_key.strip().lower() in ["", "none", "your-gemini-api-key", "placeholder"]:
        api_key = None

    if api_key:
        try:
            logger.info("[Embed Gateway] Fetching embeddings using AI Studio fallback...")
            client = genai.Client(api_key=api_key)
            response = execute_with_backoff(
                client.models.embed_content, model=model_name, contents=contents, config=_embed_width_config()
            )
            record_embedding_spend(model_name, contents)
            return response
        except Exception as e:
            logger.warning("[Embed Gateway] AI Studio embedding failed: %s.", e)

    raise RuntimeError("Embeddings generation failed: both Vertex AI and AI Studio pathways are exhausted.")


_T = TypeVar("_T")


def execute_with_backoff(  # noqa: UP047  # semgrep cannot parse PEP 695 generics alongside PEP 758 dotted excepts  # NOSONAR python:S6796 -- PEP 695 generics would break the semgrep gate's parser alongside PEP 758 excepts; TypeVar is deliberate
    func: Callable[..., _T], *args: Any, max_retries: int = 5, initial_delay: int = 5, **kwargs: Any
) -> _T:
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
            # Prefer the provider-suggested delay over the fixed backoff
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
    # Unreachable: the final attempt either returns func()'s result or raises.
    raise RuntimeError("execute_with_backoff exhausted its retry loop")
