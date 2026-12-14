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

"""Small public endpoints: favicon, healthz, release metadata, and sentry debug."""

from __future__ import annotations

import logging

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_http_methods

import extractor.views.view_common as view_common
from core.public_routes import SENTRY_DEBUG_VIEW_NAME
from extractor.context_processors import resolve_commit_sha, resolve_release_version
from extractor.request_utils import is_superuser_only

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)


@require_http_methods(["GET", "HEAD"])
def favicon_view(_request: HttpRequest) -> HttpResponse:
    """Serve a lightweight transparent 204 No Content for favicon.ico requests."""
    return HttpResponse(status=204, content_type="image/x-icon")


@require_http_methods(["GET", "HEAD"])
def healthz_view(_request: HttpRequest) -> JsonResponse:
    """Return a cheap liveness response without touching external dependencies."""
    return JsonResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})


@require_http_methods(["GET", "HEAD"])
def release_metadata_view(_request: HttpRequest) -> JsonResponse:
    """Expose the release identity injected into this running Cloud Run revision."""
    return JsonResponse(
        {"release_version": resolve_release_version(), "commit_sha": resolve_commit_sha()},
        headers={"Cache-Control": "no-store"},
    )


@require_http_methods(["GET"])
def sentry_debug_view(request: HttpRequest) -> HttpResponse:
    """Verification endpoint for testing Sentry exception and trace ingestion during development."""
    is_super = is_superuser_only(getattr(request, "user", None))
    if not settings.DEBUG and not is_super:
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden("Sentry debug endpoint is restricted.")
    try:
        import sentry_sdk

        sentry_sdk.set_tag("debug_endpoint", SENTRY_DEBUG_VIEW_NAME)
    except Exception as exc:
        logger.debug("[SentryDebug] Failed to tag debug event: %s", exc)
    raise ZeroDivisionError("Sentry verification debug error: division by zero trigger.")
