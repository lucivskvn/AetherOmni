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

"""
KORDA LLM Pricing & Cost Accounting

Realtime pricing fetch/resolve and token-cost calculation split out of
``llm_gateway.py`` which re-exports this module's public pricing API.
Pricing helpers call each other directly; provider transport modules
(httpx/os/time) are shared imports.

Error contract: raises ``ValueError`` on malformed persisted pricing data;
returns ``Decimal`` costs and ``None`` only for absent optional pricing
lookups that fall back to static tiers.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
from django.conf import settings

if TYPE_CHECKING:
    from django.core.cache.backends.base import BaseCache

from extractor import http_utils, surreal_db
from extractor.json_security import loads_json_within_budget

logger = logging.getLogger(__name__)

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_REFERER = "https://korda.app"


def get_cached_realtime_pricing(cache: BaseCache) -> dict[str, dict[str, Decimal]] | None:
    """Return realtime pricing from SurrealDB or the Django cache.

    Side effect: a cached payload that fails Decimal coercion is deleted
    from both backends so the next fetch can repopulate clean data.
    """
    cached_pricing = None
    try:
        cached_pricing = surreal_db.kv_cache_get("realtime_model_pricing")
    except (RuntimeError, ValueError, KeyError, AttributeError) as exc:
        logger.debug("[Pricing API] Failed to read cached pricing: %s", exc)

    if not cached_pricing:
        cached_pricing = cache.get("realtime_model_pricing")

    if cached_pricing:
        try:
            return {
                k: {
                    "prompt": Decimal(str(v["prompt"])),
                    "completion": Decimal(str(v["completion"])),
                }
                for k, v in cached_pricing.items()
            }
        except (ArithmeticError, KeyError, ValueError, TypeError, AttributeError) as e:
            logger.exception("[Pricing API] Error parsing cached pricing values: %s. Clearing cache.", e)
            # The malformed payload is falsy-safe but stays cached for 24h and
            # re-logs on every call; drop both legs so the next fetch can heal.
            try:
                cache.delete("realtime_model_pricing")
            except Exception:
                logger.debug("[Pricing API] Failed to delete malformed Django cache entry.", exc_info=True)
            try:
                surreal_db.kv_cache_delete("realtime_model_pricing")
            except Exception:
                logger.debug("[Pricing API] Failed to delete malformed SurrealDB cache entry.", exc_info=True)

    return None


def _parse_openrouter_pricing_response(data: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Extract model prompt and completion rates from an OpenRouter API payload."""
    pricing_map = {}
    for m in data.get("data", []):
        m_id = m.get("id", "").lower().strip()
        pricing = m.get("pricing", {})
        prompt_val = pricing.get("prompt", "0")
        completion_val = pricing.get("completion", "0")
        if not m_id:
            continue
        try:
            # Validate before caching: a null/non-numeric rate (e.g. JSON null
            # -> "None") would raise decimal.InvalidOperation — which is an
            # ArithmeticError, not a ValueError — at Decimal() conversion time,
            # and the bad map would already be cached for 24h (AUD-425).
            prompt_dec = Decimal(str(prompt_val))
            completion_dec = Decimal(str(completion_val))
            if not (prompt_dec.is_finite() and completion_dec.is_finite()):
                raise ValueError("non-finite rate")
        except ArithmeticError, ValueError:
            logger.warning("[Pricing API] Skipping model %s with invalid pricing payload.", m_id)
            continue
        pricing_map[m_id] = {
            "prompt": str(prompt_dec),
            "completion": str(completion_dec),
        }
    return pricing_map


# Negative-cache window for failed pricing fetches. Without it every cost
# calculation (including each embedding batch) would block on a fresh 5s
# OpenRouter request whenever the endpoint is unreachable.
_PRICING_FETCH_RETRY_AFTER = 300.0
_pricing_fetch_failed_at = 0.0
_pricing_fetch_lock = threading.Lock()


