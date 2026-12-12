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


import ipaddress
import logging
import urllib.parse

from django.conf import settings
from django.db import DatabaseError
from django.middleware.csrf import CsrfViewMiddleware
from django.utils.functional import cached_property

from core.settings import is_shared_service_wildcard

logger = logging.getLogger(__name__)

HEALTHCHECK_PATH = "/healthz"

# Patch CsrfViewMiddleware to make its cached properties dynamic.
# This is necessary because settings.CSRF_TRUSTED_ORIGINS can be modified dynamically
# by DynamicCsrfTrustedOriginsMiddleware, but CsrfViewMiddleware caches
# 'csrf_trusted_origins_hosts', 'allowed_origins_exact', and 'allowed_origin_subdomains'
# on the first request, ignoring any future dynamic updates.
for prop_name in ["csrf_trusted_origins_hosts", "allowed_origins_exact", "allowed_origin_subdomains"]:
    prop = getattr(CsrfViewMiddleware, prop_name, None)
    if prop and isinstance(prop, cached_property):
        setattr(CsrfViewMiddleware, prop_name, property(prop.func))


# Monkeypatch CsrfViewMiddleware.process_view to allow insecure HTTP referrers
# for local loopback connections (e.g. localhost:8080) when running behind SSL proxies.
# Django's CsrfViewMiddleware enforces a strict referer.scheme == "https" check
# for secure requests, causing 403 errors when local developers access the app over HTTP.
_orig_process_view = CsrfViewMiddleware.process_view


def _patched_process_view(self, request, callback, callback_args, callback_kwargs):
    referer = request.META.get("HTTP_REFERER")
    is_loopback_referer = False
    if referer:
        try:
            parsed = urllib.parse.urlsplit(referer)
            host = parsed.hostname
            if host:
                host = host.strip("[]").lower()
                if host in ("localhost", "127.0.0.1", "::1"):
                    is_loopback_referer = True
        except (ValueError, TypeError, AttributeError) as val_err:
            logger.debug("[CSRF Middleware] Could not split referer URL '%s': %s", referer, val_err)
            is_loopback_referer = False

    # Only bypass the HTTPS referer check for loopback referers in DEBUG mode.
    # In production the referer scheme check must stay enforced: the bypass
    # exists for local development behind SSL-terminating proxies.
    if settings.DEBUG and is_loopback_referer:
        orig_is_secure = request.is_secure
        request.is_secure = lambda: False
        try:
            return _orig_process_view(self, request, callback, callback_args, callback_kwargs)
        finally:
            request.is_secure = orig_is_secure
    else:
        return _orig_process_view(self, request, callback, callback_args, callback_kwargs)


CsrfViewMiddleware.process_view = _patched_process_view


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
    except (AttributeError, DatabaseError, RuntimeError, ValueError) as db_err:
        logger.debug("[Middleware] Could not load CSRF trusted origins from DB: %s", db_err)
        return ()


