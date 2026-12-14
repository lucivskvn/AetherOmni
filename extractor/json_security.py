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

"""Deterministic JSON payload nesting guards for request-boundary parsers."""

from __future__ import annotations

import json
from typing import Any, Literal

MAX_JSON_NESTING_DEPTH = 64
MAX_JSON_BODY_BYTES = 1024 * 1024

JsonBodyReject = Literal["too_large", "invalid", "not_object"]

_QUOTE = 0x22
_BACKSLASH = 0x5C
_OUTSIDE_STRING = 0
_IN_STRING = 1
_ESCAPED = 2
_CONTAINER_DELTAS = {
    0x5B: 1,
    0x7B: 1,
    0x5D: -1,
    0x7D: -1,
}


def _next_lexer_state(state: int, byte: int) -> int:
    if state == _ESCAPED:
        return _IN_STRING
    if state == _IN_STRING:
        if byte == _BACKSLASH:
            return _ESCAPED
        if byte == _QUOTE:
            return _OUTSIDE_STRING
        return _IN_STRING
    return _IN_STRING if byte == _QUOTE else _OUTSIDE_STRING


def json_nesting_within_budget(raw: bytes | str, *, max_depth: int = MAX_JSON_NESTING_DEPTH) -> bool:
    """Return False when JSON container nesting exceeds the parser budget.

    CPython's decoder behavior depends on the process C-stack size, so catching
    RecursionError alone is not a portable denial-of-service control. This
    lexical scan ignores brackets inside JSON strings and can stop as soon as
    the budget is exceeded.
    """
    if isinstance(raw, str):
        raw = raw.encode("utf-8")

    depth = 0
    state = _OUTSIDE_STRING
    for byte in raw:
        state = _next_lexer_state(state, byte)
        if state != _OUTSIDE_STRING:
            continue
        delta = _CONTAINER_DELTAS.get(byte)
        if delta is None:
            continue
        depth = max(0, depth + delta)
        if depth > max_depth:
            return False
    return True


def loads_json_within_budget(raw: bytes | str) -> object:
    """Parse a request-boundary JSON payload under the nesting-depth budget.

    Empty input yields ``{}`` (matching the ``json.loads(raw) if raw else {}``
    idiom at every call site). Over-depth payloads raise
    ``json.JSONDecodeError``; malformed input propagates
    ``UnicodeDecodeError``/``json.JSONDecodeError``/``RecursionError`` so
    callers keep their existing except clauses.
    """
    if not raw:
        return {}
    if not json_nesting_within_budget(raw):
        snippet = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        raise json.JSONDecodeError("JSON nesting depth exceeded", snippet, 0)
    return json.loads(raw)


def read_json_dict_body(
    request: Any, max_bytes: int = MAX_JSON_BODY_BYTES
) -> tuple[dict[str, Any] | None, JsonBodyReject | None]:
    """Read and parse a JSON-object request body under the byte cap.

    ``request`` is duck-typed (Django ``HttpRequest``): reads ``META['CONTENT_LENGTH']``,
    ``.body``, and ``.read()``. Returns ``(body, None)`` on success or
    ``(None, reason)`` where reason is ``"too_large"``, ``"invalid"``, or
    ``"not_object"``. Chunked or missing Content-Length bodies are read at most
    ``max_bytes + 1`` so the cap applies before the body is fully buffered.
    """
    content_length = request.META.get("CONTENT_LENGTH", "")
    has_length = content_length.isdigit()
    if has_length and int(content_length) > max_bytes:
        return None, "too_large"
    try:
        if has_length:
            raw_body = request.body
        else:
            raw_body = request.read(max_bytes + 1)
            if len(raw_body) > max_bytes:
                return None, "too_large"
        body = loads_json_within_budget(raw_body)
    except UnicodeDecodeError, json.JSONDecodeError, RecursionError:
        return None, "invalid"
    if not isinstance(body, dict):
        return None, "not_object"
    return body, None
