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

import logging
import logging.config
import os
import secrets
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

from core.url_security import is_shared_service_wildcard

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Load .env before selecting private cache-directory fallbacks.
load_dotenv(os.path.join(BASE_DIR, ".env"))

# Configure private per-process cache directories. Cloud Run exposes /tmp, but
# fixed paths there are shared by concurrent processes and are not safe defaults.
# mkdtemp must stay lazy: setdefault evaluates its argument eagerly, which would
# orphan a fresh directory on every process start when the variable is preset.
for cache_variable, cache_prefix in (
    ("HF_HOME", "korda-hf-"),
    ("XDG_CACHE_HOME", "korda-xdg-"),
    ("MPLCONFIGDIR", "korda-mpl-"),
):
    if cache_variable not in os.environ:
        os.environ[cache_variable] = tempfile.mkdtemp(prefix=cache_prefix)

TESTING = "test" in sys.argv
SURREALDB_OFFLINE = TESTING or os.getenv("SURREALDB_OFFLINE", "False").lower() in ("true", "1", "t")


# ── Core Security ──────────────────────────────────────────────────────────────

DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() in ("true", "1", "t")


def _validate_runtime_debug_flag(*, debug: bool, is_cloud_run: bool) -> None:
    """Reject debug mode in managed production runtime."""
    if is_cloud_run and debug:
        raise ImproperlyConfigured("DJANGO_DEBUG cannot be enabled for production Cloud Run deployments.")


_validate_runtime_debug_flag(debug=DEBUG, is_cloud_run=bool(os.getenv("K_SERVICE")))

# ── Logging Configuration ─────────────────────────────────────────────────────
if TESTING:
    LOGGING_LEVEL = "ERROR"
elif DEBUG:
    LOGGING_LEVEL = "INFO"
else:
    LOGGING_LEVEL = "WARNING"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {
            "format": "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "simple",
            "level": LOGGING_LEVEL,
        },
        # Deployment-critical bootstrap evidence must stay visible in
        # production: init_surreal runs only at container cold start (a handful
        # of lines), and filtering it to WARNING made successful schema
        # application indistinguishable from a silent hang (OPS-1).
        "init_console": {
            "class": "logging.StreamHandler",
            "formatter": "simple",
            "level": "ERROR" if TESTING else "INFO",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": LOGGING_LEVEL,
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": LOGGING_LEVEL,
            "propagate": False,
        },
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR" if TESTING else LOGGING_LEVEL,
            "propagate": False,
        },
        "extractor": {
            "handlers": ["console"],
            "level": "ERROR" if TESTING else LOGGING_LEVEL,
            "propagate": False,
        },
        "init_surreal": {
            "handlers": ["init_console"],
            "level": "ERROR" if TESTING else "INFO",
            "propagate": False,
        },
        "urllib3": {
            "handlers": ["console"],
            "level": "ERROR" if TESTING else "WARNING",
            "propagate": False,
        },
        "httpx": {
            "handlers": ["console"],
            "level": "ERROR" if TESTING else "WARNING",
            "propagate": False,
        },
        "google": {
            "handlers": ["console"],
            "level": "ERROR" if TESTING else "WARNING",
            "propagate": False,
        },
    },
}

logging.config.dictConfig(LOGGING)
logger = logging.getLogger(__name__)


_raw_secret = os.getenv("DJANGO_SECRET_KEY", "")
if not _raw_secret:
    if not DEBUG:
        # Fail-closed in production if secret key is absent
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY environment variable is not set. Production deployments require an explicit secret key."
        )

    _raw_secret = secrets.token_urlsafe(50)

SECRET_KEY = _raw_secret

ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip()

# ALLOWED_HOSTS configuration
# Loopback hosts are only a sensible default in debug mode; production deploys
# must not accept Host: localhost/127.0.0.1 (Cloud Run's proxy would otherwise
# let loopback Origins pass the trusted-origin check in middleware).
_default_allowed_hosts = "localhost,127.0.0.1,.run.app" if DEBUG else ".run.app"
django_allowed_hosts = os.getenv("DJANGO_ALLOWED_HOSTS", _default_allowed_hosts)
ALLOWED_HOSTS = []
for host in django_allowed_hosts.split(","):
    host_clean = host.strip()
    if host_clean:
        if host_clean.startswith("*."):
            host_clean = host_clean[1:]  # *.run.app -> .run.app
        ALLOWED_HOSTS.append(host_clean)

custom_domain = os.getenv("CUSTOM_DOMAIN")
if custom_domain:
    if is_shared_service_wildcard(custom_domain):
        logger.warning("[Security] Ignoring shared-service wildcard in CUSTOM_DOMAIN.")
    elif custom_domain not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(custom_domain)

