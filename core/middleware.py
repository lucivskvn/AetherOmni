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

"""Django middleware: Supabase session binding, CSRF origin hydration, CSP, and auth gates."""

from __future__ import annotations

import contextvars
import ipaddress
import logging
import time
import urllib.parse
from collections import defaultdict
from collections.abc import Callable
from typing import Any, cast

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.core.exceptions import DisallowedHost
from django.http import HttpRequest, HttpResponse
from django.http.request import split_domain_port, validate_host
from django.middleware.csrf import CsrfViewMiddleware
from django.urls import reverse

from core.public_routes import (
    HEALTHCHECK_PATH,
    PASSWORD_CHANGE_EXEMPT_URL_NAMES,
    PUBLIC_EXACT_PATHS,
    PUBLIC_PATH_PREFIXES,
    PUBLIC_SESSION_REPAIR_URL_NAMES,
)
from core.session_keys import SUPABASE_USER_ID_SESSION_KEY, SUPABASE_VALIDATED_AT_SESSION_KEY
from core.url_security import is_shared_service_wildcard

logger = logging.getLogger(__name__)

# Seeded first-login credential sentinel; the password-change gate compares
# against this single definition so the default cannot drift between checks.
DEFAULT_ADMIN_PASSWORD = "admin"  # noqa: S105  # nosec B105 -- seeded first-login sentinel, not a credential


def _resolve_exempt_url_paths(url_names) -> list[str]:
    """Resolve exempt URL names to concrete request paths.

    Names that fail to resolve (e.g. a route not registered in this URLconf)
    are skipped so one missing route cannot break the gate for the rest.
    """
    from django.urls import NoReverseMatch, reverse

    paths = []
    for name in url_names:
        try:
            paths.append(reverse(name))
        except NoReverseMatch as exc:
            logger.debug("[Middleware] Could not resolve exempt URL name '%s': %s", name, exc)
    return paths


def _is_public_or_exempt_path(path: str, resolved_exempt_paths: list[str]) -> bool:
    """True when path matches a resolved exempt path or the shared public allowlist."""
    return path in resolved_exempt_paths or path.startswith(PUBLIC_PATH_PREFIXES) or path in PUBLIC_EXACT_PATHS


# Per-request CSRF trusted-origin extras stashed by
# DynamicCsrfTrustedOriginsMiddleware and consumed by KordaCsrfViewMiddleware.
# A ContextVar keeps the extras scoped to the in-flight request on the current
# thread without mutating django.conf.settings or sharing state on the
# middleware instance across concurrent requests.
_EXTRA_TRUSTED_ORIGINS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "korda_csrf_extra_trusted_origins", default=()
)


def _has_loopback_referer(request) -> bool:
    """True when the Referer header targets a loopback host.

    Used only for the DEBUG-mode CSRF referer-scheme bypass: local
    development behind SSL-terminating proxies reaches Django over plain
    HTTP, which Django's secure-request referer check would reject.
    """
    referer = request.META.get("HTTP_REFERER")
    if not referer:
        return False
    try:
        host = urllib.parse.urlsplit(referer).hostname
    except (ValueError, TypeError, AttributeError) as val_err:
        logger.debug("[CSRF Middleware] Could not split referer URL '%s': %s", referer, val_err)
        return False
    return bool(host) and host.strip("[]").lower() in ("localhost", "127.0.0.1", "::1")


