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

import json
from typing import Any

from django.core.serializers.json import DjangoJSONEncoder
from django.http import HttpRequest, JsonResponse

from extractor.json_security import loads_json_within_budget
from extractor.utils import ISO_8601_FORMAT, parse_datetime  # noqa: F401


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

MAX_JSON_BODY_BYTES = 1024 * 1024


def parse_json_dict_body(request: HttpRequest) -> tuple[dict[str, Any] | None, JsonResponse | None]:
    """Parse a JSON-object request body under the 1 MiB cap.

    Returns ``(body, None)`` on success or ``(None, error_response)`` —
    413 for oversized bodies, 400 for malformed JSON or non-object payloads.
    """

    content_length = request.META.get("CONTENT_LENGTH", "")
    if content_length.isdigit() and int(content_length) > MAX_JSON_BODY_BYTES:
        return None, JsonResponse({"error": "Request body too large."}, status=413)

    try:
        if content_length.isdigit():
            raw_body = request.body
        else:
            # Chunked or missing Content-Length: bound the read ourselves so the
            # 1 MiB cap still applies instead of relying on DATA_UPLOAD_MAX_MEMORY_SIZE.
            raw_body = request.read(MAX_JSON_BODY_BYTES + 1)
            if len(raw_body) > MAX_JSON_BODY_BYTES:
                return None, JsonResponse({"error": "Request body too large."}, status=413)
        body = loads_json_within_budget(raw_body)
    except UnicodeDecodeError, json.JSONDecodeError, RecursionError:
        return None, JsonResponse({"error": ERR_INVALID_JSON_PAYLOAD}, status=400)
    if not isinstance(body, dict):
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