app_url = os.getenv("APP_URL")
if app_url:
    # .hostname strips port and any userinfo — netloc would leak
    # "user:pass@host:port" verbatim into ALLOWED_HOSTS (AUD-430).
    parsed = urlparse(app_url)
    parsed_host = (parsed.hostname or "").lower()
    # Django requires bracketed IPv6 literals in ALLOWED_HOSTS; .hostname
    # strips them, so re-wrap when the netloc carried an IPv6 address.
    if parsed_host and ":" in parsed_host:
        parsed_host = f"[{parsed_host}]"
    if parsed_host and parsed_host not in ALLOWED_HOSTS and not is_shared_service_wildcard(parsed_host):
        ALLOWED_HOSTS.append(parsed_host)


# Extra allowed hosts are deployment-specific and must be supplied via env.
# Never default to registerable wildcards: *.cloudflareaccess.com subdomains
# are claimable by any Cloudflare Zero Trust team, which would let an
# attacker-controlled Host pass validation and become a CSRF-trusted origin
# (CSRF_TRUSTED_ORIGINS is derived from ALLOWED_HOSTS below).
extra_hosts_env = os.getenv("EXTRA_ALLOWED_HOSTS", "")
for extra_host in [h.strip() for h in extra_hosts_env.split(",") if h.strip()]:
    if is_shared_service_wildcard(extra_host):
        logger.warning("[Security] Ignoring shared-service wildcard in EXTRA_ALLOWED_HOSTS.")
        continue
    if extra_host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(extra_host)

if DEBUG and "*" not in ALLOWED_HOSTS:
    # Ensure local development tunnels/proxies (e.g. ngrok, cloudflare) work seamlessly
    ALLOWED_HOSTS.append("*")

# ── Application Definition ─────────────────────────────────────────────────────

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third-party Apps
    "storages",
    # Custom Project Apps
    "extractor",
]

MIDDLEWARE = [
    # Must run before every consumer of the request host/scheme: it strips
    # X-Forwarded-Host/X-Forwarded-Proto written by anyone other than a
    # TRUSTED_PROXY_CIDRS peer, since Django honors them from any client
    # (unlike X-Forwarded-For, which is already CIDR-gated).
    "core.middleware.TrustedProxyForwardedHeadersMiddleware",
    "core.middleware.ContentSecurityPolicyMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Must precede CommonMiddleware (APPEND_SLASH calls get_host) and
    # KordaCsrfViewMiddleware: it stashes per-request CSRF trusted-origin
    # extras and installs the DB-derived ALLOWED_HOSTS fallback
    # (core/middleware.py).
    "core.middleware.DynamicCsrfTrustedOriginsMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    # GZIP Compression Middleware (Compresses outputs by up to 80% dynamically)
    "django.middleware.gzip.GZipMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "core.middleware.KordaCsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "core.middleware.SupabaseSubjectSessionMiddleware",
    "core.middleware.SentryUserScopeMiddleware",
    "core.middleware.ForcePasswordChangeMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]  # NOSONAR python:S4502 -- KordaCsrfViewMiddleware subclasses django.middleware.csrf.CsrfViewMiddleware; the stock dotted path cannot coexist with per-request origin hydration

ROOT_URLCONF = "core.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [os.path.join(BASE_DIR, "templates")],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "extractor.context_processors.system_settings",
            ],
        },
    },
]

WSGI_APPLICATION = "core.wsgi.application"
ASGI_APPLICATION = "core.asgi.application"


# ── Database Configuration ─────────────────────────────────────────────────────
# All document/vector/KV data lives in SurrealDB. Django relational state uses
# Supabase PostgreSQL in production and SQLite only for explicit offline/test use.
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()


def _database_config_for_runtime(
    database_url: str, *, is_cloud_run: bool, offline: bool, base_dir: Path
) -> dict[str, Any]:
    if is_cloud_run and offline:
        raise ImproperlyConfigured("SURREALDB_OFFLINE cannot be enabled for production Cloud Run deployments.")

    if database_url and not offline:
        from core.database import database_config_from_url

        return {"default": database_config_from_url(database_url)}

    if is_cloud_run:
        raise ImproperlyConfigured("DATABASE_URL must be configured for production Cloud Run deployments.")

    return {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": base_dir / "db.sqlite3",
        }
    }


DATABASES = _database_config_for_runtime(
    DATABASE_URL,
    is_cloud_run=bool(os.getenv("K_SERVICE")),
    offline=SURREALDB_OFFLINE,
    base_dir=BASE_DIR,
)

AUTHENTICATION_BACKENDS = [
    "extractor.auth.SupabaseAuthBackend",
]

# ── Password Validation ────────────────────────────────────────────────────────

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ── Internationalisation ───────────────────────────────────────────────────────

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# ── Static Files ───────────────────────────────────────────────────────────────

STATIC_URL = "static/"
STATIC_ROOT = os.path.join(BASE_DIR, "static_root")
STATICFILES_DIRS = [os.path.join(BASE_DIR, "static")]
os.makedirs(os.path.join(BASE_DIR, "static"), exist_ok=True)


