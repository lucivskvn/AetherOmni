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

"""Google OIDC Bearer token verification for internal webhook receivers.

Dependency-free leaf shared by ``task_handlers`` (Cloud Tasks dispatch) and
``eventarc_gcs`` (Eventarc receiver) so neither module must import the other
for token verification.
"""

from __future__ import annotations

import logging
from typing import Any

from django.conf import settings
from django.http import HttpRequest

from extractor.task_state import ENV_CLOUD_TASKS_SA

logger = logging.getLogger(__name__)


# ── OIDC Bearer token verification ───────────────────────────────────────────


def _validate_oidc_claims(id_info: dict[str, Any], expected_service_accounts: tuple[str, ...] | None = None) -> bool:
    """Validate issuer and email claims on a verified OIDC token."""
    if id_info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        logger.warning("[CloudTasksHandler] OIDC issuer unexpected: %s", id_info.get("iss"))
        return False

    allowed = tuple(sa.strip() for sa in (expected_service_accounts or ()) if sa and sa.strip())
    if not allowed:
        default_sa = getattr(settings, ENV_CLOUD_TASKS_SA, "").strip()
        allowed = (default_sa,) if default_sa else ()

    if allowed:
        if id_info.get("email") not in allowed or not id_info.get("email_verified"):
            logger.warning("[CloudTasksHandler] OIDC caller is not an authorized service account.")
            return False
    elif not settings.DEBUG:
        logger.warning("[CloudTasksHandler] CLOUD_TASKS_SERVICE_ACCOUNT must be configured in production.")
        return False

    return True


def _expand_audiences(audience: str | list[str]) -> list[str]:
    raw_audiences = [audience] if isinstance(audience, str) else list(audience)
    audiences: list[str] = []
    for aud in raw_audiences:
        if not aud:
            continue
        stripped = aud.rstrip("/")
        if stripped not in audiences:
            audiences.append(stripped)
        with_slash = f"{stripped}/"
        if with_slash not in audiences:
            audiences.append(with_slash)
    return audiences


def _verify_token_candidates(
    token: str, audiences: list[str], expected_service_accounts: tuple[str, ...] | None = None
) -> bool:
    try:
        import google.auth.transport.requests
        import google.oauth2.id_token

        request_obj = google.auth.transport.requests.Request()
        for aud in audiences:
            try:
                id_info = google.oauth2.id_token.verify_oauth2_token(token, request_obj, aud)
                if _validate_oidc_claims(id_info, expected_service_accounts=expected_service_accounts):
                    return True
            except Exception as aud_err:
                logger.debug("[CloudTasksHandler] Candidate audience '%s' rejected: %s", aud, aud_err)

        logger.warning("[CloudTasksHandler] OIDC verification failed for all candidate audiences.")
        return False
    except Exception as exc:
        logger.warning("[CloudTasksHandler] OIDC verification failed: %s", exc)
        return False


def verify_oidc_token(
    request: HttpRequest,
    audience: str | list[str],
    *,
    expected_service_accounts: tuple[str, ...] | None = None,
) -> bool:
    """
    Verify the Google OIDC Bearer token in the Authorization header.
    Returns True if valid against any accepted audience URL, False otherwise.
    Always returns True in DEBUG mode.
    """
    if settings.DEBUG:
        return True

    auth_header = request.META.get("HTTP_AUTHORIZATION", "")
    if not auth_header.startswith("Bearer "):
        logger.warning("[CloudTasksHandler] Missing or malformed auth header.")
        return False

    token = auth_header.split(" ", 1)[1]
    audiences = _expand_audiences(audience)
    return _verify_token_candidates(token, audiences, expected_service_accounts=expected_service_accounts)
