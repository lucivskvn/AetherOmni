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

"""Bootstrap SurrealDB schema and the local admin for container init.

Runs as a background process alongside Gunicorn: waits for SurrealDB health,
applies ``schema.surql`` idempotently with bounded retries, and provisions
the local Django admin. SurrealDB environment reads are confined to
``_load_config`` so importing this module never freezes deployment
configuration at import time.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

APPLICATION_JSON = "application/json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("init_surreal")


@dataclass(frozen=True)
class SurrealInitConfig:
    """Resolved SurrealDB bootstrap settings.

    Environment reads and credential validation live in ``_load_config``
    so importing this module never aborts on deployment configuration.
    """

    url: str
    user: str
    password: str
    namespace: str
    database: str
    debug: bool = False


def _load_config() -> SurrealInitConfig:
    django_debug = os.getenv("DJANGO_DEBUG", "False").lower() in ("true", "1", "yes")
    surreal_pass = os.getenv("SURREAL_PASS", "")
    if not surreal_pass and django_debug:
        surreal_pass = "root"  # nosec B105

    if (
        not django_debug
        and surreal_pass in ("", "root")
        and os.getenv("SURREALDB_OFFLINE", "False").lower() not in ("true", "1", "t")
    ):
        logger.error("SURREAL_PASS is using the default 'root' or empty credential in production. Aborting.")
        raise ValueError("Production deployments require an explicit, strong password for SurrealDB.")

    namespace = os.getenv("SURREAL_NS", "korda")
    database = os.getenv("SURREAL_DB", "extractor")
    ident_re = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$")
    if not ident_re.match(namespace) or not ident_re.match(database):
        raise ValueError("Invalid SURREAL_NS or SURREAL_DB identifier.")

    return SurrealInitConfig(
        url=os.getenv("SURREAL_URL", ""),
        user=os.getenv("SURREAL_USER", "root"),
        password=surreal_pass,
        namespace=namespace,
        database=database,
        debug=django_debug,
    )


def wait_for_surreal(client: httpx.Client, max_retries: int | None = None) -> bool:
    if max_retries is None:
        max_retries = max(1, int(os.getenv("SURREAL_INIT_MAX_ATTEMPTS", "90")))
    for i in range(1, max_retries + 1):
        try:
            if i == 1 or i % 15 == 0:
                logger.info("Checking SurrealDB health (attempt %d/%d)...", i, max_retries)
            resp = client.get("/health")
            if resp.status_code == 200:
                logger.info("SurrealDB is healthy and ready!")
                return True
        except Exception as exc:
            if i == 1 or i % 15 == 0:
                logger.warning("SurrealDB not ready yet: %s", exc)
        time.sleep(1)
    return False


def apply_schema(client: httpx.Client, config: SurrealInitConfig) -> None:
    schema_path = Path("/app/schema.surql")
    if not schema_path.exists():
        schema_path = Path("schema.surql")  # fallback for local execution outside docker

    if not schema_path.exists():
        logger.error("Schema file not found at: %s", schema_path)
        return

    logger.info("Reading schema from %s...", schema_path)
    schema_sql = schema_path.read_text(encoding="utf-8")

    # Pre-define namespace and database for SurrealDB 3.x compatibility
    logger.info("Ensuring namespace '%s' and database '%s' exist...", config.namespace, config.database)
    try:
        client.post(
            "/sql",
            content=f"DEFINE NAMESPACE `{config.namespace}`;".encode(),
            headers={"Accept": APPLICATION_JSON},
        )
        client.post(
            "/sql",
            content=f"DEFINE DATABASE `{config.database}`;".encode(),
            headers={"surreal-ns": config.namespace, "Accept": APPLICATION_JSON},
        )
    except Exception as exc:
        logger.warning("Namespace/database pre-definition warning: %s", exc)

    headers = {
        "NS": config.namespace,
        "DB": config.database,
        "surreal-ns": config.namespace,
        "surreal-db": config.database,
        "Accept": APPLICATION_JSON,
        "Content-Type": "text/plain",
    }

    logger.info("Applying schema to SurrealDB...")
    resp = client.post("/sql", content=schema_sql.encode(), headers=headers)
    if resp.status_code != 200:
        logger.error("Failed response body: %s", resp.text)
    resp.raise_for_status()
    results = resp.json()

    errors = 0
    for idx, stmt in enumerate(results):
        if stmt.get("status") == "ERR":
            logger.error("Statement %d failed: %s - %s", idx, stmt.get("detail"), stmt.get("result"))
            errors += 1

    if errors == 0:
        logger.info("SurrealDB schema initialized successfully!")
    else:
        logger.error("Schema applied with %d errors.", errors)
        raise RuntimeError(f"SurrealDB schema application failed with {errors} statement error(s).")


def _rest_endpoint(surreal_url: str, *, debug: bool) -> str:
    """Convert a SurrealDB RPC URL to its REST endpoint.

    Plaintext ws/http is accepted only in debug mode, mirroring the runtime
    transport rules; the local docker-compose stack serves SurrealDB over
    http://surrealdb:8000 and would otherwise never receive schema.surql.
    """
    normalized = surreal_url.strip().rstrip("/").removesuffix("/rpc").rstrip("/")
    if normalized.startswith("wss://"):
        return "https://" + normalized.removeprefix("wss://")
    if normalized.startswith("https://"):
        return normalized
    if debug:
        ws_scheme = "ws://"  # nosemgrep: javascript.lang.security.detect-insecure-websocket.detect-insecure-websocket -- DEBUG-gated plaintext REST scheme literal; no WebSocket is opened.
        http_scheme = (
            "http://"  # NOSONAR python:S5332 -- DEBUG-gated local SurrealDB plaintext REST endpoint normalization.
        )
        if normalized.startswith(ws_scheme):
            return http_scheme + normalized.removeprefix(ws_scheme)
        if normalized.startswith("http://"):
            return normalized
    raise ValueError("SURREAL_URL must use wss:// or https:// when initialization is enabled.")


def _create_local_superuser_stub(admin_email):
    from django.contrib.auth.models import User

    from extractor.auth import generate_unique_username

    django_username = generate_unique_username(admin_email)
    user, created = User.objects.get_or_create(
        email=admin_email,
        defaults={
            "username": django_username,
            "is_staff": True,
            "is_superuser": True,
        },
    )
    if created:
        user.set_unusable_password()
        user.save()
    elif not user.is_staff or not user.is_superuser:
        user.is_staff = True
        user.is_superuser = True
        user.save()
    logger.info("Successfully provisioned Django Admin user account.")
    return user


def _create_local_superuser_full(admin_email, admin_password):
    from django.contrib.auth.models import User

    from extractor.auth import generate_unique_username

    django_username = generate_unique_username(admin_email)

    user, created = User.objects.get_or_create(
        email=admin_email,
        defaults={
            "username": django_username,
            "is_staff": True,
            "is_superuser": True,
            "is_active": True,
        },
    )
    if created:
        from django.contrib.auth.password_validation import validate_password

        try:
            validate_password(admin_password, user=user)
        except Exception:
            logger.warning("Credential validation warning during initial admin setup.")
        user.set_password(admin_password)
        user.save()
        logger.info("Local Django superuser created successfully.")
    else:
        if not user.is_staff or not user.is_superuser:
            user.is_staff = True
            user.is_superuser = True
            user.save()
            logger.info("Updated existing local user to superuser status.")
    return user


def _setup_local_admin(admin_email, admin_password, supabase_url):
    if supabase_url:
        return _create_local_superuser_stub(admin_email)
    else:
        return _create_local_superuser_full(admin_email, admin_password)


def _migrate_system_settings():
    from extractor.models import SystemSettings

    # Migrate stale model name in SurrealDB system_settings
    try:
        from extractor.surreal_db import get_or_create_system_settings, save_system_settings

        db_settings = get_or_create_system_settings()
        if db_settings.get("selected_model") in (
            "gemini-1.5-flash",
            "gemini-3.1-flash-lite",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.6-flash",
            "default_llm_model",
        ):
            db_settings["selected_model"] = "gemini-2.5-flash"
            save_system_settings(db_settings)
            logger.info("System settings migrated: updated SurrealDB model to 'gemini-2.5-flash'")
    except Exception as me:
        logger.warning("Failed to migrate SurrealDB settings: %s", me)

    # Migrate stale model name in SQLite SystemSettings
    try:
        if SystemSettings.objects.exists():
            stg = SystemSettings.objects.first()
            if stg.selected_model in (
                "gemini-1.5-flash",
                "google/gemini-1.5-flash",
                "gemini-3.1-flash-lite",
                "gemini-3.5-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.6-flash",
            ):
                stg.selected_model = "gemini-2.5-flash"
                stg.save()
                logger.info("System settings migrated: updated SQLite model to 'gemini-2.5-flash'")
    except Exception as se:
        logger.warning("Failed to migrate SystemSettings model: %s", se)


def init_django_admin() -> None:
    logger.info("Initializing Django administrative superuser...")
    try:
        repo_root = str(Path(__file__).resolve().parents[1])
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)

        import django

        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")
        django.setup()
        from django.conf import settings

        supabase_url = getattr(settings, "SUPABASE_URL", "")
        admin_email = os.getenv("ADMIN_EMAIL", getattr(settings, "ADMIN_EMAIL", "")).strip()
        import secrets

        # Interactive authentication is delegated to Supabase. The local Django
        # account is bootstrap-only, so its credential must never be supplied by
        # or persisted in deployment configuration. In offline/local mode a
        # generated password would be unrecoverable (it is never printed), so
        # honor an explicit dev-only override or leave the account for
        # `manage.py changepassword`.
        admin_password = os.getenv("ADMIN_DEV_PASSWORD", "").strip() or secrets.token_urlsafe(16)

        if admin_email:
            _setup_local_admin(admin_email, admin_password, supabase_url)
            if not supabase_url and not os.getenv("ADMIN_DEV_PASSWORD", "").strip():
                logger.warning(
                    "Local admin '%s' was provisioned with an unrecoverable random password. "
                    "ADMIN_DEV_PASSWORD is only applied when the account is first created; "
                    "for an existing account recover via 'python manage.py changepassword <username>'.",
                    admin_email,
                )
        else:
            logger.info("ADMIN_EMAIL is not configured; skipping local administrator stub creation.")
        if not getattr(settings, "SURREALDB_OFFLINE", False):
            _migrate_system_settings()

    except Exception:
        logger.exception("Failed to initialize Django superuser")


def main() -> None:
    init_django_admin()
    # If SURREALDB_OFFLINE is set, skip initialization
    if os.getenv("SURREALDB_OFFLINE", "False").lower() in ("true", "1", "yes"):
        logger.info("SURREALDB_OFFLINE is True. Skipping initialization.")
        return

    config = _load_config()
    try:
        http_url = _rest_endpoint(config.url, debug=config.debug)
    except ValueError:
        logger.exception("SurrealDB initialization aborted")
        return

    # Schema application is idempotent, so a bounded retry loop covers both
    # slow cold starts and transient mid-schema failures. This script runs as a
    # background process alongside Gunicorn, so a bounded wait is safe.
    max_rounds = max(1, int(os.getenv("SURREAL_INIT_MAX_ROUNDS", "3")))
    with httpx.Client(
        base_url=http_url,
        auth=(config.user, config.password),
        timeout=10.0,
        verify=True,
    ) as client:
        for round_num in range(1, max_rounds + 1):
            try:
                if not wait_for_surreal(client):
                    logger.error(
                        "SurrealDB did not become healthy within the probe window (round %d/%d).",
                        round_num,
                        max_rounds,
                    )
                    continue
                apply_schema(client, config)
                return
            except Exception:
                logger.exception("SurrealDB initialization round %d/%d failed", round_num, max_rounds)
                if round_num < max_rounds:
                    time.sleep(5)
        logger.error("Failed to connect to SurrealDB. Initialization aborted.")


if __name__ == "__main__":
    main()
