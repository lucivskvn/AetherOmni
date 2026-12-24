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

"""Supabase authentication leaf: Django user sync and the auth backend.

Owns ``SupabaseAuthBackend``, ``sync_supabase_user``/``generate_unique_username``,
admin-claim evaluation, CAPTCHA forwarding, and session attach. Wired through
Django's ``AUTHENTICATION_BACKENDS`` and the auth views; flat-tier residency
per AGENTS.md.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
import uuid
from typing import Any, cast

import httpx
from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.http import HttpRequest

from extractor import http_utils
from extractor.request_utils import APPLICATION_JSON
from extractor.surreal.surreal_offline_store import is_offline
from extractor.utils import validate_url_scheme

logger = logging.getLogger(__name__)

__all__ = [
    "SupabaseAuthBackend",
    "generate_unique_username",
    "sync_supabase_user",
]


def generate_unique_username(user_email: str) -> str:
    base_username = user_email.split("@")[0]

    candidate = base_username[:150]
    conflicting_user = User.objects.filter(username=candidate).first()
    if not conflicting_user or conflicting_user.email == user_email:
        return candidate

    email_hash = hashlib.sha256(user_email.encode("utf-8")).hexdigest()[:8]
    candidate = f"{base_username}_{email_hash}"[:150]
    conflicting_user = User.objects.filter(username=candidate).first()
    if not conflicting_user or conflicting_user.email == user_email:
        return candidate

    for attempt in range(1, 100):
        candidate = f"{base_username}_{attempt}"[:150]
        conflicting_user = User.objects.filter(username=candidate).first()
        if not conflicting_user or conflicting_user.email == user_email:
            return candidate

    # Fallback to UUID-derived candidate if loop exhausted
    return f"{base_username[:130]}_{uuid.uuid4().hex[:8]}"


def _get_or_create_django_user(user_email: str, django_username: str) -> tuple[User, bool]:
    # Deterministic binding: order by pk so duplicate-email rows always resolve
    # to the same account, and warn so operators can deduplicate (AUD-295).
    email_matches = User.objects.filter(email__iexact=user_email).order_by("pk")
    if email_matches.count() > 1:
        logger.warning(
            "[Auth] Multiple Django users share email %s; binding to pk=%s deterministically.",
            user_email,
            email_matches.values_list("pk", flat=True).first(),
        )
    user = email_matches.first()
    if user:
        return user, False

    # Each create runs in its own savepoint: a concurrent first-login for the
    # same email can trip the LOWER(email) unique index, and without a
    # savepoint the IntegrityError would poison the caller's atomic block so
    # the recovery lookup below raises TransactionManagementError instead
    # (AUD-418).
    candidates = [django_username, f"{django_username[:130]}_{uuid.uuid4().hex[:8]}"]
    for index, candidate in enumerate(candidates):
        try:
            with transaction.atomic():
                user = User.objects.create(
                    username=candidate,
                    email=user_email,
                    is_active=True,
                )
            return user, True
        except IntegrityError:
            existing = User.objects.filter(email__iexact=user_email).first()
            if existing:
                return existing, False
            if index == len(candidates) - 1:
                raise
    raise RuntimeError(f"Django user creation failed for {user_email}")


def _evaluate_admin_claim(user_email: str, user_info: dict[str, Any]) -> bool:
    admin_email = getattr(settings, "ADMIN_EMAIL", "").strip()
    # SEC-04: Only ADMIN_EMAIL server-side env var grants Django superuser.
    # app_metadata.is_admin is NOT trusted — any Supabase service-role holder
    # can set it on any user, granting immediate Django superuser on next login.
    # Log any attempted escalation via app_metadata for security monitoring.
    app_metadata = user_info.get("app_metadata", {})
    if app_metadata.get("is_admin") is True:
        logger.warning(
            "[Auth] app_metadata.is_admin=True claim detected for %s — ignored per SEC-04 policy.",
            user_email,
        )
    admin_emails = {e.strip().lower() for e in admin_email.split(",") if e.strip()}
    return bool(admin_emails) and user_email.lower() in admin_emails


def attach_supabase_subject_after_login(user, request, **kwargs) -> None:
    """Write the Supabase subject into the post-flush session.

    django.contrib.auth.login() flushes the session when switching accounts,
    wiping anything written before it; this user_logged_in receiver fires after
    the flush/cycle in every login path (exchange view and form login alike).
    """
    subject = getattr(user, "_supabase_subject", None)
    if not subject or request is None:
        return
    try:
        request.session["supabase_user_id"] = subject
        # Stamp the revalidation epoch at establishment (CodeRabbit on #611):
        # password and admin logins reach the session through this receiver
        # rather than the exchange view, and without the stamp the subject
        # middleware flushed them on the very first protected page load.
        from core.session_keys import SUPABASE_REFRESH_TOKEN_SESSION_KEY, SUPABASE_VALIDATED_AT_SESSION_KEY

        request.session[SUPABASE_VALIDATED_AT_SESSION_KEY] = time.time()
        # Server-side renewal credential: the heartbeat revalidates through
        # this token rather than any browser-held artifact (the SDK-local
        # session is deliberately wiped at login). Absent on legacy sessions
        # and paths where the provider response carried none — those simply
        # cannot renew and die at the TTL as before.
        refresh_token = getattr(user, "_supabase_refresh_token", None)
        if isinstance(refresh_token, str) and refresh_token:
            request.session[SUPABASE_REFRESH_TOKEN_SESSION_KEY] = refresh_token
    except Exception as sess_err:
        logger.debug("[Auth] Failed to set supabase_user_id on session: %s", sess_err)


def carry_login_credentials(user: Any, user_info: dict, resp_data: dict) -> None:
    """Carry login-establishment credentials on the user object.

    The user_logged_in receiver writes them into the session after login()'s
    flush (AUD: account switching wiped the pre-login write and emptied the
    actor id). The grant/refresh response carries the renewal credential;
    the receiver stores it server-side. Never logged, never rendered.
    """
    user._supabase_subject = user_info.get("id", "")
    carried_refresh = resp_data.get("refresh_token")
    if isinstance(carried_refresh, str) and carried_refresh:
        user._supabase_refresh_token = carried_refresh


def sync_supabase_user(
    resp_data: dict[str, Any],
    username: str | None,
) -> User | None:
    """
    Retrieve or create a Django User from a successful Supabase auth response.
    Promotes to superuser/staff if the email matches the ADMIN_EMAIL.
    The Supabase user_id reaches the session through the user_logged_in
    receiver (attach_supabase_subject_after_login), not here.
    """
    user_info = resp_data.get("user", {})
    user_email = str(user_info.get("email") or username or "").strip()
    if not user_email:
        raise ValueError("Supabase identity has no email address; account sync is impossible.")
    if not user_info.get("id"):
        # An empty subject is worse than a failure: the session write stores "",
        # the subject middleware reads it as absent and drops the session on the
        # very next request — an infinite login→logout loop with no signal.
        raise ValueError("Supabase identity has no subject id; account sync is impossible.")
    django_username = generate_unique_username(user_email)

    with transaction.atomic():
        user, created = _get_or_create_django_user(user_email, django_username)
        if not user.is_active:
            # Django-side deactivation is the operator ban path; Supabase is
            # only the IdP, so an inactive account must not get a session.
            logger.warning("[Auth] Login rejected for deactivated account: %s", user_email)
            return None
        is_promoted_admin = _evaluate_admin_claim(user_email, user_info)

        role_changed = user.is_superuser != is_promoted_admin or user.is_staff != is_promoted_admin
        if role_changed and (user.is_superuser or user.is_staff) and not is_promoted_admin:
            # Explicit demotion path: ADMIN_EMAIL is the sole authority, so a
            # privileged account absent from it loses privileges on next login
            # (AUD-295). Log staff-only demotions too — privilege removal must
            # never be silent.
            logger.warning("[Auth] Demoting privileged user %s: email not in ADMIN_EMAIL.", user_email)
        user.is_superuser = is_promoted_admin
        user.is_staff = is_promoted_admin

        if created or role_changed:
            user.set_unusable_password()
            user.save()
            logger.info("[Auth] Django sync account created/updated from Supabase claims: %s", user_email)
        else:
            logger.info("[Auth] Supabase user session established: %s", user_email)

        carry_login_credentials(user, user_info, resp_data)

    return user


class SupabaseAuthBackend(ModelBackend):
    """
    Custom server-side authentication backend that authenticates credentials against
    Supabase GoTrue Auth service, dynamically creating standard Django User accounts
    and establishing local authenticated sessions. Local Django authentication is used
    only when Supabase is explicitly unconfigured (for offline development).
    """

    def authenticate(
        self,
        request: HttpRequest | None,
        username: str | None = None,
        password: str | None = None,
        **kwargs: Any,
    ) -> User | None:
        supabase_url = getattr(settings, "SUPABASE_URL", "")
        supabase_key = getattr(settings, "SUPABASE_PUBLIC_KEY", "")

        target_email = (username or "").strip()
        is_email = "@" in target_email

        def _fallback_local_auth() -> User | None:
            if is_email:
                user = User.objects.filter(email__iexact=target_email).first()
                if user:
                    return super(SupabaseAuthBackend, self).authenticate(
                        request, username=user.username, password=password, **kwargs
                    )
            return super(SupabaseAuthBackend, self).authenticate(request, username, password, **kwargs)

        if not supabase_url or not supabase_key:
            # Local password auth is a development/offline escape hatch only.
            # A partially or fully unconfigured production deployment must
            # fail closed: falling back to ModelBackend would bypass the IdP
            # and leave Turnstile tokens unverified (they are only checked
            # for presence, never validated, on the local path).
            if getattr(settings, "DEBUG", False) or is_offline():
                return _fallback_local_auth()
            logger.warning(
                "[Auth] Supabase is not fully configured; refusing local password authentication in production."
            )
            return None

        if not is_email:
            # A configured Supabase deployment accepts email identities only.
            # Allowing username/password auth here would bypass the IdP entirely.
            return None

        if not re.fullmatch(r"[^@\s]+@[^@\s.]+\.[^@\s]+", target_email):
            logger.warning("[Auth] Supabase auth rejected: '%s' is not a valid email format.", target_email)
            return None

        return self._exchange_supabase_credentials(request, target_email, password, (supabase_url, supabase_key))

    def _exchange_supabase_credentials(
        self,
        request: HttpRequest | None,
        target_email: str,
        password: str | None = None,
        config: tuple[str, str] | None = None,
    ) -> User | None:
        if not password:
            return None

        supabase_url, supabase_key = (
            config
            if config
            else (
                getattr(settings, "SUPABASE_URL", ""),
                getattr(settings, "SUPABASE_PUBLIC_KEY", ""),
            )
        )
        captcha_token = request.POST.get("cf-turnstile-response", "") if request else ""
        if not _supabase_captcha_allows(captcha_token):
            return None
        body: dict[str, Any] = {"email": target_email, "password": password}
        if captcha_token:
            body["gotrue_meta_security"] = {"captcha_token": captcha_token}

        resp_data = _request_supabase_token(request, supabase_url, supabase_key, body)
        if resp_data is None:
            return None
        if getattr(settings, "SUPABASE_CONFIRM_EMAIL_REQUIRED", True):
            # Enforcement parity with the session-exchange boundary: the
            # password grant must not admit unverified identities either.
            grant_user = resp_data.get("user", {}) if isinstance(resp_data, dict) else {}
            email_confirmed = bool(grant_user.get("email_confirmed_at") or grant_user.get("confirmed_at"))
            if not email_confirmed:
                logger.info("[Auth] Supabase password grant rejected: email unconfirmed.")
                return None
        return sync_supabase_user(resp_data, target_email)


def _supabase_captcha_allows(captcha_token: str) -> bool:
    """Require Turnstile token presence before dispatch; GoTrue performs verification (AUD-296)."""
    turnstile_required = bool(getattr(settings, "CF_TURNSTILE_SITE_KEY", ""))
    if turnstile_required and not captcha_token:
        logger.warning("[Auth] Supabase authentication rejected before dispatch: security check incomplete.")
        return False
    # Do not redeem the token locally: Cloudflare Turnstile tokens are
    # single-use and are forwarded to Supabase GoTrue, the sole verifier.
    return True


def _mark_auth_unavailable(request: HttpRequest | None) -> None:
    """Flag IdP outages so the login form shows 'unavailable', not 'bad credentials' (AUD-392)."""
    if request is not None:
        request._supabase_auth_unavailable = True


def _request_supabase_token(
    request: HttpRequest | None, supabase_url: str, supabase_key: str, body: dict[str, Any]
) -> dict[str, Any] | None:
    """POST the password grant to GoTrue; returns the token response or None."""
    url = f"{supabase_url.rstrip('/')}/auth/v1/token?grant_type=password"
    app_ver = getattr(settings, "APP_VERSION", "unknown")
    headers = {
        "apikey": supabase_key,
        "Content-Type": APPLICATION_JSON,
        "User-Agent": f"KORDA-AuthClient/{app_ver}",
    }
    try:
        validate_url_scheme(url)
        return cast(
            dict[str, Any] | None,
            http_utils.request_json("POST", url, headers=headers, json_body=body, timeout=5),
        )
    except httpx.HTTPStatusError as e:
        status_code = e.response.status_code
        logger.warning("[Auth] Supabase authentication rejected: HTTP %s", status_code)
        if status_code == 429 or status_code >= 500:
            # Rate limiting and upstream outages are transient, not bad
            # credentials — surface them as unavailable (AUD-417).
            _mark_auth_unavailable(request)
        return None
    except Exception as e:
        logger.warning("[Auth] Supabase API network connectivity exception: %s", e)
        _mark_auth_unavailable(request)
        return None
