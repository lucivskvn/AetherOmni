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

"""Supabase auth views: registration, login, session exchange, and Turnstile verification."""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import LoginView
from django.core.exceptions import ValidationError
from django.core.validators import EmailValidator
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

import extractor.views.view_common as view_common
from core.session_keys import (
    SUPABASE_REFRESH_TOKEN_SESSION_KEY,
    SUPABASE_USER_ID_SESSION_KEY,
    SUPABASE_VALIDATED_AT_SESSION_KEY,
)
from extractor.request_utils import APPLICATION_JSON, get_client_ip

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

RATE_LIMIT_MESSAGE = "Too many attempts. Please wait a minute and try again."
TEMPLATE_REGISTER = "extractor/register.html"
TEMPLATE_FORGOT_PASSWORD = "extractor/forgot_password.html"  # nosec B105
AUTHENTICATION_FAILED_MESSAGE = "Authentication failed."
AUTHENTICATION_SERVICE_UNAVAILABLE_MESSAGE = "Authentication service unavailable."
AUTH_PROVIDER_UNAVAILABLE_DETAIL = "the authentication service is temporarily unavailable. Please try again later."
AUTH_NETWORK_ERROR_DETAIL = "A network error occurred. Please try again later."
ACCOUNT_RECOVERY_NEUTRAL_MESSAGE = (
    "If an account exists for that address, a recovery link has been sent. Please check your email inbox."
)


@dataclass(frozen=True)
class _SupabaseAuthContext:
    """Supabase Auth transport settings shared by register/recover calls.

    Resolved once per request so the four values cannot drift between the
    settings reads and the API call.
    """

    url: str
    key: str
    app_url: str
    captcha_token: str | None = None


def _supabase_auth_context(request: HttpRequest) -> _SupabaseAuthContext:
    return _SupabaseAuthContext(
        url=getattr(settings, "SUPABASE_URL", ""),
        key=getattr(settings, "SUPABASE_PUBLIC_KEY", ""),
        app_url=getattr(settings, "APP_URL", "http://localhost:8000"),
        captcha_token=request.POST.get("cf-turnstile-response", ""),
    )


def _turnstile_token_error(request) -> str | None:
    """Return a user-facing error when configured Turnstile token presence is missing."""
    if not getattr(settings, "CF_TURNSTILE_SITE_KEY", ""):
        return None
    captcha_token = request.POST.get("cf-turnstile-response", "").strip()
    if not captcha_token:
        return "CAPTCHA verification is required. Please complete the security check and try again."
    # Do not call Cloudflare siteverify here. Turnstile tokens are single-use,
    # and this token is forwarded to Supabase GoTrue, the sole verifier.
    return None


_email_validator = EmailValidator(allowlist=None)


def _validate_email_format(email: str) -> bool:
    """Validate email address supporting standard, multi-label, and IDNA domains."""
    if not email or "@" not in email or len(email) > 254:
        return False
    try:
        _email_validator(email)
        return True
    except ValidationError:
        return False


def _validate_registration_inputs(
    email: str, password: str, confirm_password: str, supabase_url: str, supabase_key: str
) -> str | None:
    """Returns an error message string or None if input is valid."""

    if not email or not password:
        return "Email and Password are required."

    if password != confirm_password:
        return "Passwords do not match."

    if not supabase_url or not supabase_key:
        return "Supabase integration is not configured. Local registration is disabled."

    # Deny the configured admin identity and the literal admin@ prefix. The
    # Supabase project hostname is not a mail domain, so checking email
    # domains against it is dead logic (AUD-275).
    admin_emails = {e.strip().lower() for e in (getattr(settings, "ADMIN_EMAIL", "") or "").split(",") if e.strip()}
    email_lower = email.lower()
    if email_lower.startswith("admin@") or email_lower in admin_emails:
        return "Registration of administrative or system email addresses is not permitted."

    if len(password) < 8:
        return "Password must be at least 8 characters long."

    if not _validate_email_format(email):
        return "Invalid email format."

    return None