# ── File Storage (GCS) ────────────────────────────────────────────────────────

GS_BUCKET_NAME = os.getenv("GS_BUCKET_NAME", "").strip() or None
# Injected by cloudbuild.yaml, both service manifests, and Pulumi for the
# backup/restore job; without this definition the injected value was dead config.
BACKUP_BUCKET_NAME = os.getenv("BACKUP_BUCKET_NAME", "")

if "test" in sys.argv or "test_coverage" in sys.argv:
    GS_BUCKET_NAME = None

if GS_BUCKET_NAME:
    DEFAULT_STORAGE_BACKEND = "storages.backends.gcloud.GoogleCloudStorage"
else:
    DEFAULT_STORAGE_BACKEND = "django.core.files.storage.FileSystemStorage"
    # Warn operators that local storage is ephemeral on Cloud Run
    if not DEBUG:
        logger.warning(
            "[Storage] GS_BUCKET_NAME is not set in production. "
            "Files will be stored on the local filesystem and will be LOST on container restart. "
            "Configure a GCS bucket for persistent file storage."
        )

staticfiles_backend = (
    "django.contrib.staticfiles.storage.StaticFilesStorage"
    if ("test" in sys.argv or "test_coverage" in sys.argv or os.getenv("TESTING") == "true")
    else "whitenoise.storage.CompressedManifestStaticFilesStorage"
)

STORAGES = {
    "default": {"BACKEND": DEFAULT_STORAGE_BACKEND},
    "staticfiles": {"BACKEND": staticfiles_backend},
}

# 1-year immutable caching for fingerprinted static assets (Brotli/Gzip compressed)
WHITENOISE_MAX_AGE = 31536000 if not DEBUG else 0
WHITENOISE_IMMUTABLE_FILE_TEST = "whitenoise.storage.CompressedManifestStaticFilesStorage.immutable_file_test"

if GS_BUCKET_NAME:
    GS_DEFAULT_ACL = None  # Use Bucket Uniform Level Access control (private)
    GS_QUERYSTRING_AUTH = True
    GS_EXPIRATION = 900  # 15-minute signed URLs
    MEDIA_URL = "/media/"
    MEDIA_ROOT = os.path.join(BASE_DIR, "media")
    logger.info("[Storage] Using Google Cloud Storage private bucket: %s", GS_BUCKET_NAME)
else:
    MEDIA_URL = "/media/"
    MEDIA_ROOT = os.path.join(BASE_DIR, "media")
    logger.info("[Storage] Cloud Storage not configured. Falling back to local file storage.")


# ── Caching (LocMemCache — KV data lives in SurrealDB) ────────────────────────

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "korda-locmem",
    }
}


# ── SurrealDB Configuration ────────────────────────────────────────────────────

SURREAL_URL = os.getenv("SURREAL_URL", "http://localhost:8001")
SURREAL_NS = os.getenv("SURREAL_NS", "korda")
SURREAL_DB = os.getenv("SURREAL_DB", "extractor")
SURREAL_USER = os.getenv("SURREAL_USER", "")
SURREAL_PASS = os.getenv("SURREAL_PASS", "")
SURREAL_EXECUTOR_WORKERS = max(1, int(os.getenv("SURREAL_EXECUTOR_WORKERS", "16")))
# Per-call ceiling for the synchronous SurrealDB RPC dispatch in surreal_db.
SURREAL_RPC_TIMEOUT_SECONDS = int(os.getenv("SURREAL_RPC_TIMEOUT_SECONDS", "60"))

if (
    not DEBUG
    and (not SURREAL_PASS or SURREAL_PASS == "root" or not SURREAL_USER or SURREAL_USER == "root")  # nosec B105
    and not SURREALDB_OFFLINE
    and "collectstatic" not in sys.argv
):
    raise ImproperlyConfigured(
        "[Security] SURREAL_USER and SURREAL_PASS must be explicitly configured in production. "
        "Default or empty credentials are strictly forbidden."
    )


# ── Google Cloud Tasks Configuration ──────────────────────────────────────────