def fetch_realtime_model_pricing() -> dict[str, dict[str, Decimal]] | None:
    """
    Fetches real-time model pricing from OpenRouter API and caches it for 24 hours.
    Returns a dictionary mapping lowercased model IDs/names to prompt/completion Decimal rates per token.
    """

    global _pricing_fetch_failed_at
    from django.core.cache import cache

    cached = get_cached_realtime_pricing(cache)
    if cached:
        return cached

    with _pricing_fetch_lock:
        fetch_cooling_down = time.time() - _pricing_fetch_failed_at < _PRICING_FETCH_RETRY_AFTER
    if fetch_cooling_down:
        return None

    # SEC-05 fix: TLS verification is enforced inside the shared http_utils
    # boundary; non-2xx raises httpx.HTTPStatusError into the handler below.
    try:
        headers = {
            "User-Agent": "KORDA-Platform/1.5",
            "HTTP-Referer": OPENROUTER_REFERER,
        }
        response = http_utils.request("GET", OPENROUTER_MODELS_URL, headers=headers, timeout=5.0)
        # Depth-budgeted parse on raw bytes — see llm_transport for why
        # response.json() evades both the recursion budget and the hygiene
        # gate's AST scan, and http_utils.request_json for why bytes preserve
        # the stdlib decoder's BOM/UTF-16 detection that .text loses. An empty
        # body must surface as the fetch failure it is, not an empty object.
        if not response.content:
            raise ValueError("OpenRouter models response body was empty")
        payload = loads_json_within_budget(response.content)
        if not isinstance(payload, dict):
            raise ValueError("OpenRouter models response was not a JSON object")
        pricing_map = _parse_openrouter_pricing_response(payload)
        if pricing_map:
            try:
                surreal_db.kv_cache_set("realtime_model_pricing", pricing_map, ttl_seconds=86400)
            except (RuntimeError, ValueError, KeyError, AttributeError) as exc:
                logger.debug("[Pricing API] Failed to write cache: %s", exc)

            cache.set("realtime_model_pricing", pricing_map, 86400)
            return {
                k: {
                    "prompt": Decimal(v["prompt"]),
                    "completion": Decimal(v["completion"]),
                }
                for k, v in pricing_map.items()
            }
        # An empty-but-200 payload is as unusable as an error: {} is falsy
        # so it would never hit the cache reads below, and without arming
        # the negative cache every cost calculation would block on a fresh
        # 5s request while the endpoint stays degraded. Non-2xx responses
        # (429/5xx) take the same path via httpx.HTTPStatusError below.
        logger.warning("[Pricing API] OpenRouter pricing endpoint returned no usable model rates.")
        with _pricing_fetch_lock:
            _pricing_fetch_failed_at = time.time()
    except (httpx.HTTPError, httpx.InvalidURL, ArithmeticError, ValueError, TypeError, KeyError, OSError) as exc:
        logger.exception("[Pricing API] Failed to fetch real-time model pricing: %s. Falling back.", exc)
        with _pricing_fetch_lock:
            _pricing_fetch_failed_at = time.time()

    return None


def resolve_realtime_pricing(model_name: str) -> tuple[Decimal, Decimal] | None:
    """
    Looks up prompt and completion rates per token for the given model_name
    using the cached real-time pricing data.
    """

    try:
        pricing_map = fetch_realtime_model_pricing()
        if not pricing_map:
            return None

        model_name = model_name.lower().strip()

        # 1. Direct match
        if model_name in pricing_map:
            p = pricing_map[model_name]
            return p["prompt"], p["completion"]

        # 2. Match without provider prefix (e.g. "google/gemini-3.5-flash" -> "gemini-3.5-flash")
        for m_id, pricing in pricing_map.items():
            if m_id.split("/")[-1] == model_name:
                return pricing["prompt"], pricing["completion"]

        # 3. Soft match on the model tail (e.g. "gemini-3.5-flash" matching
        # "google/gemini-3.1-flash-lite").
        soft = _soft_match_pricing(model_name, pricing_map)
        if soft is not None:
            return soft
    except (KeyError, ValueError, TypeError, AttributeError) as e:
        logger.debug("[Pricing API] Error resolving pricing for %s: %s", model_name, e)

    return None


def _soft_match_pricing(model_name: str, pricing_map: dict[str, dict[str, Decimal]]) -> tuple[Decimal, Decimal] | None:
    """Resolve pricing by fuzzy model-name match.

    Prefers the candidate whose model tail is closest in length to the
    request so "flash" is not priced as "flash-lite", and never binds a
    non-free model to a zero-priced ":free" variant which would
    under-report spend. Matching compares the request with both the full
    map key and its provider-stripped tail using bidirectional substring
    containment (e.g. request "gemini-2.5-flash" matching
    map entry "google/gemini-2.5-flash-001").
    """
    request_is_free = "free" in model_name
    best_match: tuple[int, dict[str, Decimal]] | None = None
    for m_id, pricing in pricing_map.items():
        tail = m_id.split("/")[-1]
        if not (model_name in tail or tail in model_name or model_name in m_id or m_id in model_name):
            continue
        if not request_is_free and m_id.endswith(":free"):
            continue
        score = abs(len(tail) - len(model_name))
        if best_match is None or score < best_match[0]:
            best_match = (score, pricing)
    if best_match is not None:
        return best_match[1]["prompt"], best_match[1]["completion"]
    return None