def _call_supabase_auth_endpoint(
    endpoint: str,
    redirect_path: str,
    request_body: dict[str, Any],
    ctx: _SupabaseAuthContext,
    failure_prefix: str,
) -> tuple[bool, str | None]:
    """POST a CAPTCHA-protected Supabase Auth request and normalize its errors."""

    import httpx

    from extractor import http_utils
    from extractor.utils import validate_url_scheme

    redirect_url = urllib.parse.quote(ctx.app_url.rstrip("/") + redirect_path)
    url = f"{ctx.url.rstrip('/')}/auth/v1/{endpoint}?redirect_to={redirect_url}"
    try:
        validate_url_scheme(url)
        headers = {
            "apikey": ctx.key,
            "Content-Type": "application/json",
            "User-Agent": f"KORDA-AuthClient/{getattr(settings, 'APP_VERSION', 'unknown')}",
        }
        if ctx.captcha_token:
            request_body["gotrue_meta_security"] = {"captcha_token": ctx.captcha_token}
        http_utils.request("POST", url, headers=headers, json_body=request_body, timeout=5)
        return True, None
    except httpx.HTTPStatusError as e:
        status_code = e.response.status_code
        if status_code == 429 or status_code >= 500:
            # IdP outage, not a credential problem: do not surface raw upstream
            # error bodies to users (AGENTS.md auth-failure contract).
            logger.warning("[Supabase Auth] %s upstream outage (HTTP %s)", endpoint, status_code)
            return (
                False,
                f"{failure_prefix}: {AUTH_PROVIDER_UNAVAILABLE_DETAIL}",
            )
        body_bytes = e.response.content.decode("utf-8", errors="replace")
        try:
            err_data = json.loads(body_bytes)
            error_fields = ("msg", "message", "error_description", "error")
            err_msg = next((err_data.get(field) for field in error_fields if err_data.get(field)), body_bytes)
        except json.JSONDecodeError, KeyError, AttributeError:
            err_msg = "Authentication provider returned an invalid response."
        # 4xx detail is logged server-side but never surfaced: GoTrue messages
        # distinguish existing/absent accounts ("User already registered")
        # and leak provider internals, enabling account enumeration.
        logger.info("[Supabase Auth] %s rejected (HTTP %s): %s", endpoint, status_code, str(err_msg)[:255])
        return False, f"{failure_prefix}: check your details and try again, or sign in if you already have an account."
    except ValueError as e:
        logger.warning("[Supabase Auth] %s rejected request URL: %s", endpoint, e)
        return False, f"{failure_prefix}: the authentication service rejected the request."
    except Exception as e:
        logger.warning("[Supabase Auth] %s network error: %s", endpoint, e)
        return False, AUTH_NETWORK_ERROR_DETAIL


def _register_supabase_user(
    email: str,
    password: str,
    ctx: _SupabaseAuthContext,
) -> tuple[bool, str | None]:
    """Make the Supabase signup API call. Returns (success: bool, error_msg: str | None)."""
    return _call_supabase_auth_endpoint(
        "signup",
        "/login",
        {"email": email, "password": password},
        ctx,
        "Supabase Signup Failed",
    )


def _auth_post_rate_limited(request, scope: str, max_requests: int = 5) -> bool:
    """Throttle anonymous credential endpoints by source IP (fails closed in production)."""
    key = f"{scope}:{get_client_ip(request)}"
    return not view_common.consume_distributed_rate_limit_slot(
        surreal_key=key, cache_key=key, max_requests=max_requests, window_seconds=60
    )