# Priority: CLOUD_TASKS_QUEUE > GCP_QUEUE_NAME > canonical fallback
# IMPORTANT: must match the actual queue name created in GCP Cloud Tasks.
# The deployed manifests set GCP_QUEUE_NAME="extractor-tasks-v2".
CLOUD_TASKS_QUEUE = os.getenv("CLOUD_TASKS_QUEUE") or os.getenv("GCP_QUEUE_NAME") or "extractor-tasks-v2"
# APP_URL is the fully-qualified URL of this Cloud Run service (used for task callbacks)
APP_URL = os.getenv("APP_URL", "http://localhost:8080")
# Release version injected by Cloud Build (RELEASE_VERSION) for outbound
# User-Agent strings; APP_VERSION remains an explicit override.
APP_VERSION = (os.getenv("APP_VERSION") or os.getenv("RELEASE_VERSION") or "").strip() or "unknown"
# WORKER_URL is the fully-qualified URL of the korda-worker service
WORKER_URL = os.getenv("WORKER_URL", "")
WORKER_SERVICE_NAME = os.getenv("WORKER_SERVICE_NAME", "korda-worker")
WEB_SERVICE_NAME = os.getenv("WEB_SERVICE_NAME", "korda-web")
CLOUD_TASKS_SERVICE_ACCOUNT = os.getenv("CLOUD_TASKS_SERVICE_ACCOUNT", "")
# Injected by cloudbuild.yaml, both service manifests, and Pulumi for the
# Eventarc receiver's OIDC service-account allowlist; without this definition
# the injected value was dead config.
EVENTARC_SERVICE_ACCOUNT = os.getenv("EVENTARC_SERVICE_ACCOUNT", "")


# ── Supabase Realtime ─────────────────────────────────────────────────────────


def _validated_supabase_url(raw_url: str, *, debug: bool) -> str:
    """Validate the public Supabase origin without exposing its value."""
    supabase_url = raw_url.strip()
    if not supabase_url:
        return ""
    parsed = urllib.parse.urlsplit(supabase_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ImproperlyConfigured("SUPABASE_URL must be a valid HTTP(S) origin.")
    if not debug and parsed.scheme != "https":
        raise ImproperlyConfigured("SUPABASE_URL must use https:// outside DEBUG mode.")
    return supabase_url


SUPABASE_URL = _validated_supabase_url(os.getenv("SUPABASE_URL", ""), debug=DEBUG)
SUPABASE_PUBLIC_KEY = os.getenv("SUPABASE_PUBLIC_KEY", "")

# Round-20 MIDW-F3: without these the deploy starts healthy (livez bypasses
# settings work) but can never authenticate — the backend correctly refuses
# the local-password fallback, so every login dead-ends and the client SDK
# renders an empty public key into every page. Fail at startup like the
# SURREAL creds sibling rather than discovering the misdeployment via users.
if (
    not DEBUG
    and not SURREALDB_OFFLINE
    and (not SUPABASE_URL or not SUPABASE_PUBLIC_KEY)
    and "collectstatic" not in sys.argv
):
    raise ImproperlyConfigured(
        "[Security] SUPABASE_URL and SUPABASE_PUBLIC_KEY must be explicitly configured in production. "
        "A deployment without them starts healthy but can never authenticate."
    )

# Email-confirmation enforcement at the session-exchange boundary. Defaults
# fail-closed: the documented project posture is that Supabase email
# confirmation is configured, and in both Supabase console modes this is safe
# — with confirmation enabled unconfirmed users are correctly blocked, and
# with autoconfirm Supabase populates email_confirmed_at at signup so nobody
# is locked out. Operators deliberately running allow-unverified-sign-ins
# must opt out explicitly.
SUPABASE_CONFIRM_EMAIL_REQUIRED = os.getenv("SUPABASE_CONFIRM_EMAIL_REQUIRED", "True").lower() in ("true", "1", "t")

# Session revalidation contract (audit round 14, Auth-1): Supabase-side
# revocation — ban, password reset, admin sign-out — invalidates the victim's
# GoTrue refresh tokens within the access-token lifetime, but nothing server-
# side observed that: a Django session rode for up to two weeks regardless.
# The client heartbeat revalidates the GoTrue access token through
# /auth/session-refresh/; this TTL is how long a Django session may go without
# a successful revalidation before the subject middleware flushes it. Worst-
# case revocation propagation is bounded by (GoTrue access-token lifetime +
# this TTL); the heartbeat cadence and silent-revival design keep legitimate
# users seamless. Deployment-tunable within sane bounds.
SUPABASE_SESSION_REVALIDATION_TTL_SECONDS = int(os.getenv("SUPABASE_SESSION_REVALIDATION_TTL_SECONDS", "5400"))
# Client heartbeat posts revalidate at most this often per session — the
# freshness short-circuit that bounds GoTrue validation load. Deliberately
# not env-tunable: it is a load-shaping invariant, not policy.
SUPABASE_SESSION_REFRESH_SHORTCIRCUIT_SECONDS = 900
# Coherence invariant (CodeRabbit on #611): the TTL must comfortably exceed
# the short-circuit floor, or a heartbeat arriving inside the floor window
# restamps nothing while the stamp keeps aging — the session then flushes
# despite an active, unrevoked user. Fail fast at boot rather than discover
# the flush loop in production.
if SUPABASE_SESSION_REVALIDATION_TTL_SECONDS < 2 * SUPABASE_SESSION_REFRESH_SHORTCIRCUIT_SECONDS:
    raise ImproperlyConfigured(
        "SUPABASE_SESSION_REVALIDATION_TTL_SECONDS must be at least twice "
        "SUPABASE_SESSION_REFRESH_SHORTCIRCUIT_SECONDS — otherwise the heartbeat "
        "cannot restamp before the session flushes."
    )

# Cloudflare Turnstile — site key is public (safe to render in templates).
# The paired secret intentionally stays in Supabase GoTrue configuration rather
# than Django: Turnstile tokens are single-use and GoTrue is the sole verifier.
CF_TURNSTILE_SITE_KEY = os.getenv("CF_TURNSTILE_SITE_KEY", "")

# Run periodic database maintenance only on the single-worker maintenance service.
ENABLE_PERIODIC_MAINTENANCE = os.getenv("ENABLE_PERIODIC_MAINTENANCE", "False").lower() in ("true", "1", "yes")


# ── Cloud Run / Upload RAM Safeguards ─────────────────────────────────────────

FILE_UPLOAD_MAX_MEMORY_SIZE = 10485760  # 10 MB — larger files stream to /tmp
DATA_UPLOAD_MAX_MEMORY_SIZE = 10485760


# ── OWASP Security Headers ────────────────────────────────────────────────────

SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_BROWSER_XSS_FILTER = True
X_FRAME_OPTIONS = "DENY"

# Trust the X-Forwarded-Proto header for SSL detection behind Cloud Run / proxies
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

# ── CSRF Trusted Origins ───────────────────────────────────────────────────────
# Static origins come from env var + ALLOWED_HOSTS derivation.
# Dynamic per-tenant origins are loaded once at startup by DynamicCsrfTrustedOriginsMiddleware.

CSRF_TRUSTED_ORIGINS = []

# 1. Add custom origins defined in environment variable
csrf_origins = os.getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "")
if csrf_origins:
    for origin in [o.strip() for o in csrf_origins.split(",") if o.strip()]:
        if is_shared_service_wildcard(origin):
            logger.warning("[Security] Ignoring shared-service wildcard in DJANGO_CSRF_TRUSTED_ORIGINS.")
            continue
        CSRF_TRUSTED_ORIGINS.append(origin)