def usage_token_counts(usage: Any) -> tuple[int, int]:
    """Return (input, output) token counts from a provider usage_metadata object.

    Output includes thoughts (round-15 SPEND-F2): the SDK's own total is
    prompt + candidates + tool_use + thoughts, and thinking bills at the
    output rate — a candidates-only read under-counted the most expensive
    token class exactly where the extraction lane deliberately uncaps
    thinking. Absence reads as zero, so non-thinking models are unchanged.
    """
    candidates = int(getattr(usage, "candidates_token_count", 0) or 0)
    thoughts = int(getattr(usage, "thoughts_token_count", 0) or 0)
    return (
        int(getattr(usage, "prompt_token_count", 0) or 0),
        candidates + thoughts,
    )


# Embedding models are billed per input token but EmbedContentResponse carries
# no usage_metadata, so spend is estimated from input size. Default rate covers
# gemini-embedding-001 ($0.15/1M); text-embedding-004 is cheaper, so this errs
# toward over-counting which is the safe direction for a budget cap.
def _embedding_input_cost_per_1m() -> Decimal:
    """Embedding rate from the settings layer, read at call time so tests and
    settings changes are not frozen by an import-time snapshot. The tolerant
    parse lives once in core/settings.py — re-reading os.environ here would
    double-warn on invalid input and silently dead-end override_settings
    (round-12 E3). Decimal(str()) round-trips the float cleanly for the
    decimal-simple rates this config carries."""
    return Decimal(str(settings.GEMINI_EMBEDDING_COST_PER_1M))


def _estimate_embedding_tokens(contents: Any) -> int:
    """Rough token estimate (~4 chars/token) for embed_content inputs."""
    texts = contents if isinstance(contents, list) else [contents]
    total_chars = sum(len(str(t)) for t in texts if t)
    return (total_chars + 3) // 4 if total_chars else 0


def calculate_embedding_cost(model_name: str, input_tokens: int) -> Decimal:
    """Cost for embedding calls: realtime pricing first, static per-1M fallback."""

    input_tokens = max(0, int(input_tokens))
    rt_pricing = resolve_realtime_pricing(model_name)
    if rt_pricing:
        prompt_rate, _completion_rate = rt_pricing
        return Decimal(input_tokens) * prompt_rate
    return Decimal(input_tokens) / Decimal(1000000) * _embedding_input_cost_per_1m()


def record_llm_spend(
    model_name: str,
    input_tokens: int,
    output_tokens: int,
    *,
    cost: Decimal | float | None = None,
    log_tag: str = "[LLM Spend]",
    served_flex: bool = False,
) -> None:
    """Record token spend into the monthly ledger; never breaks the caller.

    ``cost`` may be supplied when the provider already computed it (e.g.
    UnifiedResponse.cost_usd); otherwise it is derived via
    calculate_gemini_cost. All ledger writes share this single warning
    contract and UTC clock.
    """
    try:
        input_tokens = max(0, int(input_tokens or 0))
        output_tokens = max(0, int(output_tokens or 0))
    except TypeError, ValueError:
        # Contract is absolute: never breaks the caller. Malformed counts
        # degrade to an unrecorded warning rather than a raised ledger path.
        logger.warning("%s Malformed token counts (%r/%r); spend unrecorded.", log_tag, input_tokens, output_tokens)
        return
    if input_tokens <= 0 and output_tokens <= 0:
        return
    try:
        from extractor.models import MonthlySpendLog

        if cost is None:
            cost = calculate_billed_cost(model_name, input_tokens, output_tokens, served_flex=served_flex)
        if not MonthlySpendLog.add_cost(
            datetime.now(UTC), Decimal(str(cost)), input_tokens=input_tokens, output_tokens=output_tokens
        ):
            logger.warning("%s Spend ledger write returned False.", log_tag)
    except Exception as exc:
        logger.warning("%s Failed to record spend: %s", log_tag, exc)


def record_embedding_spend(model_name: str, contents: Any) -> None:
    """Ledger estimated embedding spend; never breaks the caller."""

    try:
        est_tokens = _estimate_embedding_tokens(contents)
        if est_tokens <= 0:
            return
        record_llm_spend(
            model_name,
            est_tokens,
            0,
            cost=calculate_embedding_cost(model_name, est_tokens),
            log_tag="[Embed Gateway]",
        )
    except Exception as exc:
        logger.warning("[Embed Gateway] Failed to record embedding spend: %s", exc)


