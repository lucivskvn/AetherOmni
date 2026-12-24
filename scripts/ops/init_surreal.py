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

    # Pre-define namespace and database for SurrealDB 3.x compatibility.
    # Round-14 OPS-F5: these legs must pass the same contract the main schema
    # leg follows — /sql answers HTTP 200 even when the statement itself fails
    # at the engine (auth scope, drift), the per-statement envelope carrying
    # status "ERR". Warning-and-continue here meant a scoped-down credential
    # surfaced as dozens of misleading per-statement schema errors instead of
    # one clear scope failure. Raising feeds the bounded retry rounds, which
    # is correct for transport flakiness and loud for persistent mis-scope.
    # IF NOT EXISTS is mandatory, not cosmetic: in steady state the namespace
    # and database already exist, and plain DEFINE answers ERR "already
    # exists" — the success end-state, not a failure. Strictness without
    # idempotency aborted every production pod's bootstrap (round-14 incident).
    logger.info("Ensuring namespace '%s' and database '%s' exist...", config.namespace, config.database)

    def _define_or_raise(content: bytes, headers: dict, label: str) -> None:
        resp = client.post("/sql", content=content, headers=headers)
        resp.raise_for_status()
        for stmt in resp.json():
            if isinstance(stmt, dict) and stmt.get("status") == "ERR":
                raise RuntimeError(f"{label} rejected by engine: {stmt.get('detail')} - {stmt.get('result')}")

    _define_or_raise(
        f"DEFINE NAMESPACE IF NOT EXISTS `{config.namespace}`;".encode(),
        {"Accept": APPLICATION_JSON},
        "DEFINE NAMESPACE",
    )
    _define_or_raise(
        f"DEFINE DATABASE IF NOT EXISTS `{config.database}`;".encode(),
        {"surreal-ns": config.namespace, "Accept": APPLICATION_JSON},
        "DEFINE DATABASE",
    )

    headers = {
        "NS": config.namespace,
        "DB": config.database,
        "surreal-ns": config.namespace,
        "surreal-db": config.database,
        "Accept": APPLICATION_JSON,
        "Content-Type": "text/plain",
    }

    logger.info("Applying schema to SurrealDB...")
    # The client default (10s) is sized for health probes; applying the full DDL
    # set on a cold engine legitimately takes longer, and a read timeout here is
    # the dominant cold-start failure mode. Schema application is idempotent, so
    # a generous bound costs nothing.
    resp = client.post("/sql", content=schema_sql.encode(), headers=headers, timeout=60.0)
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


def _django_project_root() -> str:
    """Locate the Django project root across both execution layouts.

    Repo layout is scripts/ops/init_surreal.py (parents[2] = repo root); the
    Dockerfile copies this file flat to /app/, where parents[2] does not exist
    and the Django project sits alongside the script. The unguarded index
    crashed the whole bootstrap on every container boot.
    """
    script_path = Path(__file__).resolve()
    if len(script_path.parents) > 2:
        return str(script_path.parents[2])
    return str(script_path.parent)


def init_django_admin() -> None:
    logger.info("Initializing Django administrative superuser...")
    try:
        repo_root = _django_project_root()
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
        # Persisted-settings drift (stale selected_model, retired credential
        # fields, CSRF origins) is owned by scripts/ops/normalize_system_settings.py
        # as a reviewed preflight; llm_routing.resolve_model_name remaps stale
        # model names at request time, so no boot-time mutation is needed here.

    except Exception:
        logger.exception("Failed to initialize Django superuser")


def _run_schema_bootstrap() -> None:
    """Apply the schema with bounded retries. Django-independent by design:
    this phase is deployment-critical while admin provisioning is not, so it
    must neither depend on nor be gated by the Django ORM path."""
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
            except Exception as exc:
                if round_num < max_rounds:
                    logger.warning(
                        "SurrealDB initialization round %d/%d failed transiently (%s); retrying.",
                        round_num,
                        max_rounds,
                        exc,
                    )
                    time.sleep(5)
                else:
                    logger.exception("SurrealDB initialization round %d/%d failed", round_num, max_rounds)
        logger.error("Failed to connect to SurrealDB. Initialization aborted.")


def main() -> None:
    # Covers only the pre-django.setup() window: once settings import applies
    # LOGGING, the dedicated init_console handler owns this script's output
    # (OPS-1 — a root-only basicConfig is reassigned mid-script otherwise).
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    # Schema bootstrap runs BEFORE admin provisioning: it is the
    # deployment-critical phase and needs no Django ORM, while provisioning is
    # best-effort. The prior ordering let any provisioning hang or failure
    # silently gate schema adoption (OPS-2); the phases are now independent
    # and a schema failure can never block provisioning either.
    if os.getenv("SURREALDB_OFFLINE", "False").lower() in ("true", "1", "yes"):
        logger.info("SURREALDB_OFFLINE is True. Skipping initialization.")
    else:
        try:
            _run_schema_bootstrap()
        except Exception:
            logger.exception("SurrealDB schema bootstrap failed; continuing with admin provisioning.")
    init_django_admin()


if __name__ == "__main__":
    main()