@require_http_methods(["GET", "POST"])
def register_view(request: HttpRequest) -> HttpResponse:
    """
    Handles new user signups via Supabase Auth.
    """
    prefill: dict[str, str] = {}
    if request.method == "POST":
        email = request.POST.get("email", "").strip()
        # Preserve the typed email across error re-renders; wiping it forces
        # users to retype after every validation/rate-limit/Turnstile failure.
        prefill = {"prefill_email": email}
        if _auth_post_rate_limited(request, "register"):
            messages.error(request, RATE_LIMIT_MESSAGE)
            return render(request, TEMPLATE_REGISTER, prefill)
        password = request.POST.get("password", "")
        confirm_password = request.POST.get("confirm_password", "")

        ctx = _supabase_auth_context(request)
        error_msg = _validate_registration_inputs(email, password, confirm_password, ctx.url, ctx.key)
        if error_msg:
            messages.error(request, error_msg)
            return render(request, TEMPLATE_REGISTER, prefill)

        turnstile_error = _turnstile_token_error(request)
        if turnstile_error:
            messages.error(request, turnstile_error)
            return render(request, TEMPLATE_REGISTER, prefill)

        success, error_msg = _register_supabase_user(email, password, ctx)
        if success:
            messages.success(request, "Registration successful! Please check your email for the activation link.")
            return redirect("login")
        else:
            messages.error(request, error_msg)

    return render(request, TEMPLATE_REGISTER, prefill)


def _send_supabase_recovery(
    email: str,
    ctx: _SupabaseAuthContext,
) -> tuple[bool, str | None]:
    return _call_supabase_auth_endpoint(
        "recover",
        "/reset-password-confirm",
        {"email": email},
        ctx,
        "Supabase Recovery Failed",
    )


def _report_recovery_failure(request, error_msg: str | None) -> bool:
    """Report provider outages distinctly while keeping account errors enumeration-safe.

    Returns True when the failure is a transient provider outage — only then
    may the caller render a distinct retry invitation. Account-class failures
    must mirror the success chrome exactly (redirect included): an identical
    message inside a differently-shaped response still enumerates accounts on
    deployments whose GoTrue returns 4xx for absent addresses.
    """
    transient_provider_error = error_msg and (
        AUTH_PROVIDER_UNAVAILABLE_DETAIL in error_msg or error_msg.startswith(AUTH_NETWORK_ERROR_DETAIL)
    )
    if transient_provider_error:
        # Recovery responses must not claim a link was sent when the IdP
        # could not accept the request at all (AGENTS.md auth-failure contract).
        logger.warning("[Auth] Account recovery unavailable due to provider failure: %s", error_msg)
        messages.error(request, "The authentication service is temporarily unavailable. Please try again later.")
        return True
    # Collapse credential/account provider errors: distinguishable responses
    # enable account enumeration on the recover endpoint (AUD-276). The
    # success LEVEL is part of the mirrored chrome, not just the text and
    # redirect shape: the alert template styles success vs error cards with
    # different classes and icons, so an error-level neutral message would
    # still enumerate accounts on deployments whose GoTrue 4xxes absent
    # addresses — the neutral copy is phrased conditionally precisely so the
    # success chrome stays truthful for either outcome.
    logger.warning("[Auth] Account recovery failed for submitted address: %s", error_msg)
    messages.success(request, ACCOUNT_RECOVERY_NEUTRAL_MESSAGE)
    return False


def _dispatch_password_recovery(request: HttpRequest, email: str) -> HttpResponse:
    """Validate, gate, and dispatch a recovery email; render or redirect the outcome."""
    if _auth_post_rate_limited(request, "password_recovery"):
        messages.error(request, RATE_LIMIT_MESSAGE)
        return render(request, TEMPLATE_FORGOT_PASSWORD, {"prefill_email": email})
    if not email:
        messages.error(request, "Email is required.")
        return render(request, TEMPLATE_FORGOT_PASSWORD)

    if not _validate_email_format(email):
        messages.error(request, "Invalid email format.")
        return render(request, TEMPLATE_FORGOT_PASSWORD, {"prefill_email": email})

    ctx = _supabase_auth_context(request)
    if not ctx.url or not ctx.key:
        messages.error(request, "Supabase integration is not configured.")
        return render(request, TEMPLATE_FORGOT_PASSWORD, {"prefill_email": email})

    turnstile_error = _turnstile_token_error(request)
    if turnstile_error:
        messages.error(request, turnstile_error)
        return render(request, TEMPLATE_FORGOT_PASSWORD, {"prefill_email": email})

    success, error_msg = _send_supabase_recovery(email, ctx)
    if success:
        messages.success(request, ACCOUNT_RECOVERY_NEUTRAL_MESSAGE)
        return redirect("login")
    if _report_recovery_failure(request, error_msg):
        return render(request, TEMPLATE_FORGOT_PASSWORD, {"prefill_email": email})
    # Non-transient failures mirror the success chrome exactly — a neutral
    # message in a differently-shaped response still enumerates accounts.
    return redirect("login")


