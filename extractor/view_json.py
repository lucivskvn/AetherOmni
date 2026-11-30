from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from django.core.serializers.json import DjangoJSONEncoder
from django.http import JsonResponse

from extractor.utils import ISO_8601_FORMAT

logger = logging.getLogger("extractor.views")


class AetherJSONEncoder(DjangoJSONEncoder):
    """Custom JSON encoder that gracefully handles SurrealDB RecordIDs and custom objects."""

    def default(self, obj):
        try:
            return super().default(obj)
        except TypeError:
            return str(obj)


def parse_datetime(val) -> datetime | None:
    """Parse a stored timestamp; returns None on missing/malformed input.

    Callers must choose their own fallback — silently substituting "now" for a
    corrupt timestamp misattributes spend months and expiry windows.
    """
    if not val:
        return None
    if isinstance(val, datetime):
        return val
    try:
        return datetime.strptime(val, ISO_8601_FORMAT).replace(tzinfo=UTC)
    except ValueError, TypeError:
        try:
            from django.utils.dateparse import parse_datetime as django_parse

            parsed = django_parse(val)
            if parsed:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                return parsed
        except ValueError, TypeError, AttributeError:
            pass
    logger.debug("[Time] Unparseable timestamp value: %r", val)
    return None


ERR_INVALID_JSON_PAYLOAD = "Invalid JSON payload."

ERR_SERVICE_UNAVAILABLE = "Service temporarily unavailable."
ERR_RATE_LIMIT = "Rate limit exceeded."
ERR_BUDGET_EXCEEDED = "Monthly spend budget exceeded."

MAX_JSON_BODY_BYTES = 1024 * 1024


def _parse_json_dict_body(request) -> tuple[dict | None, JsonResponse | None]:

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
        body = json.loads(raw_body) if raw_body else {}
    except UnicodeDecodeError, json.JSONDecodeError:
        return None, JsonResponse({"error": ERR_INVALID_JSON_PAYLOAD}, status=400)
    if not isinstance(body, dict):
        return None, JsonResponse({"error": "JSON object required."}, status=400)
    return body, None


def _parse_positive_int(raw: Any, *, default: int = 5, min_val: int = 1, max_val: int = 30) -> int | None:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except TypeError, ValueError, OverflowError:
        return None
    return max(min_val, min(val, max_val))