class TrustedProxyForwardedHeadersMiddleware:
    """Strip X-Forwarded-Host/X-Forwarded-Proto when the direct peer is not a trusted proxy.

    USE_X_FORWARDED_HOST and SECURE_PROXY_SSL_HEADER honor those headers from
    ANY peer — unlike X-Forwarded-For, which get_client_ip already gates on
    TRUSTED_PROXY_CIDRS. A direct client could otherwise forge the request's
    host and scheme for absolute-URL generation, the SSL-redirect decision,
    and secure-cookie handling. Reuses the same CIDR parsing as the XFF gate;
    behind Cloud Run the Google frontend (169.254.0.0/16 in production) is the
    trusted writer, so anything arriving from another peer is spoofed input.
    A missing/unparseable REMOTE_ADDR or an empty CIDR set fails closed and
    strips — Django then falls back to the direct Host header, which is the
    correct posture for a non-proxy peer.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from extractor.request_utils import _configured_proxy_networks, is_ip_in_networks

        remote_addr = str(request.META.get("REMOTE_ADDR", "")).strip()
        if not is_ip_in_networks(remote_addr, _configured_proxy_networks()):
            request.META.pop("HTTP_X_FORWARDED_HOST", None)
            request.META.pop("HTTP_X_FORWARDED_PROTO", None)
            # USE_X_FORWARDED_PORT is enabled for the proxy chain, so the port
            # header must be stripped from untrusted peers exactly like its
            # siblings — otherwise a direct client can spoof ports into
            # absolute URLs and the CSRF referer host:port construction
            # (audit round 13, auth lens).
            request.META.pop("HTTP_X_FORWARDED_PORT", None)
        return self.get_response(request)


class KordaCsrfViewMiddleware(CsrfViewMiddleware):
    """CsrfViewMiddleware with request-scoped trusted-origin hydration.

    DynamicCsrfTrustedOriginsMiddleware stashes DB-configured, DEBUG host,
    and safe header origins on ``request._korda_csrf_trusted_origins``; this
    subclass folds them into Django's origin checks for that request only, so
    ``settings.CSRF_TRUSTED_ORIGINS`` stays read-only and concurrent requests
    cannot race on shared settings lists. Referenced from settings.MIDDLEWARE
    instead of patching CsrfViewMiddleware at import time.
    """

    def _trusted_origins(self) -> list[str]:
        return [*settings.CSRF_TRUSTED_ORIGINS, *_EXTRA_TRUSTED_ORIGINS.get()]

    @property
    def csrf_trusted_origins_hosts(self) -> list[str]:
        return [urllib.parse.urlsplit(origin).netloc.lstrip("*") for origin in self._trusted_origins()]

    @property
    def allowed_origins_exact(self) -> set[str]:
        return {origin for origin in self._trusted_origins() if "*" not in origin}

    @property
    def allowed_origin_subdomains(self) -> defaultdict[str, list[str]]:
        """Allowed schemes to netlocs whose subdomains are trusted (Django parity)."""
        allowed_origin_subdomains = defaultdict(list)
        for parsed in (urllib.parse.urlsplit(origin) for origin in self._trusted_origins() if "*" in origin):
            allowed_origin_subdomains[parsed.scheme].append(parsed.netloc.lstrip("*"))
        return allowed_origin_subdomains

    def process_view(
        self,
        request: HttpRequest,
        callback: Callable[..., Any],
        callback_args: tuple[Any, ...],
        callback_kwargs: dict[str, Any],
    ) -> HttpResponse | None:
        token = _EXTRA_TRUSTED_ORIGINS.set(tuple(getattr(request, "_korda_csrf_trusted_origins", ())))
        try:
            # Bypass the HTTPS referer check for loopback referers in DEBUG
            # mode only; production keeps the scheme check enforced.
            if settings.DEBUG and _has_loopback_referer(request):
                orig_is_secure = request.is_secure
                request.is_secure = lambda: False
                try:
                    return super().process_view(request, callback, callback_args, callback_kwargs)
                finally:
                    request.is_secure = orig_is_secure
            return super().process_view(request, callback, callback_args, callback_kwargs)
        finally:
            _EXTRA_TRUSTED_ORIGINS.reset(token)


def _is_valid_db_origin(origin: str) -> bool:
    """Match SaveSettingsView's bare-HTTPS-origin contract for persisted origins.

    Existing database rows may predate that write-side validation, so the
    middleware must enforce it at consumption time instead of letting legacy
    plaintext or malformed entries weaken production CSRF transport security.
    """
    parsed = urllib.parse.urlparse(origin)
    return bool(
        parsed.scheme == "https"
        and parsed.netloc
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
        and not parsed.path
    )


def _parse_db_origins(db_origins) -> tuple[str, ...]:
    if not db_origins:
        return ()
    parsed = []
    for line in db_origins.splitlines():
        for origin in line.split(","):
            clean_origin = origin.strip()
            if not clean_origin:
                continue
            # Persisted rows may predate write-side validation or be seeded
            # out-of-band; a wildcard over a registerable shared-service
            # suffix (*.cloudflareaccess.com, *.run.app) would trust every
            # tenant of that platform, so it is ignored like other invalid
            # entries even though it is a well-formed HTTPS origin.
            if is_shared_service_wildcard(clean_origin):
                logger.warning("[Middleware] Ignoring shared-service wildcard DB-derived CSRF origin.")
                continue
            if _is_valid_db_origin(clean_origin):
                parsed.append(clean_origin)
            else:
                logger.warning("[Middleware] Ignoring invalid or insecure DB-derived CSRF origin.")
    return tuple(parsed)


def _is_loopback_origin(origin_str: str) -> bool:
    if not origin_str:
        return False
    clean = origin_str.strip().lower()
    if clean in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        url = clean if "://" in clean else f"https://{clean}"
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").strip("[]").lower()
        return host in ("localhost", "127.0.0.1", "::1")
    except Exception:
        return False


def _extract_host_from_origin(origin: str) -> str | None:
    try:
        url = origin if "://" in origin else f"https://{origin}"
        parsed = urllib.parse.urlparse(url)
        # parsed.hostname strips userinfo, port, and IPv6 brackets — netloc
        # can carry "user:pass@host" material that must never reach logs or
        # ALLOWED_HOSTS (CodeQL py/clear-text-logging-sensitive-data).
        host = (parsed.hostname or "").lower()
        if host.startswith("*."):
            # Django ALLOWED_HOSTS uses leading dot (.example.com) for wildcard subdomains
            host = host[1:]
        return host or None
    except Exception:
        logger.debug("[Middleware] Could not parse host from origin")
        return None


# A leading dot is valid: wildcard DB origins ("https://*.example.com") are
# normalized to ".example.com" by _extract_host_from_origin, which is exactly
# the ALLOWED_HOSTS wildcard form (AUD-426).
def _is_ascii_host_alnum(char: str) -> bool:
    return "a" <= char <= "z" or "0" <= char <= "9"


def _is_safe_db_host(host: str) -> bool:
    """Reject wildcard/malformed hosts derived from DB-stored CSRF origins."""

    host = host.lower()
    if not host or len(host) > 253 or any(char.isspace() for char in host):
        return False

    if host.startswith("["):
        if not host.endswith("]"):
            return False
        try:
            ipaddress.ip_address(host[1:-1])
        except ValueError:
            return False
        return True

    if ":" in host:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return False
        return True

    dns_name = host[1:] if host.startswith(".") else host
    if not dns_name:
        return False
    labels = dns_name.split(".")
    return all(
        0 < len(label) <= 63
        and _is_ascii_host_alnum(label[0])
        and _is_ascii_host_alnum(label[-1])
        and all(_is_ascii_host_alnum(char) or char == "-" for char in label)
        for label in labels
    )


def _load_db_origins_tuple() -> tuple[str, ...]:
    try:
        from extractor.models import SystemSettings

        settings_obj = SystemSettings.get_or_create_settings()
        return _parse_db_origins(settings_obj.csrf_trusted_origins)
    except Exception as db_err:
        # Round-20 MIDW-F4: best-effort hydration must fail closed to () for
        # ANY failure class — the fixed tuple missed CancelledError (transport
        # future cancelled mid-loop) and ImproperlyConfigured, which turned a
        # degraded-extras situation into a 500 on every request. The template
        # context processor already demonstrates this shape.
        logger.debug("[Middleware] Could not load CSRF trusted origins from DB: %s", db_err)
        return ()


# sha256 over the exact bytes of the pre-paint theme bootstrap in
# extractor/templates/extractor/base.html — the one deliberate permanent inline
# script (it must execute before first paint to prevent a theme flash, which is
# incompatible with deferred static loading). scripts/checks/verify_templates_and_assets.py
# recomputes the digest from the template source and fails the gate when they
# drift, so a whitespace edit can never silently disable the theme bootstrap.
PRE_PAINT_THEME_SCRIPT_HASH = "sha256-igEXGOhxaJucsWsshP2JZAZrHLgeNg7DfJcjN2dQ0c0="
# Lucide, Chart.js, and supabase-js are vendored into static/vendor/ (byte-verified
# against their former SRI hashes) and load same-origin: public CDN host-sources
# must never appear in script-src because unpkg/jsdelivr serve arbitrary
# attacker-published npm packages, which would defeat strict-CSP against any
# HTML-injection primitive. challenges.cloudflare.com remains because the
# Turnstile loader is inherently vendor-hosted and cannot be self-hosted.
_THIRD_PARTY_SCRIPT_ORIGINS = "https://challenges.cloudflare.com"


def build_content_security_policy(supabase_url: str = "", *, debug: bool = False) -> str:
    """Build the application CSP around the authenticated third-party surfaces.

    Template inline JS is fully extracted into static modules except the
    pre-paint theme bootstrap, so script-src is strict: same-origin plus the
    hashed bootstrap block and the enumerated third-party origins. Style
    elements are fully extracted into static stylesheets and all fonts are
    vendored same-origin (no third-party font hosts), so CSP3 browsers enforce
    style-src-elem strictly same-origin-only; inline style attributes are
    fully migrated to classes and
    extracted rules, so style-src-attr is 'none' — the strictest possible
    posture. JavaScript style manipulation uses property-level CSSOM
    (el.style.x = ...), which the CSP3 spec explicitly does not block;
    cssText/setAttribute('style') assignments are forbidden by contract
    and enforced by the template/asset checker. The
    unsplit style-src fallback keeps legacy browsers on the previous
    behavior — no regression, no improvement — because CSP3 ignores
    style-src entirely once either split directive is present. The policy
    blocks plugins, foreign framing, form reposting, and unexpected script
    origins while explicitly scoping Supabase realtime and Cloudflare
    Turnstile. Violations are telemetered: report-to (Reporting API v1,
    preferred by modern browsers) and report-uri (universal fallback) both
    target the same-origin ingestion endpoint, which strips query strings,
    filters browser-extension noise, rate limits per source IP, and logs
    structured warnings for operator visibility.
    """
    connect_sources = ["'self'", "https://challenges.cloudflare.com"]
    parsed_supabase = urllib.parse.urlsplit(supabase_url.strip()) if supabase_url else None
    if parsed_supabase and parsed_supabase.scheme in {"http", "https"} and parsed_supabase.netloc:
        supabase_origin = urllib.parse.urlunsplit((parsed_supabase.scheme, parsed_supabase.netloc, "", "", ""))
        connect_sources.append(supabase_origin)
        if parsed_supabase.scheme == "https":
            connect_sources.append("wss://" + parsed_supabase.netloc)
    directives = [
        "default-src 'self'",
        "script-src 'self' '" + PRE_PAINT_THEME_SCRIPT_HASH + "' " + _THIRD_PARTY_SCRIPT_ORIGINS,
        "style-src 'self' 'unsafe-inline'",
        "style-src-elem 'self'",
        "style-src-attr 'none'",
        "font-src 'self'",
        # img/media carry no cross-origin network scheme: nothing in the
        # application embeds remote media (sanitizer strips img tags; signed
        # GCS URLs are navigation links, which CSP does not govern), so an
        # https: wildcard would only serve injected markup as a data-
        # exfiltration channel. data:/blob: are non-network and cannot leak.
        "img-src 'self' data: blob:",
        "media-src 'self' blob:",
        "connect-src " + " ".join(dict.fromkeys(connect_sources)),
        "frame-src https://challenges.cloudflare.com",
        "worker-src 'self' blob:",
        "manifest-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "report-uri /csp-report/",
        "report-to csp-endpoint",
    ]
    if not debug:
        directives.append("upgrade-insecure-requests")
    return "; ".join(directives)


class ContentSecurityPolicyMiddleware:
    """Attach a baseline Content-Security-Policy to every application response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.headers.setdefault(
            "Content-Security-Policy",
            build_content_security_policy(settings.SUPABASE_URL, debug=settings.DEBUG),
        )
        # Reporting API v1 endpoint group referenced by the report-to directive;
        # report-uri remains as the fallback for browsers without Reporting API support.
        response.headers.setdefault("Reporting-Endpoints", 'csp-endpoint="/csp-report/"')
        # Browser-feature least privilege: nothing in the application uses
        # sensors or capture devices, and scoped-down permissions cannot be
        # re-granted to injected or third-party frames.
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        )
        # Cross-window isolation: OAuth and recovery flows are full-page
        # redirects (never popups), so no legitimate window.opener or popup
        # reference exists to preserve — a same-origin policy severes the
        # reverse-tabnabbing surface at the browser level.
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        return response