@require_http_methods(["GET", "POST"])
def forgot_password_view(request: HttpRequest) -> HttpResponse:
    """
    Dispatches a password recovery email via Supabase Auth.
    """
    if request.method == "POST":
        return _dispatch_password_recovery(request, request.POST.get("email", "").strip())

    return render(request, TEMPLATE_FORGOT_PASSWORD)


@require_http_methods(["GET", "HEAD"])
@never_cache
def reset_password_confirm_view(request: HttpRequest) -> HttpResponse:
    """
    Renders the password update confirmation view.
    Actual update is handled via client-side Javascript using the saved recovery token.
    """
    supabase_url = getattr(settings, "SUPABASE_URL", "")
    supabase_key = getattr(settings, "SUPABASE_PUBLIC_KEY", "")

    context = {
        "supabase_url": supabase_url,
        "supabase_key": supabase_key,
    }
    return render(request, "extractor/reset_password_confirm.html", context)


def establish_session_revalidation(request: HttpRequest, body: Any) -> None:
    """Stamp the revalidation epoch and capture the server-side renewal credential.

    The access token was validated against GoTrue moments ago: this stamp
    starts the revalidation clock the subject middleware enforces (Auth-1).
    The refresh token is captured because the browser wipes its SDK session
    after exchange — without server-side storage no renewal pipeline exists
    at all (CodeRabbit on #611). DB-backed sessions keep it off the wire.
    """
    request.session[SUPABASE_VALIDATED_AT_SESSION_KEY] = time.time()
    raw_refresh = body.get("refresh_token") if isinstance(body, dict) else None
    if isinstance(raw_refresh, str) and raw_refresh.strip():
        request.session[SUPABASE_REFRESH_TOKEN_SESSION_KEY] = raw_refresh.strip()


def _refresh_supabase_token(
    supabase_url: str, supabase_key: str, refresh_token: str
) -> tuple[Any, JsonResponse | None]:
    """Renew a GoTrue session through the refresh_token grant.

    Returns (grant_data, None) on success or (None, JsonResponse) on failure.
    4xx rejections → 401: the token is dead — ban, revocation, rotation
    replay, or expiry — and retrying the same credential is pointless.
    429/5xx → 503 so provider outages are not misreported as revocation
    (AUD-417 parity; a provider blip must never masquerade as a ban).
    """
    import httpx

    from extractor import http_utils
    from extractor.utils import validate_url_scheme

    url = f"{supabase_url.rstrip('/')}/auth/v1/token?grant_type=refresh_token"
    validate_url_scheme(url)
    headers = {
        "apikey": supabase_key,
        "Content-Type": APPLICATION_JSON,
    }
    try:
        return http_utils.request_json(
            "POST", url, headers=headers, json_body={"refresh_token": refresh_token}, timeout=5
        ), None
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        if status_code == 429 or status_code >= 500:
            logger.warning("[Auth] Session renewal hit provider outage: HTTP %s", status_code)
            return None, JsonResponse({"error": AUTHENTICATION_SERVICE_UNAVAILABLE_MESSAGE}, status=503)
        logger.info("[Auth] Session renewal rejected by provider: HTTP %s", status_code)
        return None, JsonResponse({"error": AUTHENTICATION_FAILED_MESSAGE}, status=401)