# 2. Auto-append APP_URL so initial login is never blocked by CSRF
_app_url = APP_URL.rstrip("/")
if _app_url and _app_url not in CSRF_TRUSTED_ORIGINS:
    CSRF_TRUSTED_ORIGINS.append(_app_url)

# 3. Derive trusted origins automatically from ALLOWED_HOSTS (Enforce HTTPS)
for host in ALLOWED_HOSTS:
    host_clean = host.strip()
    if not host_clean or host_clean == "*":
        continue
    if host_clean.startswith("*.") or not host_clean.startswith("."):
        candidate_origin = f"https://{host_clean}"
    elif host_clean == ".run.app":
        # *.run.app is shared across every GCP project's Cloud Run services;
        # trusting the wildcard would let any tenant's origin pass CSRF.
        # The exact service origin is already trusted via APP_URL (step 2).
        continue
    else:
        candidate_origin = f"https://*{host_clean}"
    # ALLOWED_HOSTS may carry shared-service wildcards (e.g. a legacy
    # DJANGO_ALLOWED_HOSTS=.cloudflareaccess.com); deriving a CSRF origin
    # from one would trust every tenant of that platform, so skip it here
    # even though the host entry itself stays for Host-header validation.
    if is_shared_service_wildcard(candidate_origin):
        logger.warning("[Security] Ignoring shared-service wildcard origin derived from ALLOWED_HOSTS.")
        continue
    CSRF_TRUSTED_ORIGINS.append(candidate_origin)

# 4. In DEBUG mode only: trust localhost and loopback. The former justification
#    ("needed for health checks") was never true — /livez is a GET and CSRF
#    trusted origins only gate unsafe methods. In production these entries
#    were pure attack surface: any page a victim serves on a loopback origin
#    passes the CSRF origin check against the real deployment.
if DEBUG:
    local_origins = [
        "http://localhost:8080",  # NOSONAR python:S5332 -- Local development origin allowlist
        "http://127.0.0.1:8080",  # NOSONAR python:S5332 -- Local development origin allowlist
        "http://localhost",  # NOSONAR python:S5332 -- Local development origin allowlist
        "http://127.0.0.1",  # NOSONAR python:S5332 -- Local development origin allowlist
        "https://localhost:8080",
        "https://127.0.0.1:8080",
        "https://localhost",
        "https://127.0.0.1",
    ]
    for origin in local_origins:
        if origin not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(origin)

# 5. In DEBUG mode only: trust common local tunnel services (ngrok, Cloudflare Tunnel, etc.)
#    These are NOT added in production to limit the CSRF attack surface.
if DEBUG:
    tunnel_origins = [
        "https://*.ngrok-free.app",
        "http://*.ngrok-free.app",  # NOSONAR python:S5332 -- Local tunnel origin allowlist in DEBUG mode
        "https://*.trycloudflare.com",
        "http://*.trycloudflare.com",  # NOSONAR python:S5332 -- Local tunnel origin allowlist in DEBUG mode
        "https://*.localtunnel.me",
        "http://*.localtunnel.me",  # NOSONAR python:S5332 -- Local tunnel origin allowlist in DEBUG mode
        "https://*.gitpod.io",
        "https://*.github.dev",
    ]
    for origin in tunnel_origins:
        if origin not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(origin)