class DynamicCsrfTrustedOriginsMiddleware:
    """
    Computes per-request CSRF trusted-origin extras without mutating
    django.conf.settings.

    DB-configured origins (SystemSettings.csrf_trusted_origins, HTTPS-only,
    60s cache) are always trusted; in DEBUG the request's own host origin is
    trusted for tunnels/dev servers, and safe Origin/Referer headers are
    trusted only in DEBUG or for loopback request hosts. Extras are stashed
    on the request for KordaCsrfViewMiddleware; DB-derived hosts are admitted
    through a per-request get_host fallback so settings lists stay read-only.
    """

    _DB_CACHE_TTL_SECONDS = 60.0

    def __init__(self, get_response):
        self.get_response = get_response
        self._db_origins_loaded = False
        self._last_query_time = 0.0
        self._cached_db_origins: tuple[str, ...] = ()
        self._db_allowed_hosts: frozenset[str] = frozenset()

    def __call__(self, request):
        # Liveness must not depend on the settings backend: a database outage
        # should make application pages fail closed, not make Cloud Run kill a
        # serving process. The health endpoint is read-only and performs no
        # CSRF-sensitive work, so it bypasses dynamic origin hydration.
        if request.path == HEALTHCHECK_PATH:
            return self.get_response(request)

        self._refresh_db_cache()
        self._wrap_get_host_for_db_hosts(request)

        extras = list(self._cached_db_origins)
        # Trust the host origin (derived from the current request Host header)
        # only in DEBUG mode to support local tunnels/dev servers.
        # Enforcing static/configured origins in production prevents CSRF bypass.
        if settings.DEBUG:
            self._collect_host_origin(request, extras)
        self._collect_header_origins(request, extras)

        request._korda_csrf_trusted_origins = tuple(extras)
        return self.get_response(request)

    def _refresh_db_cache(self) -> None:
        """Reload DB-configured origins at most once per TTL (eventual consistency)."""
        now = time.time()
        if self._db_origins_loaded and now - self._last_query_time < self._DB_CACHE_TTL_SECONDS:
            return
        origins = _load_db_origins_tuple()
        hosts: set[str] = set()
        for origin in origins:
            origin_host = _extract_host_from_origin(origin)
            if origin_host and _is_safe_db_host(origin_host):
                hosts.add(origin_host)
            elif origin_host:
                logger.warning("[Middleware] Ignoring unsafe DB-derived host: %r", origin_host)
        # Publish hosts before origins so a concurrent reader never sees a
        # trusted origin whose host is not yet admitted.
        self._db_allowed_hosts = frozenset(hosts)
        self._cached_db_origins = origins
        self._db_origins_loaded = True
        self._last_query_time = now

    def _wrap_get_host_for_db_hosts(self, request) -> None:
        """Admit DB-derived origin hosts via a per-request get_host fallback.

        settings.ALLOWED_HOSTS stays read-only; only requests whose Host
        header fails static validation pay the augmented re-check.
        """
        if not self._db_allowed_hosts:
            return
        raw_get_host = request.get_host
        db_hosts = self._db_allowed_hosts

        def _get_host_with_db_hosts() -> str:
            try:
                return cast(str, raw_get_host())
            except DisallowedHost:
                allowed_hosts = list(settings.ALLOWED_HOSTS)
                if settings.DEBUG and not allowed_hosts:
                    allowed_hosts = [".localhost", "127.0.0.1", "[::1]"]
                allowed_hosts.extend(host for host in db_hosts if host not in allowed_hosts)
                host = request._get_raw_host()
                domain, _port = split_domain_port(host)
                if domain and validate_host(domain, allowed_hosts):
                    return cast(str, host)
                raise

        request.get_host = _get_host_with_db_hosts

    @staticmethod
    def _collect_host_origin(request, extras: list[str]) -> None:
        host = request.get_host()
        for scheme in ("http", "https"):
            host_origin = f"{scheme}://{host}"
            if (
                not is_shared_service_wildcard(host_origin)
                and host_origin not in settings.CSRF_TRUSTED_ORIGINS
                and host_origin not in extras
            ):
                extras.append(host_origin)

    @staticmethod
    def _collect_origin_if_safe(origin, extras: list[str]) -> None:
        if (
            origin
            and not is_shared_service_wildcard(origin)
            and (settings.DEBUG or _is_loopback_origin(origin))
            and origin not in settings.CSRF_TRUSTED_ORIGINS
            and origin not in extras
        ):
            extras.append(origin)

    def _request_host_is_loopback(self, request) -> bool:
        try:
            return _is_loopback_origin(request.get_host())
        except Exception:
            return False

    def _collect_header_origins(self, request, extras: list[str]) -> None:
        # Header-derived origins are trusted only in DEBUG mode or when the
        # request itself targets a loopback host. Otherwise remote clients
        # could grow the trusted set with arbitrary loopback origin strings.
        if not settings.DEBUG and not self._request_host_is_loopback(request):
            return
        self._collect_origin_if_safe(request.META.get("HTTP_ORIGIN"), extras)

        referer = request.META.get("HTTP_REFERER")
        if referer:
            try:
                parsed = urllib.parse.urlparse(referer)
                if parsed.scheme and parsed.netloc:
                    self._collect_origin_if_safe(f"{parsed.scheme}://{parsed.netloc}", extras)
            except (ValueError, AttributeError) as parse_err:
                logger.debug("[Middleware] Could not parse referer header for CSRF trust: %s", parse_err)