def _priced_cost(input_tokens: int, output_tokens: int, rt_pricing: tuple[Decimal, Decimal]) -> Decimal:
    """Token cost at resolved realtime per-token rates."""
    prompt_rate, completion_rate = rt_pricing
    return (Decimal(input_tokens) * prompt_rate) + (Decimal(output_tokens) * completion_rate)


def calculate_gemini_cost(
    model_name: str, input_tokens: int, output_tokens: int, *, served_flex: bool = False
) -> Decimal:
    """Return the USD cost for a Gemini call as ``Decimal``.

    Embedding models route to ``calculate_embedding_cost`` (no output tokens);
    chat models resolve realtime pricing first, then tiered static fallback.
    Token counts are clamped to non-negative ints.

    ``served_flex`` must reflect the SERVED tier from usage metadata, never the
    requested one: flex inference bills at exactly 50% of standard rates
    (Google optimization docs, verified 2026-12), and a downgraded request
    bills standard — callers read ``usage_metadata.traffic_type`` for truth.
    """

    model_name = model_name.lower().strip()
    input_tokens = max(0, int(input_tokens))
    output_tokens = max(0, int(output_tokens))

    # Embedding models carry no output tokens; resolve their cost first so
    # the realtime lookup runs once inside calculate_embedding_cost.
    if "embedding" in model_name or "embed" in model_name:
        return calculate_embedding_cost(model_name, input_tokens)

    rt_pricing = resolve_realtime_pricing(model_name)
    if rt_pricing:
        # Realtime rates are per-TOKEN (OpenRouter wire convention); normalize
        # to per-million so the flex multiplier and the cost arithmetic below
        # apply uniformly across both sources.
        in_rate, out_rate = rt_pricing[0] * Decimal(1000000), rt_pricing[1] * Decimal(1000000)
    elif "lite" in model_name:
        in_rate = Decimal("0.30")
        out_rate = Decimal("2.50")
    elif "pro" in model_name:
        in_rate = Decimal("1.25")
        out_rate = Decimal("10.00")
    else:
        # 3.8-flash post-promo rates (the promo halves to $0.75/$3.75 only
        # through 2026-12-31; realtime resolution carries the live rate when
        # reachable, and the overestimate direction is budget-conservative).
        in_rate = Decimal("1.50")
        out_rate = Decimal("7.50")

    if served_flex:
        in_rate *= Decimal("0.5")
        out_rate *= Decimal("0.5")

    cost = (Decimal(input_tokens) / Decimal(1000000) * in_rate) + (Decimal(output_tokens) / Decimal(1000000) * out_rate)
    return cost


def calculate_billed_cost(
    model_name: str, input_tokens: int, output_tokens: int, *, served_flex: bool = False
) -> Decimal:
    """Provider-aware cost dispatcher keyed on the billed model's identity.

    Rejection-spend paths historically priced every model through the Gemini
    calculator regardless of which provider actually billed the partial
    generation (CodeRabbit round-2 on round-15 SPEND): OpenRouter-rate models
    were misrecorded at Gemini rates on every rejection. The provider
    predicate mirrors determine_api_routing exactly — a slash-namespaced
    model that does not carry the google/ prefix routes to OpenRouter —
    duplicated here because pricing must stay import-clean of the transport
    and routing modules (they already depend on this one).
    """
    if "/" in model_name and not model_name.startswith("google/"):
        return calculate_openrouter_cost(model_name, input_tokens, output_tokens)
    return calculate_gemini_cost(model_name, input_tokens, output_tokens, served_flex=served_flex)


def calculate_openrouter_cost(model_name: str, input_tokens: int, output_tokens: int) -> Decimal:
    """
    Precise cost calculator for OpenRouter models. Returns $0.00 for :free models.
    Uses real-time rates resolved dynamically, falling back to static tiers if offline.
    """

    model_name = model_name.lower().strip()
    input_tokens = max(0, int(input_tokens))
    output_tokens = max(0, int(output_tokens))

    # OpenRouter marks free-tier models with a ":free" suffix or the "openrouter/free"
    # router. A bare "free" substring must not zero out paid models whose slug
    # happens to contain it, or spend would be under-recorded and the monthly
    # budget check bypassed.
    if model_name == "openrouter/free" or model_name.endswith(":free"):
        return Decimal("0.0")

    # Try resolving real-time pricing first
    rt_pricing = resolve_realtime_pricing(model_name)
    if rt_pricing:
        return _priced_cost(input_tokens, output_tokens, rt_pricing)

    # Standard rates (e.g. general fallback $0.50 per M tokens)
    return (Decimal(input_tokens) / Decimal(1000000) * Decimal("0.50")) + (
        Decimal(output_tokens) / Decimal(1000000) * Decimal("1.50")
    )