def _fetch_supabase_user_info(
    supabase_url: str, supabase_key: str, access_token: str
) -> tuple[Any, JsonResponse | None]:
    """Validate an access token against Supabase /auth/v1/user.

    Returns (user_info, None) on success or (None, JsonResponse) on failure.
    4xx rejections → 401 (bad/expired token); 429/5xx → 503 so provider
    outages are not misreported as credential failures (AUD-417 parity).
    Other failures propagate to the caller's 500 handler.
    """
    import httpx

    from extractor import http_utils
    from extractor.utils import validate_url_scheme

    url = f"{supabase_url.rstrip('/')}/auth/v1/user"
    validate_url_scheme(url)
    headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {access_token}",
        "Content-Type": APPLICATION_JSON,
    }
    try:
        return http_utils.request_json("GET", url, headers=headers, timeout=5), None
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        if status_code == 429 or status_code >= 500:
            logger.warning("[Auth] Session exchange hit provider outage: HTTP %s", status_code)
            return None, JsonResponse({"error": AUTHENTICATION_SERVICE_UNAVAILABLE_MESSAGE}, status=503)
        logger.info("[Auth] Session exchange rejected by provider: HTTP %s", status_code)
        return None, JsonResponse({"error": AUTHENTICATION_FAILED_MESSAGE}, status=401)
    except httpx.RequestError as exc:
        logger.warning("[Auth] Session exchange transport failure: %s", exc)
        return None, JsonResponse({"error": AUTHENTICATION_SERVICE_UNAVAILABLE_MESSAGE}, status=503)


_DOC_MUTATION_NEXT_RE = re.compile(r"^/document/(?P<doc_uuid>[0-9a-fA-F-]{36})/(?:save|delete|retry|cancel)/?$")
# /deployment-controller/ is deliberately absent: DeploymentControllerView
# carries a legitimate GET (the console render), so it is a valid post-login
# destination — stripping it would discard where the staff user was headed.
# /purge-all/ conversely IS post-only (DocumentPurgeAllView exposes no GET),
# so it belongs to the stripped set (CodeRabbit review threads on PR #627).
_POST_ONLY_NEXT_PATHS = frozenset(
    {
        "/save-settings/",
        "/save-settings",
        "/bulk-action/",
        "/bulk-action",
        "/purge-all/",
        "/purge-all",
    }
)


def sanitize_post_login_redirect(next_url: str) -> str:
    """Map or strip POST-only mutation targets in a post-login redirect.

    Round-17 F-AUT-4: LoginRequiredMixin preserves the bounced URL in
    ``next`` — including POST-only mutation endpoints. After re-login the
    browser GETs the target, Django answers 405, and the user's intended
    work vanishes behind a meaningless error page. Document mutations remap
    to their detail page (the user's actual destination); endpoint-only
    mutation paths drop to the default landing.
    """
    if not next_url:
        return next_url
    path = next_url.split("?", 1)[0]
    match = _DOC_MUTATION_NEXT_RE.match(path)
    if match:
        return f"/document/{match.group('doc_uuid')}/"
    if path in _POST_ONLY_NEXT_PATHS:
        return ""
    return next_url


class KordaLoginView(LoginView):
    """Stock ``LoginView`` plus the per-IP throttle sibling anonymous auth endpoints use."""

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if _auth_post_rate_limited(request, "login"):
            messages.error(request, RATE_LIMIT_MESSAGE)
            return self.render_to_response(self.get_context_data())
        return super().post(request, *args, **kwargs)

    def get_success_url(self) -> str:
        url = sanitize_post_login_redirect(self.get_redirect_url())
        return url or self.get_default_redirect_url()

    def get_context_data(self, **kwargs):
        # The Supabase/JS lane reads the rendered hidden ``next`` input, so
        # the same sanitization must apply at render time — otherwise the
        # OAuth lane would still land on the 405 dead end.
        context = super().get_context_data(**kwargs)
        redirect_value = context.get(self.redirect_field_name) or ""
        if redirect_value:
            context[self.redirect_field_name] = sanitize_post_login_redirect(redirect_value)
        return context


