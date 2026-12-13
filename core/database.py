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

"""Database configuration helpers for durable production persistence."""

from __future__ import annotations

from urllib.parse import parse_qs, unquote, urlparse

from django.core.exceptions import ImproperlyConfigured


def database_config_from_url(database_url: str) -> dict[str, object]:
    """Build a Django PostgreSQL configuration from a validated connection URI."""
    parsed = urlparse(database_url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ImproperlyConfigured("DATABASE_URL must use a PostgreSQL URI.")
    if not parsed.hostname or not parsed.path or parsed.path == "/":
        raise ImproperlyConfigured("DATABASE_URL must include a host and database name.")

    raw_options = {key: values[-1] for key, values in parse_qs(parsed.query).items() if values}
    allowed_option_keys = {
        "sslmode",
        "connect_timeout",
        "application_name",
        "channel_binding",
        "sslcert",
        "sslkey",
        "sslrootcert",
        "target_session_attrs",
    }
    options = {k: v for k, v in raw_options.items() if k in allowed_option_keys}
    sslmode = options.get("sslmode", raw_options.get("sslmode", "require")).lower()
    if sslmode not in {"require", "verify-ca", "verify-full"}:
        raise ImproperlyConfigured("DATABASE_URL must require TLS (sslmode=require or stronger).")
    options["sslmode"] = sslmode
    port_error = "DATABASE_URL port must be between 1 and 65535."
    try:
        parsed_port = parsed.port
    except ValueError:
        raise ImproperlyConfigured(port_error) from None
    if parsed_port == 0:
        raise ImproperlyConfigured(port_error)
    port_val = parsed_port if parsed_port is not None else 5432

    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": unquote(parsed.path.lstrip("/")),
        "USER": unquote(parsed.username or ""),
        "PASSWORD": unquote(parsed.password or ""),
        "HOST": parsed.hostname,
        "PORT": str(port_val),
        "OPTIONS": options,
        # Supavisor transaction pooling cannot safely retain Django connections.
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": True,
        "DISABLE_SERVER_SIDE_CURSORS": True,
    }