# Enable Proxy SSL & Forwarded Host headers for Cloudflare / Cloud Run / Reverse Proxies
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True
USE_X_FORWARDED_PORT = True
# X-Forwarded-For is trusted only when the direct peer belongs to this explicit
# proxy CIDR set. Use pipe separators because Cloud Run's comma/semicolon env-var
# batch syntax treats those characters as delimiters.
TRUSTED_PROXY_CIDRS = os.getenv("TRUSTED_PROXY_CIDRS", "127.0.0.0/8|::1/128")

# In production, enforce SSL and secure cookies (fully configurable via environment variables)
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

if not DEBUG:
    SECURE_SSL_REDIRECT = False if TESTING else os.getenv("SECURE_SSL_REDIRECT", "True").lower() == "true"
    SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "True").lower() == "true"
    CSRF_COOKIE_SECURE = os.getenv("CSRF_COOKIE_SECURE", "True").lower() == "true"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax")
    CSRF_COOKIE_SAMESITE = os.getenv("CSRF_COOKIE_SAMESITE", "Lax")
    if os.getenv("K_SERVICE") and not TESTING:
        # Fail closed like the DJANGO_DEBUG guard: these flags exist for local
        # and reverse-proxy flexibility, but an operator setting them insecure
        # in the managed runtime silently downgrades transport security for
        # every session — the exact class of misconfiguration the runtime must
        # refuse to boot with (audit round 13, auth lens).
        for insecure_flag in ("SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE", "SECURE_SSL_REDIRECT"):
            if os.getenv(insecure_flag, "").strip().lower() in ("false", "0", "no"):
                raise ImproperlyConfigured(
                    f"{insecure_flag} is explicitly disabled but the managed production runtime "
                    "requires secure transport flags. Remove the override — the secure defaults "
                    "are correct behind the Cloud Run TLS terminator."
                )
    SECURE_REFERRER_POLICY = os.getenv("SECURE_REFERRER_POLICY", "same-origin")
    SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "31536000")) if not TESTING else 0
    SECURE_HSTS_INCLUDE_SUBDOMAINS = os.getenv("SECURE_HSTS_INCLUDE_SUBDOMAINS", "True").lower() == "true"
    SECURE_HSTS_PRELOAD = os.getenv("SECURE_HSTS_PRELOAD", "True").lower() == "true"

    # No implicit run.app wildcard: every Cloud Run customer shares that suffix.
    # Exact service/custom origins are supplied by APP_URL, CUSTOM_DOMAIN,
    # DJANGO_CSRF_TRUSTED_ORIGINS, and EXTRA_CSRF_ORIGINS; a deployment without
    # one must fail closed rather than trust unrelated tenants' origins.

    # Cloudflare Access & Extra trusted origins dynamically sourced
    # Cloudflare Access origins must be opted into per deployment: any
    # <team>.cloudflareaccess.com subdomain is claimable by an unrelated
    # Cloudflare Zero Trust team, so a wildcard here trusts attacker-
    # controlled origins. Deployments that need it set EXTRA_CSRF_ORIGINS
    # explicitly (cloudbuild.yaml / Pulumi config do so for prod).
    cf_access_origins_env = os.getenv("EXTRA_CSRF_ORIGINS", "")
    for o in [x.strip() for x in cf_access_origins_env.split(",") if x.strip()]:
        # Same registerable-wildcard rejection as every other origin source:
        # a legacy or mistaken wildcard must be ignored, not trusted.
        if is_shared_service_wildcard(o):
            logger.warning("[Security] Ignoring shared-service wildcard in EXTRA_CSRF_ORIGINS.")
            continue
        if o not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(o)

    if custom_domain:
        origin_https = f"https://{custom_domain}"
        if not is_shared_service_wildcard(origin_https) and origin_https not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(origin_https)

    if app_url:
        u = urlparse(app_url)
        # startswith("http") also matches junk like "httpxyz"; require a real
        # scheme+authority or a malformed "://" string lands in trusted origins.
        if u.scheme in ("http", "https") and u.netloc:
            origin_app = f"{u.scheme}://{u.netloc}"
            if not is_shared_service_wildcard(origin_app) and origin_app not in CSRF_TRUSTED_ORIGINS:
                CSRF_TRUSTED_ORIGINS.append(origin_app)

    logger.info("[Security] Production OWASP enforcement active.")
else:
    logger.info("[Security] Development security active.")


# ── Operational Settings ───────────────────────────────────────────────────────

