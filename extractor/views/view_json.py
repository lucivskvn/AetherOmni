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

"""Shared JSON response helpers: body parser, int coercion, and KordaJSONEncoder."""

from __future__ import annotations

from typing import Any

from django.core.serializers.json import DjangoJSONEncoder
from django.http import HttpRequest, JsonResponse

from extractor import json_security
from extractor.json_security import MAX_JSON_BODY_BYTES as MAX_JSON_BODY_BYTES


class KordaJSONEncoder(DjangoJSONEncoder):
    """Custom JSON encoder that gracefully handles SurrealDB RecordIDs and custom objects."""

    def default(self, obj):
        try:
            return super().default(obj)
        except TypeError:
            return str(obj)


ERR_INVALID_JSON_PAYLOAD = "Invalid JSON payload."

ERR_SERVICE_UNAVAILABLE = "Service temporarily unavailable."
ERR_RATE_LIMIT = "Rate limit exceeded."
ERR_BUDGET_EXCEEDED = "Monthly spend budget exceeded."
# Round-18 BILLING-F3: a fail-closed denial during a store outage must not
# wear budget-copy — the user reads a transient infrastructure failure as a
# billing event and stops retrying work their budget would actually fund.
ERR_BUDGET_UNREADABLE = (
    "Usage accounting is temporarily unreachable, so paid generation is paused as a precaution "
    "— this is a store outage, not your budget. Please retry shortly."
)


def parse_json_dict_body(request: HttpRequest) -> tuple[dict[str, Any] | None, JsonResponse | None]:
    """Parse a JSON-object request body under the 1 MiB cap.

    Returns ``(body, None)`` on success or ``(None, error_response)`` —
    413 for oversized bodies, 400 for malformed JSON or non-object payloads.
    """

    body, reject = json_security.read_json_dict_body(request)
    if reject == "too_large":
        return None, JsonResponse({"error": "Request body too large."}, status=413)
    if reject == "invalid":
        return None, JsonResponse({"error": ERR_INVALID_JSON_PAYLOAD}, status=400)
    if reject == "not_object":
        return None, JsonResponse({"error": "JSON object required."}, status=400)
    return body, None


def parse_positive_int(raw: Any, *, default: int = 5, min_val: int = 1, max_val: int = 30) -> int | None:
    """Coerce a query param to a bounded int: ``default`` on ``None``, ``None`` on invalid/bool input."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except TypeError, ValueError, OverflowError:
        return None
    return max(min_val, min(val, max_val))