class SupabaseSubjectSessionMiddleware:
    """Invalidate production Django sessions that lack the durable Supabase subject."""

    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _repair_or_public_path(path: str) -> bool:
        return _is_public_or_exempt_path(path, _resolve_exempt_url_paths(PUBLIC_SESSION_REPAIR_URL_NAMES))

    def _flush_reason(self, request) -> str | None:
        """Why this authenticated session must die, or None when it survives."""
        if not request.session.get(SUPABASE_USER_ID_SESSION_KEY):
            # A production Django session without the Supabase subject cannot
            # safely establish tenant ownership.
            return "Dropping authenticated session missing supabase_user_id."
        # Revalidation enforcement (audit round 14, Auth-1): a production
        # session must revalidate its GoTrue token through the heartbeat
        # within the TTL. Supabase-side revocation (ban, password reset,
        # admin sign-out) dries up the victim's token pipeline, so the stamp
        # goes stale and the session dies here — closing the two-week window
        # where revocation never propagated. The refresh endpoint itself is
        # exempt: it is the revival path, and a valid fresh token presented
        # there is itself proof of non-revocation.
        if request.path == reverse("supabase_session_refresh"):
            return None
        import time as _time

        ttl = getattr(settings, "SUPABASE_SESSION_REVALIDATION_TTL_SECONDS", 5400)
        validated_at = request.session.get(SUPABASE_VALIDATED_AT_SESSION_KEY)
        if isinstance(validated_at, (int, float)) and (_time.time() - validated_at) <= ttl:
            return None
        return "Flushing session whose Supabase revalidation expired."

    def __call__(self, request):
        from extractor.surreal.surreal_offline_store import is_offline

        if is_offline():
            return self.get_response(request)

        user = getattr(request, "user", None)
        if not (user and user.is_authenticated) and request.session.get(SESSION_KEY):
            # The session claims a user that no longer resolves as active —
            # ModelBackend.get_user returns None for deactivated and deleted
            # accounts, so AuthenticationMiddleware already refuses them
            # authenticated access per-request. The inert session row still
            # survives intact with its Supabase subject, though, and would
            # silently spring back to life on reactivation (operator unban or
            # mistake) — including copies an attacker may have exfiltrated
            # before the ban. Flush the debris; the request then proceeds
            # anonymously and each view applies its own auth enforcement.
            logger.warning("[Auth] Flushing session whose stored user no longer resolves as active.")
            from django.contrib.auth import logout

            logout(request)
            return self.get_response(request)

        if not (user and user.is_authenticated):
            return self.get_response(request)

        flush_reason = self._flush_reason(request)
        if flush_reason is None:
            return self.get_response(request)
        logger.warning("[Auth] %s", flush_reason)
        from django.contrib.auth import logout

        logout(request)
        path = request.path
        if self._repair_or_public_path(path):
            return self.get_response(request)
        # Presence-based, not value-equality: spend-gated lanes mark with the
        # lane-specific value 'fetch' (view_rag requires exactly that), so an
        # equality check against XMLHttpRequest misroutes the very lanes the
        # marker exists for — browsers never set this header on navigation.
        xhr_flagged = bool(request.headers.get("X-Requested-With")) or "application/json" in (
            request.headers.get("Accept") or ""
        )
        if path.startswith("/api/") or xhr_flagged:
            # Round-17 F-AUT-5: fetch lanes outside /api/ (the document
            # mutation family) carry the same XHR markers the ForcePassword
            # sibling already honors — a redirect into login HTML is
            # indistinguishable from success for those consumers, while a
            # JSON 401 is machine-readable truth.
            from django.http import JsonResponse

            return JsonResponse({"error": "Authentication session expired. Please sign in again."}, status=401)
        from django.contrib.auth.views import redirect_to_login

        # Preserve the return destination exactly as LoginRequiredMixin
        # would — a bare redirect("login") silently dropped it, so a GET
        # page-load flush lost where the user was heading.
        return redirect_to_login(request.get_full_path())