DATA_RETENTION_DAYS = max(1, int(os.getenv("DATA_RETENTION_DAYS", "30")))


# Retention window for user-memory vectors; surreal_memory enforces it per row.
# Tolerant parse: a malformed override must not kill service startup — the
# consumers (surreal_memory._memory_ttl_days) carry the same warn-and-fallback
# semantics, and a boot-time ValueError would convert a config typo into a
# full outage where the pre-definition behavior degraded gracefully.
def _tolerant_int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except TypeError, ValueError:
        return default


USER_MEMORY_TTL_DAYS = _tolerant_int_env("USER_MEMORY_TTL_DAYS", 180)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL_LITE = os.getenv("GEMINI_MODEL_LITE", "gemini-3.5-flash-lite")
# Single embedding-model selector: every producer/consumer must read this
# setting — divergent models across paths silently corrupt vector-space compatibility.
GEMINI_EMBEDDING_MODEL = os.getenv("GEMINI_EMBEDDING_MODEL", "gemini-embedding-001")


# USD per 1M embedding input tokens for spend estimation in llm_pricing;
# embedding responses carry no usage metadata, so cost is estimated from input size.
def _tolerant_float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except TypeError, ValueError:
        return default


GEMINI_EMBEDDING_COST_PER_1M = _tolerant_float_env("GEMINI_EMBEDDING_COST_PER_1M", 0.15)
# Batch/multimodal stage-1 model — injected by Cloud Build, Pulumi, and both
# service manifests; without this setting the injected value was dead config
# and the batch stage silently pinned to the code fallback.
GEMINI_MODEL_BATCH = os.getenv("GEMINI_MODEL_BATCH", "gemini-3.5-flash-lite")
GEMINI_MODEL_PRO = os.getenv("GEMINI_MODEL_PRO", "gemini-3.8-flash")

if not DEBUG and not GEMINI_API_KEY and not os.getenv("GOOGLE_CLOUD_PROJECT") and not os.getenv("GCP_PROJECT"):
    logger.warning(
        "[LLM] Neither GEMINI_API_KEY nor GCP_PROJECT is set. "
        "LLM calls will fail unless Vertex AI ADC credentials are available."
    )

# Google Cloud Platform (GCP) and Vertex AI Settings
GCP_PROJECT = os.getenv("GCP_PROJECT") or os.getenv("GOOGLE_CLOUD_PROJECT")
# Canonical default: asia-southeast1 (Singapore) — matches cloudbuild.yaml, Pulumi, and deployment.py
GCP_REGION = os.getenv("GCP_REGION") or os.getenv("GOOGLE_CLOUD_LOCATION") or "asia-southeast1"
GCP_QUEUE_LOCATION = os.getenv("GCP_QUEUE_LOCATION") or GCP_REGION
VERTEX_API_KEY = os.getenv("VERTEX_API_KEY")

# Ordered Vertex AI regions tried when a model is unavailable in the primary
# region (GCP_REGION). Override with a comma-separated
# VERTEX_REGION_FALLBACK_CHAIN env var; defaults prioritize APAC latency,
# EU GDPR hubs, then the low-carbon Canadian region.
VERTEX_REGION_FALLBACK_CHAIN = [
    region.strip() for region in os.getenv("VERTEX_REGION_FALLBACK_CHAIN", "").split(",") if region.strip()
] or [
    # Ordering probed live 2026-12-20 for the migrated 3.x fleet: Montreal is the
    # ONLY regional leg where any successor model serves (3.8-flash yes;
    # 3.5-flash-lite is global-endpoint-only everywhere, re-probed 404 here), so
    # it leads the chain — the generation tier reaches regional residency in one
    # leg instead of four. The remaining regional legs stay ahead of "global"
    # unchanged: they are the automatic adoption probes for future regional
    # rollout, and dropping or reordering them behind global would silently pin
    # every workload to the unconstrained-location endpoint forever.
    "northamerica-northeast1",  # CA: Montreal — 3.8-flash yes (probed 2026-12-20); lite NO
    "asia-southeast1",  # SG: Singapore — no 3.x successor serving (404, probed 2026-12-20)
    "europe-west9",  # EU: Paris — no 3.x successor serving (404, probed 2026-12-20)
    "europe-west4",  # EU: Netherlands — no 3.x successor serving (404, probed 2026-12-20)
    # Terminal availability backstop: the gemini-3.x successor family
    # (3.8-flash, 3.5-flash-lite) is global-endpoint-only in most geographies
    # as of 2026-12-20 (live-probed: 404 in asia-southeast1/europe-west9/
    # europe-west4/us-central1/us-east1; 200 only in global, plus 3.8-flash in
    # northamerica-northeast1). Once the configured models migrate to 3.x,
    # every regional leg above 404s for the lite tier and extraction would
    # fail terminally without this entry. The cascade only reaches "global"
    # after every residency-preferred region has failed, so the data-residency
    # tradeoff (processing location unconstrained) is accepted per-request
    # only when the alternative is terminal ingestion failure; operators who
    # hard-require regional processing can drop it via the env var override.
    # SDK support verified live 2026-12-20: google-genai location="global"
    # serves gemini-3.5-flash-lite and gemini-3.8-flash (both 200).
    "global",
]


