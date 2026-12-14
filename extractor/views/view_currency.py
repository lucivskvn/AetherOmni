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

"""Locale-aware currency resolution and localized cost formatting.

Exchange-rate fetching with SurrealDB KV
/ Django cache fallback, Accept-Language currency detection, and USD→local
price formatting. Import via ``extractor.views.view_currency``.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from typing import TypedDict, cast

import httpx
from django.http import HttpRequest

from extractor import http_utils
from extractor.views.view_logging import VIEWS_LOGGER_NAME

logger = logging.getLogger(VIEWS_LOGGER_NAME)


class CurrencyDetails(TypedDict):
    """Resolved display currency: code, symbol, and USD->local exchange rate."""

    currency_code: str
    symbol: str
    rate: Decimal


# ── Fallback exchange rates (used if the external API is offline) ─────────────
# Approximate rates as of mid-2026 — stale but far better than a blocking 5s timeout.
_FALLBACK_RATES: dict[str, float] = {
    "USD": 1.0,
    "EUR": 0.92,
    "GBP": 0.79,
    "IDR": 16200.0,
    "SAR": 3.75,
    "TRY": 32.0,
    "BRL": 5.5,
    "MXN": 17.0,
    "ARS": 1000.0,
    "CLP": 950.0,
    "COP": 4000.0,
    "PEN": 3.7,
    "AUD": 1.5,
    "CAD": 1.4,
    "INR": 83.0,
    "JPY": 150.0,
    "KRW": 1350.0,
    "SGD": 1.35,
}

# Currencies whose minor unit is not used in everyday pricing.
_ZERO_DECIMAL_CURRENCIES = {"IDR", "JPY", "KRW"}

_CURRENCY_SYMBOLS: dict[str, str] = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "IDR": "Rp ",
    "SAR": "SR ",
    "TRY": "₺",
    "BRL": "R$ ",
    "MXN": "$",
    "ARS": "$",
    "CLP": "$",
    "COP": "$",
    "PEN": "S/ ",
    "AUD": "A$",
    "CAD": "C$",
    "INR": "₹",
    "JPY": "¥",
    "KRW": "₩",
    "SGD": "S$",
}

# Region subtags whose currency differs from the language default —
# e.g. "es-MX" must not resolve to EUR, "pt-BR" must not resolve to EUR.
_REGION_CURRENCY: dict[str, tuple[str, str]] = {
    "br": ("BRL", "R$ "),
    "mx": ("MXN", "$"),
    "ar": ("ARS", "$"),
    "cl": ("CLP", "$"),
    "co": ("COP", "$"),
    "pe": ("PEN", "S/ "),
    "au": ("AUD", "A$"),
    "ca": ("CAD", "C$"),
    "in": ("INR", "₹"),
    "jp": ("JPY", "¥"),
    "kr": ("KRW", "₩"),
    "sg": ("SGD", "S$"),
}


def _resolve_currency_and_symbol(accept_language: str) -> tuple[str, str]:
    # Parse the highest-weighted language tag: naive substring checks misfire on
    # region subtags (e.g. "es-AR" contains "ar" and would wrongly pick SAR).
    first_tag = (accept_language or "").split(",")[0].split(";")[0].strip().lower()
    parts = [p for p in re.split(r"[-_]", first_tag) if p]
    lang = parts[0] if parts else ""
    # BCP-47 allows an optional script subtag (zh-Hans-SG): the region is the
    # last subtag, not parts[1], so "zh-Hans-SG" resolves to SG.
    region = parts[-1] if len(parts) > 1 else ""

    # Region wins over language defaults when the locale pins a distinct
    # currency (es-MX, pt-BR, en-AU, ...); otherwise fall back to language.
    region_currency = _REGION_CURRENCY.get(region)
    if region_currency is not None:
        return region_currency

    if lang == "id":
        return "IDR", "Rp "
    if lang == "ar":
        return "SAR", "SR "
    if lang in {"de", "fr", "es", "it", "nl", "pt"}:
        return "EUR", "€"
    if region == "gb":
        return "GBP", "£"
    if lang == "tr":
        return "TRY", "₺"
    return "USD", "$"


def _fetch_live_rates_with_fallback() -> dict[str, float] | None:
    rates: dict[str, float] | None = None
    try:
        data = http_utils.request_json("GET", "https://open.er-api.com/v6/latest/USD", timeout=5)
        if not isinstance(data, dict):
            # A 200 carrying valid non-object JSON (null, list, string) would
            # otherwise escape as AttributeError on data.get — outside the
            # fallback except tuple — and 500 every currency-rendered view.
            raise ValueError("Exchange-rate payload is not a JSON object.")
        if data.get("result") == "success":
            rates = cast(dict[str, float], data.get("rates", {}))
            # A malformed upstream payload (rates as list/string) would be
            # cached for 24h and then crash rates.get() on every rendered
            # page — treat it as a fetch failure and use fallbacks (AUD-421).
            if not isinstance(rates, dict):
                raise ValueError("Exchange-rate payload 'rates' is not an object.")
            try:
                from extractor import surreal_db

                surreal_db.kv_cache_set("usd_exchange_rates", rates, ttl_seconds=86400)
            except (RuntimeError, ValueError, KeyError, AttributeError) as exc:
                logger.debug("[Exchange Rates] Failed to cache rates: %s", exc)
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        logger.exception("[Exchange Rates] Error fetching live rates: %s — using fallback.", exc)
        rates = _FALLBACK_RATES.copy()
        try:
            from extractor import surreal_db

            surreal_db.kv_cache_set("usd_exchange_rates", rates, ttl_seconds=3600)
        except (RuntimeError, ValueError, KeyError, AttributeError) as exc:
            logger.debug("[Exchange Rates] Failed to cache fallback rates: %s", exc)
    return rates


def _get_exchange_rates() -> dict[str, float] | None:
    rates: dict[str, float] | None = None
    try:
        from extractor import surreal_db

        rates = surreal_db.kv_cache_get("usd_exchange_rates")
    except (RuntimeError, ValueError, KeyError, AttributeError) as exc:
        logger.debug("[Exchange Rates] Failed to read cached rates: %s", exc)

    if not rates:
        from django.core.cache import cache

        rates = cache.get("usd_exchange_rates")

    if not rates:
        rates = _fetch_live_rates_with_fallback()
        try:
            cache.set("usd_exchange_rates", rates, 3600)
        except Exception as exc:
            logger.debug("[Exchange Rates] Failed to populate local cache: %s", exc)
    return rates


def get_locale_currency_details(request: HttpRequest | None) -> CurrencyDetails:
    """
    Resolves target currency, local currency name, and current exchange rate from USD
    by parsing browser settings (HTTP_ACCEPT_LANGUAGE) or system settings override.
    Caches fallback rates for 1 hour when external API is unavailable.
    Uses SurrealDB KV cache instead of Redis.
    """
    from extractor.models import SystemSettings

    try:
        settings_obj = SystemSettings.get_or_create_settings()
        selected_currency = settings_obj.currency
    except (SystemSettings.DoesNotExist, AttributeError, RuntimeError) as exc:
        logger.debug("[Currency] SystemSettings read failed, using auto currency: %s", exc)
        selected_currency = "auto"

    if selected_currency and selected_currency != "auto":
        currency = selected_currency
        symbol = _CURRENCY_SYMBOLS.get(currency, "$")
    else:
        accept_language = request.META.get("HTTP_ACCEPT_LANGUAGE", "").lower() if request else ""
        currency, symbol = _resolve_currency_and_symbol(accept_language)

    rates = _get_exchange_rates()
    rate = rates.get(currency, 1.0) if isinstance(rates, dict) else 1.0
    # Exchange-rate API values are untrusted: keep only finite positive
    # numerics so a malformed upstream payload can't crash rendering or
    # display negative localized prices (AUD-381).
    try:
        rate_dec = Decimal(str(rate))
        if not rate_dec.is_finite() or rate_dec <= 0:
            rate_dec = Decimal("1")
    except Exception as exc:
        logger.debug("[Currency] Invalid exchange rate %r, falling back to 1: %s", rate, exc)
        rate_dec = Decimal("1")
    return {"currency_code": currency, "symbol": symbol, "rate": rate_dec}


def format_localized_cost(cost_usd: Decimal, currency_details: CurrencyDetails) -> str:
    """Formats USD pricing into both localized and USD formats."""
    usd_val = Decimal(str(cost_usd))
    try:
        rate = Decimal(str(currency_details["rate"]))
        if not rate.is_finite() or rate <= 0:
            rate = Decimal("1")
    except Exception as exc:
        logger.debug("[Currency] Invalid stored rate, falling back to 1: %s", exc)
        rate = Decimal("1")
    local_val = usd_val * rate

    def fmt_usd(v: Decimal) -> str:
        if v < Decimal("0.10") and v > 0:
            return f"${v:.4f}"
        return f"${v:.2f}"

    if currency_details["currency_code"] == "USD":
        return fmt_usd(usd_val)

    if currency_details["currency_code"] in _ZERO_DECIMAL_CURRENCIES:
        return f"{currency_details['symbol']}{int(local_val):,} (~{fmt_usd(usd_val)})"

    return f"{currency_details['symbol']}{local_val:.2f} (~{fmt_usd(usd_val)})"
