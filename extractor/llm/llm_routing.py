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

"""LLM model-name resolution and provider routing decisions.

Owns the configured-model lookup, stale-model allowlist guard, cheapest
regional model selection, and the auto/OpenRouter/Gemini routing decision
that ``llm_gateway.generate_*`` applies before dispatching to
``llm_transport``. ``llm_gateway`` re-exports this surface; patch targets
for names defined here should use ``extractor.llm.llm_routing.*``.

Error contract: degrade-don't-raise — resolution failures fall back to
``"auto"``/default routing rather than surfacing exceptions to callers.
"""

from __future__ import annotations

import logging
import os
from decimal import Decimal
from typing import cast

from extractor.llm.llm_pricing import resolve_realtime_pricing
from extractor.llm.llm_transport import (
    MODEL_GEMINI_FLASH,
    MODEL_GEMINI_FLASH_3_5,
    MODEL_GEMINI_FLASH_LITE,
    MODEL_GEMINI_PRO,
    MODEL_OPENROUTER_FREE,
    PREFIX_GOOGLE,
)
from extractor.surreal.surreal_offline_store import is_offline

logger = logging.getLogger(__name__)

# Allowlist of valid Gemini / Vertex model IDs (without google/ prefix).
# If a model name from the DB or config is not on this list and doesn't look
# like a qualified OpenRouter path, it will be replaced with the default to
# prevent 404 errors from stale or mis-typed configurations.
KNOWN_GEMINI_MODELS: frozenset[str] = frozenset(
    {
        MODEL_GEMINI_FLASH,
        MODEL_GEMINI_FLASH_LITE,
        MODEL_GEMINI_PRO,
        MODEL_GEMINI_FLASH_3_5,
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
        return cast(str, cached_model)

    # Prioritized candidate models ordered by cost efficiency (cheapest first)
    # Candidates are the live successor family only — the retired 2.x/1.5
    # generations (shutdown 2026-10-20 on Vertex, rerouted/dead on AI Studio)
    # must never be selected: price-feed entries for them are stale artifacts,
    # and picking one fails every call after the cascade exhausts.
    if is_vision:
        candidates = [
            MODEL_GEMINI_FLASH_LITE,  # 3.5-flash-lite — $0.30/$2.50 per 1M
            MODEL_GEMINI_FLASH,  # 3.8-flash — $0.75/$3.75 intro, $1.50/$7.50 from 2027-01
            MODEL_GEMINI_FLASH_3_5,
        ]
    else:
        candidates = [
            MODEL_GEMINI_FLASH_LITE,  # 3.5-flash-lite — $0.30/$2.50 per 1M
            MODEL_GEMINI_FLASH_3_5,
            MODEL_GEMINI_FLASH,  # 3.8-flash — quality tier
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


def resolve_model_name(model_name: str | None) -> str:
    """Resolve the effective model name: settings fallback, prefix strip, stale-model guard.

    Empty input falls back to ``SystemSettings.selected_model`` then ``"auto"``;
    ``google:`` prefixes are stripped and stale persisted names are remapped.
    """
    from extractor.models import SystemSettings

    if not model_name:
        try:
            settings_obj = SystemSettings.get_or_create_settings()
            model_name = settings_obj.selected_model
        except Exception:
            # Round-20 MIDW-F2: the model pin is a governance enforcement
            # input — 'auto' can route document-derived content to the
            # OpenRouter free tier, a provider boundary the operator never
            # consented to. During a settings outage (or malformed payload,
            # which fails per-row while the budget backend stays healthy)
            # silently re-routing generation is worse than honest unavailability.
            from extractor.surreal.surreal_offline_store import is_offline

            if not is_offline():
                raise
            logger.warning("[Gateway] Failed to resolve configured model; falling back to 'auto'", exc_info=True)
            model_name = "auto"
    else:
        model_name = str(model_name)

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


def determine_api_routing(model_name: str, is_vision: bool, openrouter_api_key: str) -> tuple[str, bool]:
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
        if "/" in model_name and not model_name.startswith(PREFIX_GOOGLE):
            use_openrouter = True

    return final_model, use_openrouter