# ── Authentication Gateway ────────────────────────────────────────────────────

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"


# ── Primary Key Field ─────────────────────────────────────────────────────────

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ── Observability & Monitoring (Sentry) ───────────────────────────────────────


def _sentry_privacy_options(send_pii: bool, supports_data_collection: bool) -> dict[str, object]:
    """Return version-compatible Sentry data-collection options.

    sentry-python 3.x removed send_default_pii and made collection permissive
    by default. When the operator has not explicitly opted in to PII, keep the
    restrictive v2 behavior through the v3 data_collection replacement.
    """
    if not supports_data_collection:
        return {"send_default_pii": send_pii}
    if send_pii:
        return {}
    sensitive_terms = ["forwarded", "-ip", "remote-", "via", "-user", "api_key", "secret", "credential"]
    return {
        "data_collection": {
            "user_info": False,
            "http_bodies": [],
            "graphql": {"document": False, "variables": False},
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "database_query_data": False,
            "queues": False,
            # Frame variables are disabled outright rather than denylist-filtered
            # for exactly the query-param reason below: pipeline frames carry full
            # document text in locals named content/markdown/raw_markdown and RAG
            # frames carry user queries — content-shaped variable names match no
            # credential denylist term, so absence is the only complete posture.
            "stack_frame_variables": {"mode": "off"},
            "http_headers": {"request": {"mode": "denylist", "terms": sensitive_terms}},
            "cookies": {"mode": "denylist", "terms": sensitive_terms},
            # Query strings are disabled outright rather than denylist-filtered:
            # the dominant query-bearing endpoint is RAG search whose `q` values
            # ARE user content (potentially sensitive questions about private
            # documents), and content-shaped param names match no credential
            # denylist term. Denylist key-matching semantics are too fragile for
            # content surfaces — absence is the only complete posture, and the
            # debugging value of query strings is marginal here because endpoint
            # paths carry the diagnostic signal (T13-P1).
            "url_query_params": {"mode": "off"},
        }
    }


SENTRY_DSN = os.getenv("SENTRY_DSN")
if SENTRY_DSN:
    try:
        import sentry_sdk
        from django.core.exceptions import ImproperlyConfigured
        from sentry_sdk.consts import DEFAULT_OPTIONS as SENTRY_DEFAULT_OPTIONS
        from sentry_sdk.integrations.django import DjangoIntegration
        from sentry_sdk.integrations.logging import LoggingIntegration

        release_ver = os.getenv("RELEASE_VERSION", "").strip()
        if not release_ver:
            if not DEBUG:
                raise ImproperlyConfigured(
                    "RELEASE_VERSION must be set when SENTRY_DSN is configured in production environments."
                )
            release_ver = "0.0.0"

        send_pii = os.getenv("SENTRY_SEND_DEFAULT_PII", "false").lower() in ("true", "1", "t")
        traces_rate = min(1.0, max(0.0, float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "1.0" if DEBUG else "0.1"))))
        profile_session_rate = min(1.0, max(0.0, float(os.getenv("SENTRY_PROFILE_SESSION_SAMPLE_RATE", "0.0"))))

        logging_integration = LoggingIntegration(
            level=logging.INFO,
            event_level=logging.ERROR,
        )

        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        sentry_kwargs = {
            "dsn": SENTRY_DSN,
            "integrations": [DjangoIntegration(), logging_integration],
            "traces_sample_rate": traces_rate,
            "release": f"korda@{release_ver}",
            "environment": "production" if not DEBUG else "development",
            "ignore_errors": [PermissionDenied, Http404],
        }
        if profile_session_rate > 0.0:
            sentry_kwargs["profile_session_sample_rate"] = profile_session_rate
            sentry_kwargs["profile_lifecycle"] = os.getenv("SENTRY_PROFILE_LIFECYCLE", "trace")
        sentry_kwargs.update(
            _sentry_privacy_options(send_pii, supports_data_collection="data_collection" in SENTRY_DEFAULT_OPTIONS)
        )

        sentry_sdk.init(**sentry_kwargs)  # type: ignore[arg-type]  # sentry_kwargs is assembled dynamically from settings; the SDK's TypedDict signature cannot express the optional-key union
        logger.info("[Observability] Sentry release tracking active (release=%s).", release_ver)
    except ImportError:
        logger.debug("[Observability] sentry-sdk not installed; skipping Sentry initialization.")
    except ImproperlyConfigured:
        raise
    except Exception as exc:
        logger.warning("[Observability] Failed to initialize Sentry: %s", exc)