class SupabaseSessionExchangeView(View):
    # CSRF is enforced by KordaCsrfViewMiddleware in the middleware chain —
    # pinning csrf_protect here would instantiate the STOCK class, which never
    # sees the DB-configured trusted origins and 403s every legitimate exchange
    # on deployments relying on them.
    """
    Exchanges a client-side Supabase access_token for an authenticated Django session.
    Validates the token against Supabase /auth/v1/user, synchronizes the user via sync_supabase_user,
    and establishes the Django session with request.session["supabase_user_id"].
    """

    def _rate_limited(self, request) -> bool:
        """Throttle anonymous token exchanges by source IP, failing closed in production."""
        key = f"supabase_session_exchange:{get_client_ip(request)}"
        return not view_common.consume_distributed_rate_limit_slot(
            surreal_key=key, cache_key=key, max_requests=10, window_seconds=60
        )

    def post(self, request: HttpRequest) -> JsonResponse:
        from django.contrib.auth import login

        from extractor.auth import sync_supabase_user

        if self._rate_limited(request):
            return JsonResponse({"error": "Too many authentication attempts. Please wait and try again."}, status=429)

        body, parse_err = view_common.parse_json_dict_body(request)
        if parse_err is not None:
            return parse_err

        try:
            raw_access_token = body.get("access_token") if isinstance(body, dict) else None
            access_token = raw_access_token.strip() if isinstance(raw_access_token, str) else ""
            if not access_token:
                return JsonResponse({"error": "Missing access token."}, status=400)

            supabase_url = getattr(settings, "SUPABASE_URL", "").strip()
            supabase_key = getattr(settings, "SUPABASE_PUBLIC_KEY", "").strip()
            if not supabase_url or not supabase_key:
                return JsonResponse({"error": "Supabase integration not configured."}, status=503)

            user_info, fetch_err = _fetch_supabase_user_info(supabase_url, supabase_key, access_token)
            if fetch_err is not None:
                return fetch_err

            if settings.SUPABASE_CONFIRM_EMAIL_REQUIRED:
                email_confirmed = bool(user_info.get("email_confirmed_at") or user_info.get("confirmed_at"))
                if not email_confirmed:
                    return JsonResponse({"error": "Email address not verified."}, status=403)

            user = sync_supabase_user({"user": user_info}, user_info.get("email"))
            if user is None:
                # Deactivated Django account — sync_supabase_user rejects it.
                return JsonResponse({"error": AUTHENTICATION_FAILED_MESSAGE}, status=401)
            user.backend = "extractor.auth.SupabaseAuthBackend"
            login(request, user)
            # The token was validated against GoTrue moments ago: this stamp
            # starts the revalidation clock the subject middleware enforces
            # (Auth-1). Without it the first heartbeat window would measure
            # against a missing epoch and flush immediately.
            establish_session_revalidation(request, body)
            return JsonResponse({"status": "ok", "user": user.username})
        except Exception as exc:
            logger.exception("[Auth] Supabase session exchange failed: %s", exc)
            return JsonResponse({"error": AUTHENTICATION_SERVICE_UNAVAILABLE_MESSAGE}, status=500)


