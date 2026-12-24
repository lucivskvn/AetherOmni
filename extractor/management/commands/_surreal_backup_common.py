"""Shared SurrealDB backup/restore transport helpers.

Owns the off-host URL normalization for backup and restore commands and the
export-stream sanitizer that adapts engine exports to engine import
constraints. Underscore-prefixed so Django does not register it as a command.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import Iterator
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# Export lines look like:
#   DEFINE FIELD OVERWRITE correct_answer ON exam_item TYPE string | array<string> PERMISSIONS FULL;
# The type expression ends at the first clause keyword or the statement-final
# semicolon. Parsing is deliberately regex-free: whitespace-free head tokens are
# split sequentially and the type tail is cut with substring scans, so worst-case
# runtime stays linear in the line length.
_TYPE_CLAUSE_MARKERS = (b" ASSERT", b" DEFAULT", b" PERMISSIONS", b" VALUE", b" REFERENCE", b";")

_LOCAL_WS_SCHEME = "ws://"  # NOSONAR python:S5332 -- cleartext scheme literal for transport validation only; no socket is opened here. nosemgrep: javascript.lang.security.detect-insecure-websocket.detect-insecure-websocket -- same justification: scheme comparison literal, no connection is made.
_LOCAL_HTTP_SCHEME = "http://"  # NOSONAR python:S5332 -- cleartext scheme literal for loopback-only drill transport validation; off-host plaintext is rejected before any connection.


def _parse_define_field(line: bytes) -> tuple[bytes, bytes, bytes, bytes] | None:
    """Parse one DEFINE FIELD export line into (path, table, type-expression, clause-tail).

    Returns None for lines that are not field definitions so callers pass them
    through untouched. Type expressions may contain spaces (union types), so
    only the whitespace-free head tokens are split; the type tail ends at the
    first clause keyword or the statement-final semicolon. The clause tail
    carries everything from that first clause keyword onward so callers can
    distinguish bare engine materialization from user-defined constraints.
    """
    if not line.startswith(b"DEFINE FIELD "):
        return None
    rest = line[len(b"DEFINE FIELD ") :]
    if rest.startswith(b"OVERWRITE "):
        rest = rest[len(b"OVERWRITE ") :]
    elif rest.startswith(b"IF NOT EXISTS "):
        rest = rest[len(b"IF NOT EXISTS ") :]
    path, sep, rest = rest.partition(b" ")
    if not sep or not path or not rest.startswith(b"ON "):
        return None
    rest = rest[len(b"ON ") :]
    if rest.startswith(b"TABLE "):
        rest = rest[len(b"TABLE ") :]
    table, sep, rest = rest.partition(b" ")
    if not sep or not table or not rest.startswith(b"TYPE "):
        return None
    type_part = rest[len(b"TYPE ") :]
    end = len(type_part)
    for marker in _TYPE_CLAUSE_MARKERS:
        idx = type_part.find(marker)
        if idx != -1 and idx < end:
            end = idx
    return path, table, type_part[:end].strip(), type_part[end:]


def is_loopback_host(hostname: str) -> bool:
    """True when the hostname unambiguously resolves to this machine.

    Used to exempt drill/development restores from the encrypted-transport
    requirement; anything that is not provably loopback fails closed.
    """
    host = hostname.strip().lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def normalize_offhost_http_url(surreal_url: str) -> str:
    """Normalize a SurrealDB endpoint to the HTTP(S) base used by /export and /import.

    Encrypted transports are required for off-host backups: ``wss://`` maps to
    ``https://`` and ``https://`` passes through. Plaintext websocket/HTTP schemes
    are accepted only for provably loopback targets so local drills and
    development restores are possible; everything else raises ValueError.
    """
    normalized_url = surreal_url.strip().rstrip("/").removesuffix("/rpc")
    if normalized_url.startswith("wss://"):
        return "https://" + normalized_url.removeprefix("wss://")
    if normalized_url.startswith("https://"):
        return normalized_url
    for plain_scheme in (_LOCAL_HTTP_SCHEME, _LOCAL_WS_SCHEME):
        if normalized_url.startswith(plain_scheme):
            host = urlparse(normalized_url).hostname or ""
            if is_loopback_host(host):
                return _LOCAL_HTTP_SCHEME + normalized_url.removeprefix(plain_scheme)
            raise ValueError("SURREAL_URL must use wss:// or https:// for off-host backup operations.")
    raise ValueError("SURREAL_URL must use wss:// or https:// for off-host backup operations.")


def _extract_array_element_type(type_expr: bytes) -> bytes | None:
    """Extract the element type of the first ``array<...>`` in a TYPE expression.

    Returns ``b"any"`` for a bare ``array`` type and ``None`` when the
    expression declares no array type at all.
    """
    idx = type_expr.find(b"array<")
    if idx == -1:
        return b"any" if re.search(rb"\barray\b", type_expr) else None
    start = idx + len(b"array<")
    depth = 1
    for pos in range(start, len(type_expr)):
        byte = type_expr[pos : pos + 1]
        if byte == b"<":
            depth += 1
        elif byte == b">":
            depth -= 1
            if depth == 0:
                return type_expr[start:pos].strip()
    return None


def _wildcard_verdict(parent_type: bytes, wildcard_type: bytes, wildcard_tail: bytes) -> bool:
    """True when the wildcard is provably nothing but engine materialization.

    Both the type and the clause tail must match the canonical engine shape:
    the exact array element type, and no clauses beyond the boilerplate
    ``PERMISSIONS FULL`` the export serializes for materialized rows. A
    wildcard carrying ASSERT, DEFAULT, VALUE, REFERENCE, or custom permissions
    is a deliberate user definition — dropping it would silently strip the
    constraint on restore, so it always survives. Keeping a redundant row is
    always restore-safe; dropping a meaningful one is not.
    """
    element_type = _extract_array_element_type(parent_type)
    if element_type is None or wildcard_type.strip() != element_type:
        return False
    normalized_tail = wildcard_tail.strip().removesuffix(b";").strip()
    return normalized_tail in (b"", b"PERMISSIONS FULL")


def _process_export_line(
    line: bytes,
    field_types: dict[tuple[bytes, bytes], bytes],
    pending_wildcards: dict[tuple[bytes, bytes], list[tuple[bytes, bool]]],
    terminated: bool = True,
) -> list[tuple[bytes, bool]]:
    """Classify one export line, returning the ordered lines to emit.

    Wildcard decisions are order-immune: when a ``field.*`` definition arrives
    before its parent (the engine does not guarantee export ordering), the line
    is deferred until the parent resolves it or the stream ends — an early
    pass-through would re-import the exact redundant definition this sanitizer
    exists to drop.
    """
    parsed = _parse_define_field(line)
    if parsed is None:
        return [(line, terminated)]
    path, table, type_expr, clause_tail = parsed
    if not path.endswith(b".*"):
        field_types[(table, path)] = type_expr
        emitted: list[tuple[bytes, bool]] = [(line, terminated)]
        # A parent definition resolves every deferred wildcard beneath it.
        # Survivors emit here — after their parent, the safe definition order —
        # each with the terminator fidelity of its original arrival.
        for deferred, deferred_terminated in pending_wildcards.pop((table, path), []):
            deferred_parsed = _parse_define_field(deferred)
            if deferred_parsed is None or not _wildcard_verdict(type_expr, deferred_parsed[2], deferred_parsed[3]):
                emitted.append((deferred, deferred_terminated))
        return emitted
    parent_type = field_types.get((table, path[:-2]))
    if parent_type is None:
        pending_wildcards.setdefault((table, path[:-2]), []).append((line, terminated))
        return []
    if _wildcard_verdict(parent_type, type_expr, clause_tail):
        return []
    return [(line, terminated)]


def sanitize_export_stream(chunks: Iterator[bytes]) -> Iterator[bytes]:
    """Drop redundant array-element wildcard field definitions from an export stream.

    SurrealDB materializes ``field.*`` definitions automatically for array-typed
    parents, and /export serializes them as explicit DEFINE FIELD statements. For
    parents whose type is a union with a scalar (``string | array<string>``) the
    re-import of that explicit wildcard fails with a type mismatch, breaking
    restores even though the parent definition alone regenerates the identical
    wildcard. The strip is provably lossless: it only applies when the wildcard
    type exactly matches the parent's array element type, which is precisely the
    definition the engine re-materializes on import. Byte fidelity is preserved
    for every retained line, including statement-final newlines. Wildcard
    decisions are order-immune: a wildcard preceding its parent is deferred
    until the parent resolves it, and survivors emit after their parent — the
    safe definition order — or at stream end when no parent ever arrives.
    """
    field_types: dict[tuple[bytes, bytes], bytes] = {}
    pending_wildcards: dict[tuple[bytes, bytes], list[tuple[bytes, bool]]] = {}
    buffer = b""

    prev_unterminated = False

    def _emit(results: list[tuple[bytes, bool]]) -> Iterator[bytes]:
        nonlocal prev_unterminated
        for emitted_line, line_terminated in results:
            if prev_unterminated:
                # A line emitted without its terminator must still be separated
                # from whatever follows — otherwise a deferred wildcard flushed
                # after an unterminated final line would concatenate into it,
                # corrupting both statements (or hiding inside a comment).
                yield b"\n"
            yield emitted_line + (b"\n" if line_terminated else b"")
            prev_unterminated = not line_terminated

    for chunk in chunks:
        buffer += chunk
        lines = buffer.split(b"\n")
        buffer = lines.pop()
        for line in lines:
            yield from _emit(_process_export_line(line, field_types, pending_wildcards, terminated=True))
    if buffer:
        yield from _emit(_process_export_line(buffer, field_types, pending_wildcards, terminated=False))
    # Wildcards whose parent never appeared pass through unresolved — the
    # pre-redesign behavior — in their original relative order. They emit at
    # stream end, after any data statements: a schema-after-data ordering that
    # is operator-visible rather than silently inherited, because late type
    # constraints against populated tables are exactly the ambiguity a restore
    # operator must know about when adjudicating a drifted artifact.
    unresolved = sum(len(group) for group in pending_wildcards.values())
    if unresolved:
        logger.warning(
            "[BackupSanitizer] %d wildcard field definition(s) lacked a parent definition anywhere in the "
            "export and pass through at stream end, after data statements — verify the restore target's "
            "schema ordering before relying on this artifact.",
            unresolved,
        )
    for deferred_group in pending_wildcards.values():
        yield from _emit(deferred_group)