def _revalidate_default_password_flag(request) -> None:
    """TTL-bound revalidation of the cached default-password session flag.

    Write-once caching let a Supabase-side reset back to the sentinel slip the
    gate for the whole session, and kept externally-reset users redirected
    until they happened to visit the change-done path. check_password is a
    deliberate KDF (~100ms), so windows are asymmetric: gate-active sessions
    revalidate quickly (they are mostly redirected anyway, so request volume
    is tiny); clear sessions revalidate hourly — the bypass window shrinks
    from the whole session to one hour at ~2 KDF invocations per active hour.
    """
    import time as _time

    now = int(_time.time())
    cached = request.session.get("is_default_password") is True
    raw_checked = request.session.get("is_default_password_checked_at")
    # isinstance narrowing instead of a float()/int() typecast: a blind numeric
    # cast of session data is a NaN-injection vector (semgrep
    # python.django.security.nan-injection). The narrowing stays correct
    # regardless of session backend — stored values are only as trustworthy as
    # every write path that produced them.
    checked_at = raw_checked if isinstance(raw_checked, int) and not isinstance(raw_checked, bool) else 0
    ttl = 300 if cached else 3600
    if now - checked_at > ttl:
        request.session["is_default_password"] = request.user.check_password(DEFAULT_ADMIN_PASSWORD)
        request.session["is_default_password_checked_at"] = now


