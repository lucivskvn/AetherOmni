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

"""Admin settings persistence view (SaveSettingsView)."""

from __future__ import annotations

import logging
from decimal import Decimal
from urllib.parse import urlparse

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.views import View

import extractor.views.view_common as view_common
from core.url_security import is_shared_service_wildcard
from extractor import surreal_db
from extractor.models import AuditAction
from extractor.request_utils import KEY_CSRF_TRUSTED_ORIGINS, is_superuser_only

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

MAX_MONTHLY_BUDGET_USD = Decimal("100000.00")


class SaveSettingsView(LoginRequiredMixin, UserPassesTestMixin, View):
    """
    Saves the configurable Monthly Budget, Source Library URI, LLM Model, and Custom Public Domains dynamically in SystemSettings.
    """

    def test_func(self) -> bool:
        return is_superuser_only(self.request.user)

    @staticmethod
    def _allowed_models() -> set[str]:
        from extractor.llm.llm_gateway import KNOWN_GEMINI_MODELS

        # Strict validation whitelist for SystemSettings selected_model to prevent unauthorized/expensive models
        return (
            {
                "auto",
                "openrouter/free",
                "openrouter/auto",
                "meta-llama/llama-3-8b-instruct:free",
                "google/gemma-2-9b-it:free",
                "qwen/qwen-2-7b-instruct:free",
            }
            | KNOWN_GEMINI_MODELS
            | {f"google/{m}" for m in KNOWN_GEMINI_MODELS}
        )

    @staticmethod
    def _invalid_csrf_origins(csrf_trusted_origins: str) -> list[str]:
        """Return origin entries the middleware would ignore at consumption time.

        Mirrors DynamicCsrfTrustedOriginsMiddleware: bare HTTPS origins only,
        and shared-service wildcards (*.run.app, *.cloudflareaccess.com) are
        rejected up front instead of being persisted and silently dropped.
        """
        raw_entries = [
            entry.strip() for line in csrf_trusted_origins.splitlines() for entry in line.split(",") if entry.strip()
        ]
        bad = []
        for origin in raw_entries:
            parsed = urlparse(origin)
            try:
                # urlparse keeps a malformed port inside netloc without
                # complaint; accessing the property raises — without this,
                # host:badport persists yet Django's exact-match CSRF check
                # can never honor it (round-12 B7).
                malformed_port = parsed.port is not None and not (0 < parsed.port < 65536)
            except ValueError:
                malformed_port = True
            if (
                parsed.scheme != "https"
                or not parsed.netloc
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or parsed.path
                or malformed_port
                or is_shared_service_wildcard(origin)
            ):
                bad.append(origin)
        return bad

    def post(self, request: HttpRequest) -> HttpResponse:
        monthly_budget_usd = request.POST.get("monthly_budget_usd", "10.00").strip()
        selected_model = request.POST.get("selected_model", "auto").strip()
        currency = request.POST.get("currency", "auto").strip()
        csrf_trusted_origins = request.POST.get(KEY_CSRF_TRUSTED_ORIGINS, "").strip()[:8192]

        if selected_model not in self._allowed_models():
            messages.error(request, "Invalid model selection.")
            return redirect("dashboard")

        if currency not in {"auto", "USD", "IDR", "SAR"}:
            messages.error(request, "Invalid currency selection.")
            return redirect("dashboard")

        try:
            budget_val = Decimal(monthly_budget_usd)
            if budget_val < 0:
                raise ValueError("Budget cannot be negative.")
            if budget_val > MAX_MONTHLY_BUDGET_USD:
                raise ValueError("Budget cannot exceed $100,000.00.")
        except ValueError, ArithmeticError:
            messages.error(request, "Invalid budget value provided. Must be a valid positive number up to $100,000.00.")
            return redirect("dashboard")

        # Require HTTPS origins so saved configuration cannot weaken CSRF transport security.
        if csrf_trusted_origins:
            bad_origins = self._invalid_csrf_origins(csrf_trusted_origins)
            if bad_origins:
                messages.error(
                    request,
                    f"Invalid trusted origin(s): {', '.join(bad_origins)}. Each entry must be a bare HTTPS origin "
                    "(scheme and host with optional valid port — no path, query, fragment, or credentials).",
                )
                return redirect("dashboard")

        payload = {
            "monthly_budget_usd": float(budget_val),
            "selected_model": selected_model,
            "currency": currency,
            KEY_CSRF_TRUSTED_ORIGINS: csrf_trusted_origins,
        }

        try:
            surreal_db.save_system_settings(payload)
        except Exception as exc:
            logger.warning("[SaveSettings] SurrealDB settings save failed: %s", exc)
            messages.error(request, "Settings could not be saved: the settings store is unavailable. Please retry.")
            return redirect("dashboard")

        try:
            from extractor.models import SystemSettings

            SystemSettings.objects.update_or_create(
                id=1,
                defaults={
                    "monthly_budget_usd": budget_val,
                    "selected_model": selected_model,
                    "currency": currency,
                    KEY_CSRF_TRUSTED_ORIGINS: csrf_trusted_origins,
                },
            )
        except Exception as orm_err:
            logger.debug("[SaveSettings] SQLite settings sync skipped: %s", orm_err)

        csrf_note = f", CSRF origins updated ({len(csrf_trusted_origins)} chars)"
        view_common.record_view_audit(
            request,
            AuditAction.SYSTEM_CONTROL,
            f"Updated system settings: Budget=${budget_val:.2f}, Model={selected_model}, Currency={currency}{csrf_note}.",
        )

        messages.success(request, "System settings updated successfully!")
        return redirect("dashboard")