def build_content_security_policy(supabase_url: str = "", *, debug: bool = False) -> str:
    """Build the application CSP around the authenticated third-party surfaces.

    The current UI still uses inline bootstrapping and inline event handlers, so
    script/style execution cannot yet be nonce-strict. This policy nevertheless
    blocks plugins, foreign framing, form reposting, and unexpected script
    origins while explicitly scoping Supabase realtime and Cloudflare Turnstile.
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
        "script-src 'self' 'unsafe-inline' https://unpkg.com https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://challenges.cloudflare.com",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' https://fonts.gstatic.com data:",
        "img-src 'self' data: blob: https:",
        "media-src 'self' blob: https:",
        "connect-src " + " ".join(dict.fromkeys(connect_sources)),
        "frame-src https://challenges.cloudflare.com",
        "worker-src 'self' blob:",
        "manifest-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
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
        return response


class DynamicCsrfTrustedOriginsMiddleware:
    """
    Dynamically registers the request's origin and referer in CSRF_TRUSTED_ORIGINS
    during local development or proxy access to allow seamless access behind tunnels
    and custom proxy domains without manual configuration.
    """

    _base_origins = None
    _base_allowed_hosts = None
    _db_allowed_hosts: set = set()
    _db_origins_loaded: bool = False
    _last_query_time: float = 0.0
    _cached_db_origins: tuple[str, ...] = ()

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Liveness must not depend on the settings backend: a database outage
        # should make application pages fail closed, not make Cloud Run kill a
        # serving process. The health endpoint is read-only and performs no
        # CSRF-sensitive work, so it bypasses dynamic origin hydration.
        if request.path == HEALTHCHECK_PATH:
            return self.get_response(request)

        # 1. Capture base static origins from settings if not already cached
        if DynamicCsrfTrustedOriginsMiddleware._base_origins is None:
            DynamicCsrfTrustedOriginsMiddleware._base_origins = list(settings.CSRF_TRUSTED_ORIGINS)
        if DynamicCsrfTrustedOriginsMiddleware._base_allowed_hosts is None:
            DynamicCsrfTrustedOriginsMiddleware._base_allowed_hosts = list(settings.ALLOWED_HOSTS)

        # 2. Reset the trusted origins to the base configuration to prevent stale whitelist buildup
        settings.CSRF_TRUSTED_ORIGINS = list(DynamicCsrfTrustedOriginsMiddleware._base_origins)

        # 3. Load and append current database-configured origins BEFORE any
        # get_host() call: host validation must already see DB-derived hosts,
        # and the 60s cache makes reloads cheap.
        self._trust_database_origins()

        # 4. Trust the host origin (derived from the current request Host header)
        # only in DEBUG mode to support local tunnels/dev servers.
        # Enforcing static/configured origins in production prevents CSRF bypass.
        if settings.DEBUG:
            self._trust_host_origin(request)

        # 5. Trust headers if DEBUG is enabled, or if they point to a local loopback interface
        self._trust_header_origins_if_safe(request)

        return self.get_response(request)

    def _trust_database_origins(self):
        """Load CSRF trusted origins and sync allowed hosts from the database with eventual consistency (60s cache)."""
        import time

        now = time.time()
        should_reload = not DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded or (
            now - DynamicCsrfTrustedOriginsMiddleware._last_query_time >= 60
        )
        if should_reload:
            DynamicCsrfTrustedOriginsMiddleware._cached_db_origins = _load_db_origins_tuple()
            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = True
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = now

        db_hosts = set()
        for origin in DynamicCsrfTrustedOriginsMiddleware._cached_db_origins:
            if origin not in settings.CSRF_TRUSTED_ORIGINS:
                settings.CSRF_TRUSTED_ORIGINS.append(origin)
            origin_host = _extract_host_from_origin(origin)
            if origin_host and _is_safe_db_host(origin_host):
                db_hosts.add(origin_host)
            elif origin_host:
                logger.warning("[Middleware] Ignoring unsafe DB-derived host: %r", origin_host)

        # Reconcile ALLOWED_HOSTS: drop hosts previously appended from DB
        # origins that are no longer configured, without touching static or
        # test-overridden entries. Previously this list only ever grew, so a
        # removed origin stayed a valid Host header target until restart.
        base_hosts = DynamicCsrfTrustedOriginsMiddleware._base_allowed_hosts or []
        previous_db_hosts = DynamicCsrfTrustedOriginsMiddleware._db_allowed_hosts
        settings.ALLOWED_HOSTS = [
            host
            for host in settings.ALLOWED_HOSTS
            if host not in previous_db_hosts or host in base_hosts or host in db_hosts
        ]
        for host in db_hosts:
            if host not in settings.ALLOWED_HOSTS:
                settings.ALLOWED_HOSTS.append(host)
        DynamicCsrfTrustedOriginsMiddleware._db_allowed_hosts = db_hosts

    def _trust_host_origin(self, request):
        host = request.get_host()
        for scheme in ("http", "https"):
            host_origin = f"{scheme}://{host}"
            if not is_shared_service_wildcard(host_origin) and host_origin not in settings.CSRF_TRUSTED_ORIGINS:
                settings.CSRF_TRUSTED_ORIGINS.append(host_origin)

    def _trust_origin_if_safe(self, origin):
        if (
            origin
            and not is_shared_service_wildcard(origin)
            and (settings.DEBUG or _is_loopback_origin(origin))
            and origin not in settings.CSRF_TRUSTED_ORIGINS
        ):
            settings.CSRF_TRUSTED_ORIGINS.append(origin)

    def _request_host_is_loopback(self, request) -> bool:
        try:
            return _is_loopback_origin(request.get_host())
        except Exception:
            return False

    def _trust_header_origins_if_safe(self, request):
        # Header-derived origins are trusted only in DEBUG mode or when the
        # request itself targets a loopback host. Otherwise remote clients
        # could grow CSRF_TRUSTED_ORIGINS with arbitrary loopback origin
        # strings (unbounded per-process list mutation).
        if not settings.DEBUG and not self._request_host_is_loopback(request):
            return
        # Origin header
        origin = request.META.get("HTTP_ORIGIN")
        self._trust_origin_if_safe(origin)

        # Referer header
        referer = request.META.get("HTTP_REFERER")
        if referer:
            try:
                parsed = urllib.parse.urlparse(referer)
                if parsed.scheme and parsed.netloc:
                    ref_origin = f"{parsed.scheme}://{parsed.netloc}"
                    self._trust_origin_if_safe(ref_origin)
            except (ValueError, AttributeError) as parse_err:
                logger.debug("[Middleware] Could not parse referer header for CSRF trust: %s", parse_err)


class SupabaseSubjectSessionMiddleware:
    """Invalidate production Django sessions that lack the durable Supabase subject."""

    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _repair_or_public_path(path: str) -> bool:
        from django.urls import NoReverseMatch, reverse

        repair_names = (
            "login",
            "logout",
            "register",
            "forgot_password",
            "reset_password_confirm",
            "supabase_session_exchange",
        )
        repair_paths = []
        for name in repair_names:
            try:
                repair_paths.append(reverse(name))
            except NoReverseMatch:
                continue
        return (
            path in repair_paths
            or path.startswith(("/static/", "/media/", "/internal/tasks/"))
            or path in (HEALTHCHECK_PATH, "/release/")
        )

    def __call__(self, request):
        from extractor.surreal.surreal_offline_store import is_offline

        if (
            is_offline()
            or not getattr(request, "user", None)
            or not request.user.is_authenticated
            or request.session.get("supabase_user_id")
        ):
            return self.get_response(request)

        # A production Django session without the Supabase subject cannot safely
        # establish tenant ownership. Drop it once, permit explicit repair/public
        # paths, and force all other routes through reauthentication.
        logger.warning("[Auth] Dropping authenticated session missing supabase_user_id.")
        from django.contrib.auth import logout

        logout(request)
        path = request.path
        if self._repair_or_public_path(path):
            return self.get_response(request)
        if path.startswith("/api/"):
            from django.http import JsonResponse

            return JsonResponse({"error": "Authentication session expired. Please sign in again."}, status=401)
        from django.shortcuts import redirect

        return redirect("login")


class ForcePasswordChangeMiddleware:
    """
    Forces any logged-in user with the default password 'admin' to change their password
    before they can access any other page (except password change, password change done, logout, and static files).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def _is_allowed_path(self, path):
        from extractor.utils import ROUTE_PW_CHANGE_DONE

        allowed_names = ["password_change", ROUTE_PW_CHANGE_DONE, "logout", "release_metadata"]
        allowed_paths = []
        from django.urls import NoReverseMatch, reverse

        for name in allowed_names:
            try:
                allowed_paths.append(reverse(name))
            except NoReverseMatch as rev_err:
                logger.debug("[Middleware] Could not resolve URL name '%s': %s", name, rev_err)
        return (
            any(path == p for p in allowed_paths)
            or path.startswith(("/static/", "/media/", "/internal/tasks/"))
            or path in (HEALTHCHECK_PATH, "/release/")
            or "favicon.ico" in path
        )

    def __call__(self, request):
        if not getattr(request, "session", None) or not request.user.is_authenticated:
            return self.get_response(request)

        path = request.path
        if not self._is_allowed_path(path):
            if "is_default_password" not in request.session:
                request.session["is_default_password"] = request.user.check_password("admin")

            if request.session.get("is_default_password"):
                from extractor.utils import HEADER_X_REQUESTED_WITH, VALUE_XML_HTTP_REQUEST

                if (
                    request.headers.get(HEADER_X_REQUESTED_WITH) == VALUE_XML_HTTP_REQUEST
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
                still_default = request.user.check_password("admin")
                request.session["is_default_password"] = still_default
                if still_default:
                    # User reset their password back to 'admin' — redirect again!
                    return redirect("password_change")
        except (NoReverseMatch, AttributeError) as rev_err:
            logger.debug("[Middleware] Could not resolve identity reset finished URL: %s", rev_err)

        return self.get_response(request)