class SentryUserScopeMiddleware:
    """Attach the opaque tenant UUID to the request's Sentry scope (T8-OBS1).

    Runs after authentication/session repair so the resolved actor identity is
    final; unauthenticated requests no-op inside the enrichment helper. Only
    the UUID is attached — never email, username, or IP (PII minimization).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            from core.sentry_scope import enrich_sentry_user_scope
            from extractor.views.view_authz import get_request_actor_id

            enrich_sentry_user_scope(get_request_actor_id(request))
        return self.get_response(request)


class ForcePasswordChangeMiddleware:
    """
    Forces any logged-in user with the default password 'admin' to change their password
    before they can access any other page (except password change, password change done, logout, and static files).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def _is_allowed_path(self, path):
        return _is_public_or_exempt_path(path, _resolve_exempt_url_paths(PASSWORD_CHANGE_EXEMPT_URL_NAMES))

    def __call__(self, request):
        if not getattr(request, "session", None) or not request.user.is_authenticated:
            return self.get_response(request)

        path = request.path
        if not self._is_allowed_path(path):
            _revalidate_default_password_flag(request)

            if request.session.get("is_default_password"):
                from extractor.utils import HEADER_X_REQUESTED_WITH

                if (
                    # Presence-based: see the session-flush sibling — lane
                    # markers carry lane-specific values, so equality against
                    # one value misroutes scripted requests into redirects.
                    request.headers.get(HEADER_X_REQUESTED_WITH)
                    or request.headers.get("accept", "").startswith("application/json")
                    or path.startswith("/api/")
                ):
                    from django.http import JsonResponse

                    return JsonResponse({"error": "Default password change required."}, status=403)
                from django.shortcuts import redirect

                return redirect("password_change")

        try:
            from django.urls import NoReverseMatch, reverse

            from extractor.utils import ROUTE_PW_CHANGE_DONE

            if path == reverse(ROUTE_PW_CHANGE_DONE):
                # Re-verify the password to prevent bypassing the change
                # by resetting back to the default 'admin' password.
                still_default = request.user.check_password(DEFAULT_ADMIN_PASSWORD)
                request.session["is_default_password"] = still_default
                if still_default:
                    # User reset their password back to 'admin' — redirect again!
                    return redirect("password_change")
        except (NoReverseMatch, AttributeError) as rev_err:
            logger.debug("[Middleware] Could not resolve identity reset finished URL: %s", rev_err)

        return self.get_response(request)
