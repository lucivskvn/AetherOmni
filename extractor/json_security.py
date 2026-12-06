"""Deterministic JSON payload nesting guards for request-boundary parsers."""

from __future__ import annotations

MAX_JSON_NESTING_DEPTH = 64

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