class SupabaseSessionRefreshView(View):
    """Revalidate the GoTrue access token for an established Django session.

    Auth-1 revocation propagation: Supabase-side bans, password resets, and
    admin sign-outs revoke the victim's refresh tokens, so a compromised or
    banned identity stops being able to produce valid access tokens within
    the GoTrue token lifetime. The client heartbeat posts its current access
    token here; a successful validation renews the session's revalidation
    stamp. The subject middleware flushes sessions whose stamp outlives the
    TTL, which bounds revocation propagation to (token lifetime + TTL)
    instead of the two-week Django session default.
    """

    def post(self, request: HttpRequest) -> JsonResponse:
        user = getattr(request, "user", None)
        if not (user and user.is_authenticated):
            return JsonResponse({"error": AUTHENTICATION_FAILED_MESSAGE}, status=401)

        session_subject = request.session.get(SUPABASE_USER_ID_SESSION_KEY)
        if not session_subject:
            return JsonResponse({"error": "Session carries no Supabase subject."}, status=403)

        # Failed validations never restamp, so without a throttle a caller
        # could hammer GoTrue with bad tokens in a tight loop. The freshness
        # short-circuit already bounds successful validation load; this bounds
        # the failure lane. Per-user since the endpoint is authenticated.
        rl_key = f"supabase_session_refresh:{view_common.get_request_actor_id(request)}"
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=rl_key, cache_key=rl_key, max_requests=30, window_seconds=60
        ):
            return JsonResponse({"error": "Too many revalidation attempts. Please wait and try again."}, status=429)

        # Freshness short-circuit: a session validated within the floor needs
        # no GoTrue call. This is the load-shaping invariant — heartbeats are
        # cheap no-ops in the common case and the provider sees at most one
        # validation per session per floor window.
        now = time.time()
        validated_at = request.session.get(SUPABASE_VALIDATED_AT_SESSION_KEY)
        shortcircuit = getattr(settings, "SUPABASE_SESSION_REFRESH_SHORTCIRCUIT_SECONDS", 900)
        if isinstance(validated_at, (int, float)) and (now - validated_at) < shortcircuit:
            return JsonResponse({"status": "ok", "revalidated": False})

        return self._validate_and_restamp(request, session_subject, now)

    def _validate_and_restamp(self, request: HttpRequest, session_subject: str, now: float) -> JsonResponse:
        """Renew the session's GoTrue token server-side and restamp the epoch.

        The renewal credential is the refresh token captured at login and
        held in the DB-backed session — never anything browser-held, because
        the SDK-local session is deliberately wiped at login (CodeRabbit on
        #611: client-token validation left OAuth logins no renewal pipeline
        at all). GoTrue rotates the token on success; a ban/revocation
        rejects it, no restamp happens, and the middleware TTL is the
        propagation bound.
        """
        refresh_token = request.session.get(SUPABASE_REFRESH_TOKEN_SESSION_KEY)
        if not (isinstance(refresh_token, str) and refresh_token):
            # Legacy sessions predate the capture; they cannot renew and die
            # at the TTL exactly as pre-feature sessions did — no regression.
            return JsonResponse({"error": "Session carries no renewal credential."}, status=403)

        supabase_url = getattr(settings, "SUPABASE_URL", "").strip()
        supabase_key = getattr(settings, "SUPABASE_PUBLIC_KEY", "").strip()
        if not supabase_url or not supabase_key:
            return JsonResponse({"error": "Supabase integration not configured."}, status=503)

        try:
            grant_data, grant_err = _refresh_supabase_token(supabase_url, supabase_key, refresh_token)
        except Exception as exc:
            logger.warning("[Auth] Session refresh transport failure: %s", exc)
            return JsonResponse({"error": AUTHENTICATION_SERVICE_UNAVAILABLE_MESSAGE}, status=503)
        if grant_err is not None:
            return grant_err

        # Identity coherence: the renewed identity must be the session's own
        # subject. A mismatched grant proves nothing about this session's
        # revocation state.
        grant_user = grant_data.get("user", {}) if isinstance(grant_data, dict) else {}
        token_subject = str(grant_user.get("id") or "")
        if not token_subject or token_subject != str(session_subject):
            logger.warning("[Auth] Session refresh renewed a mismatched subject.")
            return JsonResponse({"error": AUTHENTICATION_FAILED_MESSAGE}, status=401)

        # Rotate: GoTrue issues a fresh refresh token per renewal and the old
        # one dies with this response. Persisting the successor is what lets
        # the next beat renew; a rotation race between concurrent tabs is
        # convergent because the short-circuit floor makes overlap rare and
        # the next successful beat re-establishes the chain.
        rotated = grant_data.get("refresh_token")
        if isinstance(rotated, str) and rotated:
            request.session[SUPABASE_REFRESH_TOKEN_SESSION_KEY] = rotated
        request.session[SUPABASE_VALIDATED_AT_SESSION_KEY] = now
        return JsonResponse({"status": "ok", "revalidated": True})
