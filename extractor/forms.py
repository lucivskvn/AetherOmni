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

from typing import Any, cast

from django import forms
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm


class TurnstileAuthenticationForm(AuthenticationForm):
    """Require the browser challenge before dispatching credentials to Supabase."""

    def clean(self) -> dict[str, Any]:
        if getattr(settings, "CF_TURNSTILE_SITE_KEY", "") and self.request and hasattr(self.request, "POST"):
            token = self.request.POST.get("cf-turnstile-response", "").strip()
            if not token:
                raise forms.ValidationError(
                    "CAPTCHA verification is required. Please complete the security check and try again.",
                    code="captcha_required",
                )
        try:
            return cast(dict[str, Any], super().clean())
        except forms.ValidationError as exc:
            # AUD-392: a Supabase 5xx/network failure is an outage, not bad
            # credentials — don't tell the user their password is wrong.
            if exc.code == "invalid_login" and getattr(self.request, "_supabase_auth_unavailable", False):
                raise forms.ValidationError(
                    "The authentication service is temporarily unavailable. Please try again later.",
                    code="auth_unavailable",
                ) from exc
            raise
